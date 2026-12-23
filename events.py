"""Append-only ``events.jsonl`` event stream with per-consumer byte-offset cursors.

- ``emit_event`` appends one JSON line under an exclusive ``flock`` (multi-process safe, file 0600).
  Optional ``dedupe_id`` makes emission idempotent (an existing event with that id is returned instead).
- ``poll_events`` reads only complete lines after the consumer's byte offset, so a half-written line is never
  consumed and nothing is lost or delivered twice. The cursor (offset + inode) lives in ``events.cursor.json``;
  a truncated / rotated log resets the cursor to 0.
- ``recent_events`` returns the tail for dashboards.
"""
from __future__ import annotations

import fcntl
import json
import os
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    from . import config  # type: ignore
except ImportError:  # pragma: no cover
    import config  # type: ignore

from datetime import datetime, timezone

EVENTS_FILE = "events.jsonl"
CURSOR_FILE = "events.cursor.json"
CURSOR_LOCK_FILE = "events.cursor.lock"


def _paths(project_id: str) -> Tuple[Path, Path, Path]:
    if not project_id:
        raise ValueError("project_id is required")
    d = config.ensure_state_dirs(project_id)
    return d / EVENTS_FILE, d / CURSOR_FILE, d / CURSOR_LOCK_FILE


def events_path(project_id: str) -> Path:
    return _paths(project_id)[0]


def _iter_events(path: Path):
    try:
        with open(path, "rb") as f:
            for raw in f:
                if not raw.endswith(b"\n"):
                    break
                try:
                    yield json.loads(raw)
                except ValueError:
                    continue
    except FileNotFoundError:
        return


def emit_event(
    project_id: str,
    event_type: str,
    payload: Optional[Dict[str, Any]] = None,
    task_id: str = "",
    seat_id: str = "",
    dedupe_id: Optional[str] = None,
) -> Dict[str, Any]:
    if not event_type:
        raise ValueError("event_type is required")
    path, _, _ = _paths(project_id)
    now = time.time()
    ev: Dict[str, Any] = {
        "id": uuid.uuid4().hex,
        "ts": now,
        "iso_time": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="milliseconds"),
        "project_id": project_id,
        "type": event_type,
        "task_id": task_id or "",
        "seat_id": seat_id or "",
        "payload": payload if payload is not None else {},
    }
    if dedupe_id:
        ev["dedupe_id"] = dedupe_id
    data = (json.dumps(ev, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            # Repair any unterminated trailing line left by an interrupted writer before appending
            size = os.fstat(fd).st_size
            if size > 0:
                os.lseek(fd, size - 1, os.SEEK_SET)
                if os.read(fd, 1) != b"\n":
                    # Scan backwards in 64KB chunks to find the last newline without losing earlier events
                    chunk_sz = 65536
                    pos = size
                    last_nl_abs = -1
                    while pos > 0:
                        step = min(chunk_sz, pos)
                        pos -= step
                        os.lseek(fd, pos, os.SEEK_SET)
                        buf = os.read(fd, step)
                        idx = buf.rfind(b"\n")
                        if idx >= 0:
                            last_nl_abs = pos + idx
                            break
                    start_of_tail = last_nl_abs + 1
                    os.lseek(fd, start_of_tail, os.SEEK_SET)
                    partial = os.read(fd, size - start_of_tail)
                    try:
                        parsed = json.loads(partial)
                        if isinstance(parsed, dict):
                            os.lseek(fd, 0, os.SEEK_END)
                            os.write(fd, b"\n")
                        else:
                            raise ValueError("not dict")
                    except Exception:
                        os.ftruncate(fd, start_of_tail)
            if dedupe_id:
                for old in _iter_events(path):
                    if old.get("dedupe_id") == dedupe_id:
                        return {**old, "deduped": True}
            os.lseek(fd, 0, os.SEEK_END)
            view = memoryview(data)
            while view:
                n = os.write(fd, view)
                view = view[n:]
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
    return ev


def _load_cursors(cursor_path: Path) -> Dict[str, Any]:
    try:
        with open(cursor_path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (FileNotFoundError, ValueError):
        return {}


def _write_cursors(cursor_path: Path, cursors: Dict[str, Any]) -> None:
    tmp = cursor_path.with_name(f".{cursor_path.name}.{os.getpid()}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(cursors, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, cursor_path)


def poll_events(
    project_id: str,
    consumer_id: str = "controller",
    limit: Optional[int] = 100,
    advance_cursor: bool = True,
) -> List[Dict[str, Any]]:
    """Return events not yet consumed by ``consumer_id`` (oldest first), at most ``limit`` (None/<=0 = all)."""
    path, cursor_path, lock_path = _paths(project_id)
    lock_fd = os.open(str(lock_path), os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        cursors = _load_cursors(cursor_path)
        cur = cursors.get(consumer_id) or {}
        offset = int(cur.get("offset", 0))
        try:
            st = os.stat(path)
        except FileNotFoundError:
            return []
        if offset > st.st_size or (cur.get("inode") not in (None, st.st_ino)):
            offset = 0  # truncated or rotated
        events: List[Dict[str, Any]] = []
        new_offset = offset
        with open(path, "rb") as f:
            f.seek(offset)
            while not limit or limit <= 0 or len(events) < limit:
                raw = f.readline()
                if not raw or not raw.endswith(b"\n"):
                    break  # EOF or half-written line: leave for the next poll
                new_offset += len(raw)
                try:
                    events.append(json.loads(raw))
                except ValueError:
                    continue  # corrupt line: skip but advance past it
        if advance_cursor and (new_offset != int(cur.get("offset", -1)) or cur.get("inode") != st.st_ino):
            cursors[consumer_id] = {
                "offset": new_offset,
                "inode": st.st_ino,
                "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            _write_cursors(cursor_path, cursors)
        return events
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def reset_cursor(project_id: str, consumer_id: str = "controller") -> None:
    _, cursor_path, lock_path = _paths(project_id)
    lock_fd = os.open(str(lock_path), os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        cursors = _load_cursors(cursor_path)
        if cursors.pop(consumer_id, None) is not None:
            _write_cursors(cursor_path, cursors)
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def recent_events(project_id: str, limit: int = 50, event_type: Optional[str] = None) -> List[Dict[str, Any]]:
    path, _, _ = _paths(project_id)
    tail: deque = deque(maxlen=max(int(limit), 0) or None)
    for ev in _iter_events(path):
        if event_type and ev.get("type") != event_type:
            continue
        tail.append(ev)
    return list(tail)
