"""SQLite (WAL) state ledger for agent-ops.

Tables: tasks · runs (epoch fencing) · leases (slot-based resource queue) · file_locks (shared-file writers).

Guarantees:
- Epoch fencing: a run, lease, task update, or file lock operation may only proceed while ``epoch == tasks.epoch``.
  Bumping a task's epoch (re-dispatch / takeover) supersedes every older run and reclaims its leases; any later write
  from an old-epoch run or caller raises :class:`StaleEpochError` inside the transaction.
- Host-wide Leases & File Locks: serialized across projects via a host lock + cross-project scan in ``STATE_ROOT``,
  so ``cpu_heavy`` (2 lanes), ``device_demo_01`` (1 slot), and ``file_locks`` cannot be over-allocated or
  bypassed by another project DB.
- Bidirectional & Case-Canonical File Locks: paths are resolved against ``base_dir`` and canonicalized on macOS
  case-insensitive filesystems; parent/child directory overlaps are checked in both directions.
"""
from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

try:
    from . import config  # type: ignore
except ImportError:  # pragma: no cover
    import config  # type: ignore


class StaleEpochError(RuntimeError):
    """Write attempted by a run or caller whose epoch is no longer the task's current epoch."""


class EpochConflictError(StaleEpochError):
    """Another run already claimed this (task_id, epoch)."""


class TaskNotFoundError(LookupError):
    pass


class RunNotFoundError(LookupError):
    pass


DEFAULT_LEASE_TTL_SEC = 1800
TERMINAL_RUN_STATUSES = frozenset(
    {"done", "completed", "merged", "succeeded", "failed", "error", "cancelled", "canceled", "exited", "superseded"}
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks(
    task_id TEXT PRIMARY KEY,
    project_id TEXT,
    title TEXT,
    tier TEXT DEFAULT 'M',
    status TEXT DEFAULT 'pending',
    worktree TEXT DEFAULT '',
    branch TEXT DEFAULT '',
    repo TEXT DEFAULT '',
    assigned_seat TEXT DEFAULT '',
    epoch INTEGER DEFAULT 1,
    pr_number INTEGER,
    scope_sha TEXT DEFAULT '',
    updated_at TEXT,
    meta_json TEXT DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS runs(
    run_id TEXT PRIMARY KEY,
    task_id TEXT,
    epoch INTEGER,
    seat_id TEXT,
    host TEXT,
    model TEXT,
    status TEXT,
    pid INTEGER,
    started_at REAL,
    heartbeat_at REAL,
    finished_at REAL,
    UNIQUE(task_id, epoch)
);
CREATE TABLE IF NOT EXISTS leases(
    resource_id TEXT,
    slot INTEGER,
    holder_run_id TEXT,
    holder_pid INTEGER,
    holder_seat TEXT,
    acquired_at REAL,
    expires_at REAL,
    PRIMARY KEY(resource_id, slot)
);
CREATE TABLE IF NOT EXISTS file_locks(
    file_path TEXT PRIMARY KEY,
    holder_task_id TEXT,
    holder_seat TEXT,
    acquired_at REAL
);
CREATE INDEX IF NOT EXISTS idx_runs_task ON runs(task_id);
"""


def iso_now(ts: Optional[float] = None) -> str:
    return datetime.fromtimestamp(time.time() if ts is None else ts, timezone.utc).isoformat(timespec="seconds")


def pid_is_dead(pid: Any) -> bool:
    """True only when the PID definitely does not exist. Unknown / missing PID -> False (TTL decides)."""
    if pid is None:
        return False
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    except (OverflowError, ValueError):
        return True
    except OSError:
        return False
    return False


def _canonicalize_existing_case(real_path: str) -> str:
    """On macOS/Windows case-insensitive filesystems, resolve the actual on-disk casing of existing path prefixes."""
    p = Path(real_path)
    missing_parts: List[str] = []
    curr = p
    while not curr.exists() and curr.parent != curr:
        missing_parts.append(curr.name)
        curr = curr.parent
    try:
        # On macOS Python 3.8+, os.path.realpath calls fcntl(F_GETPATH) on existing paths to return true on-disk case
        base = os.path.realpath(str(curr))
    except OSError:
        base = str(curr)
    for part in reversed(missing_parts):
        matched = part
        try:
            if os.path.isdir(base):
                low = part.lower()
                for entry in os.listdir(base):
                    if entry.lower() == low:
                        matched = entry
                        break
        except OSError:
            pass
        base = os.path.join(base, matched)
    return base


def normalize_path(file_path: str, base_dir: Optional[str] = None) -> str:
    raw = os.path.expanduser(str(file_path).strip())
    if base_dir and not os.path.isabs(raw):
        raw = os.path.join(os.path.expanduser(str(base_dir)), raw)
    real = os.path.realpath(raw)
    if sys.platform == "darwin":
        return _canonicalize_existing_case(real)
    return real


def paths_overlap(path_a: str, path_b: str) -> bool:
    """True if path_a and path_b refer to the same file or either is an ancestor directory of the other."""
    ca = path_a.lower() if sys.platform == "darwin" else os.path.normcase(path_a)
    cb = path_b.lower() if sys.platform == "darwin" else os.path.normcase(path_b)
    ca_clean = ca.rstrip(os.sep)
    cb_clean = cb.rstrip(os.sep)
    if ca_clean == cb_clean:
        return True
    return ca_clean.startswith(cb_clean + os.sep) or cb_clean.startswith(ca_clean + os.sep)


def db_path(project_id: str) -> Path:
    if not project_id:
        raise ValueError("project_id is required")
    d = config.ensure_state_dirs(project_id)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    p = d / "ops.db"
    if not p.exists():
        fd = os.open(str(p), os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
    if p.stat().st_mode & 0o777 != 0o600:
        os.chmod(p, 0o600)
    return p


def _row(r: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
    return dict(r) if r is not None else None


def _task_dict(r: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
    d = _row(r)
    if d is None:
        return None
    try:
        d["meta"] = json.loads(d.get("meta_json") or "{}")
    except ValueError:
        d["meta"] = {}
    return d


class Store:
    """Per-project ledger coordinated across projects via host-level flock on STATE_ROOT."""

    def __init__(self, project_id: str, *, read_only: bool = False, db_path_override: Optional[Path] = None):
        self.project_id = project_id
        self.read_only = read_only
        if read_only:
            self.path = Path(db_path_override) if db_path_override is not None else (config.STATE_ROOT / project_id / "ops.db")
            return
        self.path = Path(db_path_override) if db_path_override is not None else db_path(project_id)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = self._connect()
        try:
            conn.executescript(SCHEMA)
        finally:
            conn.close()
        self._secure_sidecars()

    # ------------------------------------------------------------------ plumbing
    def _connect(self, target_path: Optional[Path] = None) -> sqlite3.Connection:
        conn = sqlite3.connect(str(target_path or self.path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _secure_sidecars(self, target_path: Optional[Path] = None) -> None:
        base = target_path or self.path
        for suffix in ("-wal", "-shm"):
            side = Path(str(base) + suffix)
            try:
                if side.exists():
                    os.chmod(side, 0o600)
            except OSError:
                pass

    def _sibling_db_paths(self) -> List[Path]:
        root = config.ensure_state_dirs()
        out: List[Path] = []
        for p in sorted(root.glob("*/ops.db")):
            try:
                if p.resolve() != self.path.resolve():
                    out.append(p)
            except OSError:
                continue
        return out

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        if self.read_only:
            raise PermissionError("read-only store")
        host_lock = config.ensure_state_dirs() / ".host.lock"
        lock_fd = os.open(str(host_lock), os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    yield conn
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
                else:
                    conn.execute("COMMIT")
            finally:
                conn.close()
                self._secure_sidecars()
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        if self.read_only:
            conn = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
        else:
            conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    def journal_mode(self) -> str:
        with self._read() as c:
            return str(c.execute("PRAGMA journal_mode").fetchone()[0]).lower()

    def _verify_task_epoch_in_tx(
        self,
        c: sqlite3.Connection,
        task_id: Optional[str],
        epoch: Optional[int],
        seat_id: Optional[str] = None,
    ) -> None:
        """Transactional epoch check for task/lock mutations."""
        if not task_id:
            if epoch is not None:
                raise StaleEpochError("epoch specified without task_id")
            return
        row = c.execute("SELECT epoch FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            if epoch is not None and int(epoch) != 1:
                raise StaleEpochError(f"task {task_id} not found (expected epoch {epoch})")
            return
        cur_epoch = int(row["epoch"])
        if epoch is not None and int(epoch) != cur_epoch:
            raise StaleEpochError(f"task {task_id}: epoch {epoch} is stale (current {cur_epoch})")
        if seat_id:
            # If this seat had a run on task_id that was superseded and does not own the current epoch run, reject!
            sup = c.execute(
                "SELECT 1 FROM runs WHERE task_id=? AND seat_id=? AND epoch<?",
                (task_id, seat_id, cur_epoch),
            ).fetchone()
            cur_run = c.execute(
                "SELECT 1 FROM runs WHERE task_id=? AND seat_id=? AND epoch=?",
                (task_id, seat_id, cur_epoch),
            ).fetchone()
            if sup is not None and cur_run is None:
                raise StaleEpochError(
                    f"task {task_id}: seat {seat_id} belongs to a superseded epoch (< {cur_epoch})"
                )

    # ------------------------------------------------------------------ tasks
    def upsert_task(
        self,
        task_id: str,
        title: Optional[str] = None,
        tier: Optional[str] = None,
        status: Optional[str] = None,
        worktree: Optional[str] = None,
        branch: Optional[str] = None,
        repo: Optional[str] = None,
        assigned_seat: Optional[str] = None,
        pr_number: Optional[int] = None,
        scope_sha: Optional[str] = None,
        meta: Optional[Dict[str, Any]] = None,
        bump_epoch: bool = False,
        expected_epoch: Optional[int] = None,
    ) -> Dict[str, Any]:
        if not task_id:
            raise ValueError("task_id is required")
        values = {
            "title": title, "tier": tier.upper() if tier else None, "status": status, "worktree": worktree,
            "branch": branch, "repo": repo, "assigned_seat": assigned_seat, "pr_number": pr_number,
            "scope_sha": scope_sha,
        }
        fields = {k: v for k, v in values.items() if v is not None}
        now_ts = time.time()
        with self._tx() as c:
            row = c.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if expected_epoch is not None:
                cur_ep = 1 if row is None else int(row["epoch"])
                if row is None and int(expected_epoch) != 1:
                    raise StaleEpochError(f"task {task_id}: cannot create at expected_epoch {expected_epoch}")
                if row is not None and int(expected_epoch) != cur_ep:
                    raise StaleEpochError(
                        f"task {task_id}: expected_epoch {expected_epoch} is stale (current {cur_ep})"
                    )
            if row is None:
                c.execute(
                    "INSERT INTO tasks(task_id, project_id, title, updated_at) VALUES(?,?,?,?)",
                    (task_id, self.project_id, fields.pop("title", task_id), iso_now(now_ts)),
                )
                existing_meta: Dict[str, Any] = {}
                bump = False
            else:
                try:
                    existing_meta = json.loads(row["meta_json"] or "{}")
                except ValueError:
                    existing_meta = {}
                bump = bool(bump_epoch)
            if meta is not None:
                existing_meta.update(meta)
                fields["meta_json"] = json.dumps(existing_meta, ensure_ascii=False, sort_keys=True)
            fields["updated_at"] = iso_now(now_ts)
            sets = ", ".join(f"{k}=?" for k in fields)
            if bump:
                sets += ", epoch=epoch+1"
            c.execute(f"UPDATE tasks SET {sets} WHERE task_id=?", (*fields.values(), task_id))
            new = c.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if bump:
                old_runs = [
                    r["run_id"]
                    for r in c.execute(
                        "SELECT run_id FROM runs WHERE task_id=? AND epoch<?",
                        (task_id, new["epoch"]),
                    ).fetchall()
                ]
                c.execute(
                    "UPDATE runs SET status='superseded', finished_at=COALESCE(finished_at, ?) "
                    "WHERE task_id=? AND epoch<? AND finished_at IS NULL",
                    (now_ts, task_id, new["epoch"]),
                )
                for rid in old_runs:
                    c.execute("DELETE FROM leases WHERE holder_run_id=?", (rid,))
            if status in TERMINAL_RUN_STATUSES | {"archived", "shelved"}:
                c.execute("DELETE FROM leases WHERE holder_run_id IN "
                          "(SELECT run_id FROM runs WHERE task_id=? AND epoch=?)",(task_id,new["epoch"]))
                run_st = status if status in TERMINAL_RUN_STATUSES else "done"
                c.execute("UPDATE runs SET status=?, finished_at=? WHERE task_id=? AND epoch=? AND finished_at IS NULL "
                          "AND status NOT IN ("+",".join("?" for _ in TERMINAL_RUN_STATUSES)+")",
                          (run_st,now_ts,task_id,new["epoch"],*TERMINAL_RUN_STATUSES))
                c.execute("UPDATE runs SET finished_at=? WHERE task_id=? AND epoch=? AND finished_at IS NULL",
                          (now_ts,task_id,new["epoch"]))
            return _task_dict(new)  # type: ignore[return-value]

    def get_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        with self._read() as c:
            return _task_dict(c.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone())

    def list_tasks(self, status: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._read() as c:
            if status:
                rows = c.execute("SELECT * FROM tasks WHERE status=? ORDER BY updated_at DESC", (status,))
            else:
                rows = c.execute("SELECT * FROM tasks ORDER BY updated_at DESC")
            return [_task_dict(r) for r in rows.fetchall()]  # type: ignore[misc]

    def assert_current_epoch(self, task_id: str, epoch: int) -> Dict[str, Any]:
        task = self.get_task(task_id)
        if task is None:
            raise TaskNotFoundError(task_id)
        if int(epoch) != int(task["epoch"]):
            raise StaleEpochError(f"task {task_id}: epoch {epoch} is stale (current {task['epoch']})")
        return task

    # ------------------------------------------------------------------ runs
    def start_run(
        self,
        task_id: str,
        epoch: int,
        seat_id: str = "",
        host: str = "",
        model: str = "",
        pid: Optional[int] = None,
        status: str = "running",
    ) -> Dict[str, Any]:
        epoch = int(epoch)
        if status in TERMINAL_RUN_STATUSES:
            raise ValueError("run cannot start with a terminal status")
        now = time.time()
        with self._tx() as c:
            task = c.execute("SELECT epoch,status FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if task and task["status"] in TERMINAL_RUN_STATUSES:
                raise StaleEpochError("任务已结束，请先显式开启下一代")
            if task is None:
                raise TaskNotFoundError(task_id)
            if epoch != int(task["epoch"]):
                raise StaleEpochError(f"task {task_id}: cannot start run at epoch {epoch} (current {task['epoch']})")
            dup = c.execute("SELECT run_id, seat_id FROM runs WHERE task_id=? AND epoch=?", (task_id, epoch)).fetchone()
            if dup is not None:
                raise EpochConflictError(
                    f"task {task_id} epoch {epoch} already owned by run {dup['run_id']} (seat {dup['seat_id']})"
                )
            run_id = f"run-{task_id}-e{epoch}-{uuid.uuid4().hex[:8]}"
            c.execute(
                "INSERT INTO runs(run_id, task_id, epoch, seat_id, host, model, status, pid, started_at, heartbeat_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (run_id, task_id, epoch, seat_id, host, model, status, pid, now, now),
            )
            sets, args = ["status='running'", "updated_at=?"], [iso_now(now)]
            if seat_id:
                sets.append("assigned_seat=?")
                args.append(seat_id)
            c.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE task_id=?", (*args, task_id))
            return _row(c.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone())  # type: ignore

    def update_run_heartbeat(self, run_id: str, epoch: int, status: Optional[str] = None) -> Dict[str, Any]:
        epoch = int(epoch)
        now = time.time()
        with self._tx() as c:
            run = c.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if run is None:
                raise RunNotFoundError(run_id)
            task = c.execute("SELECT epoch,status FROM tasks WHERE task_id=?", (run["task_id"],)).fetchone()
            current = None if task is None else int(task["epoch"])
            if epoch != int(run["epoch"]) or current is None or int(run["epoch"]) != current:
                raise StaleEpochError(
                    f"run {run_id}: epoch {epoch} (run epoch {run['epoch']}) is stale; task epoch is {current}"
                )
            if run["finished_at"] is not None or run["status"] in TERMINAL_RUN_STATUSES:
                if status == run["status"]:
                    return dict(run)
                raise StaleEpochError("终态运行不能接收新心跳")
            if task["status"] in TERMINAL_RUN_STATUSES:
                raise StaleEpochError("任务已结束，拒绝旧心跳")
            finished = now if (status and status in TERMINAL_RUN_STATUSES) else None
            if finished:
                c.execute("DELETE FROM leases WHERE holder_run_id=?",(run_id,))
            c.execute(
                "UPDATE runs SET heartbeat_at=?, status=COALESCE(?, status), "
                "finished_at=COALESCE(?, finished_at) WHERE run_id=?",
                (now, status, finished, run_id),
            )
            return _row(c.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone())  # type: ignore

    def finish_open_runs(
        self,
        task_id: str,
        seat_id: str = "",
        status: str = "done",
        epoch: Optional[int] = None,
    ) -> int:
        now = time.time()
        conds = ["task_id=?", "finished_at IS NULL"]
        args: List[Any] = [task_id]
        if seat_id:
            conds.append("seat_id=?")
            args.append(seat_id)
        if epoch is not None:
            conds.append("epoch=?")
            args.append(int(epoch))
        where = " AND ".join(conds)
        with self._tx() as c:
            rids = [r["run_id"] for r in c.execute(f"SELECT run_id FROM runs WHERE {where}", args).fetchall()]
            if not rids:
                return 0
            ph = ",".join("?" for _ in rids)
            c.execute(f"DELETE FROM leases WHERE holder_run_id IN ({ph})", rids)
            c.execute(
                f"UPDATE runs SET status=?, heartbeat_at=?, finished_at=? WHERE run_id IN ({ph})",
                (status, now, now, *rids),
            )
            return len(rids)

    def get_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        with self._read() as c:
            return _row(c.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone())

    def list_runs(self, task_id: Optional[str] = None, active_only: bool = False) -> List[Dict[str, Any]]:
        q, args = "SELECT * FROM runs", []
        conds = []
        if task_id:
            conds.append("task_id=?")
            args.append(task_id)
        if active_only:
            ph = ",".join("?" for _ in TERMINAL_RUN_STATUSES)
            conds.append(f"finished_at IS NULL AND status NOT IN ({ph})")
            args.extend(sorted(TERMINAL_RUN_STATUSES))
        if conds:
            q += " WHERE " + " AND ".join(conds)
        q += " ORDER BY started_at DESC"
        with self._read() as c:
            return [dict(r) for r in c.execute(q, args).fetchall()]

    # ------------------------------------------------------------------ leases
    def lease_defaults(self, resource_id: str) -> Dict[str, Any]:
        try:
            cfg = config.load_project_config(self.project_id)
        except (FileNotFoundError, ValueError, OSError):
            cfg = {}
        spec = (cfg.get("leases") or {}).get(resource_id) or {}
        if not spec:
            # Check across all project configs so host-wide resources have consistent capacity
            for pcfg in config.list_projects():
                s = (pcfg.get("leases") or {}).get(resource_id)
                if s:
                    spec = s
                    break
        if not spec and resource_id == "cpu_heavy":
            spec = {"capacity": 2, "ttl_sec": DEFAULT_LEASE_TTL_SEC, "description": "Default heavy build/test concurrency limit"}
        return {
            "capacity": int(spec.get("capacity", 1)),
            "ttl_sec": int(spec.get("ttl_sec", DEFAULT_LEASE_TTL_SEC)),
            "description": spec.get("description", ""),
            "configured": bool(spec),
        }

    def _reclaim_and_collect_sibling_leases(
        self, resource_id: str, now: float
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        reclaimed: List[Dict[str, Any]] = []
        live: List[Dict[str, Any]] = []
        for sib_path in self._sibling_db_paths():
            try:
                sc = self._connect(sib_path)
                try:
                    sc.execute("BEGIN IMMEDIATE")
                    try:
                        rows = [
                            dict(r)
                            for r in sc.execute(
                                "SELECT * FROM leases WHERE resource_id=? ORDER BY slot",
                                (resource_id,),
                            )
                        ]
                        for r in rows:
                            reason = None
                            if r["expires_at"] is not None and r["expires_at"] < now:
                                reason = "expired"
                            elif pid_is_dead(r["holder_pid"]):
                                reason = "holder_pid_dead"
                            if reason:
                                sc.execute(
                                    "DELETE FROM leases WHERE resource_id=? AND slot=?",
                                    (resource_id, r["slot"]),
                                )
                                reclaimed.append({**r, "reason": reason, "project_db": str(sib_path)})
                            else:
                                live.append({**r, "project_db": str(sib_path)})
                        sc.execute("COMMIT")
                    except Exception:
                        sc.execute("ROLLBACK")
                finally:
                    sc.close()
                    self._secure_sidecars(sib_path)
            except sqlite3.Error:
                continue
        return reclaimed, live

    def acquire_lease(
        self,
        resource_id: str,
        holder_run_id: str,
        holder_pid: Optional[int] = None,
        holder_seat: str = "",
        capacity: Optional[int] = None,
        ttl_sec: Optional[int] = None,
        epoch: Optional[int] = None,
    ) -> Dict[str, Any]:
        if not resource_id or not holder_run_id:
            raise ValueError("resource_id and holder_run_id are required")
        defaults = self.lease_defaults(resource_id)
        max_cap = defaults["capacity"]
        if capacity is not None:
            if int(capacity) < 1:
                raise ValueError("capacity must be >= 1")
            if defaults.get("configured") and int(capacity) > max_cap:
                raise ValueError(
                    f"capacity {capacity} exceeds configured host maximum {max_cap} for {resource_id}"
                )
            cap = int(capacity)
        else:
            cap = max_cap
        ttl = int(ttl_sec if ttl_sec is not None else defaults["ttl_sec"])
        now = time.time()
        with self._tx() as c:
            # Epoch fencing check on holder_run_id if registered in runs table
            run = c.execute("SELECT * FROM runs WHERE run_id=?", (holder_run_id,)).fetchone()
            if run is not None:
                task = c.execute("SELECT epoch,status FROM tasks WHERE task_id=?", (run["task_id"],)).fetchone()
                cur_epoch = None if task is None else int(task["epoch"])
                if (
                    run["status"] in TERMINAL_RUN_STATUSES or run["finished_at"] is not None
                    or cur_epoch is None or task["status"] in TERMINAL_RUN_STATUSES
                    or int(run["epoch"]) != cur_epoch
                    or (epoch is not None and int(epoch) != cur_epoch)
                ):
                    raise StaleEpochError(
                        f"run {holder_run_id} (epoch {run['epoch']}, status {run['status']}) is stale; "
                        f"current task epoch is {cur_epoch}"
                    )
            elif epoch is not None:
                raise StaleEpochError(f"run {holder_run_id} not found for epoch verification (epoch={epoch})")

            sib_reclaimed, sib_live = self._reclaim_and_collect_sibling_leases(resource_id, now)
            rows = [dict(r) for r in c.execute("SELECT * FROM leases WHERE resource_id=? ORDER BY slot", (resource_id,))]
            reclaimed, live = list(sib_reclaimed), list(sib_live)
            for r in rows:
                reason = None
                if r["expires_at"] is not None and r["expires_at"] < now:
                    reason = "expired"
                elif pid_is_dead(r["holder_pid"]):
                    reason = "holder_pid_dead"
                else:
                    # Also check if holder_run_id in this DB was superseded
                    hr = c.execute("SELECT task_id, epoch, status FROM runs WHERE run_id=?", (r["holder_run_id"],)).fetchone()
                    if hr is not None:
                        ht = c.execute("SELECT epoch FROM tasks WHERE task_id=?", (hr["task_id"],)).fetchone()
                        if hr["status"] in TERMINAL_RUN_STATUSES or (ht is not None and int(hr["epoch"]) != int(ht["epoch"])):
                            reason = "stale_epoch"
                if reason:
                    c.execute("DELETE FROM leases WHERE resource_id=? AND slot=?", (resource_id, r["slot"]))
                    reclaimed.append({**r, "reason": reason})
                else:
                    live.append(r)

            base = {"resource_id": resource_id, "capacity": cap, "reclaimed": reclaimed}
            mine = [r for r in live if r["holder_run_id"] == holder_run_id and "project_db" not in r]
            if mine:
                slot = mine[0]["slot"]
                c.execute(
                    "UPDATE leases SET expires_at=?, holder_pid=COALESCE(?, holder_pid), "
                    "holder_seat=CASE WHEN ?='' THEN holder_seat ELSE ? END WHERE resource_id=? AND slot=?",
                    (now + ttl, holder_pid, holder_seat, holder_seat, resource_id, slot),
                )
                return {**base, "acquired": True, "renewed": True, "slot": slot, "expires_at": now + ttl,
                        "in_use": len(live)}
            if len(live) >= cap:
                return {**base, "acquired": False, "holders": live, "in_use": len(live)}
            used = {r["slot"] for r in live}
            for slot in range(cap):
                if slot not in used:
                    c.execute(
                        "INSERT INTO leases(resource_id, slot, holder_run_id, holder_pid, holder_seat, acquired_at,"
                        " expires_at) VALUES(?,?,?,?,?,?,?)",
                        (resource_id, slot, holder_run_id, holder_pid, holder_seat, now, now + ttl),
                    )
                    return {**base, "acquired": True, "renewed": False, "slot": slot, "expires_at": now + ttl,
                            "in_use": len(live) + 1}
            return {**base, "acquired": False, "holders": live, "in_use": len(live)}

    def release_lease(self, resource_id: str, holder_run_id: str) -> Dict[str, Any]:
        with self._tx() as c:
            slots = [r["slot"] for r in c.execute(
                "SELECT slot FROM leases WHERE resource_id=? AND holder_run_id=?", (resource_id, holder_run_id))]
            c.execute("DELETE FROM leases WHERE resource_id=? AND holder_run_id=?", (resource_id, holder_run_id))
        return {"resource_id": resource_id, "holder_run_id": holder_run_id, "released": bool(slots), "slots": slots}

    def list_leases(self, resource_id: Optional[str] = None) -> List[Dict[str, Any]]:
        now = time.time()
        with self._read() as c:
            if resource_id:
                rows = c.execute("SELECT * FROM leases WHERE resource_id=? ORDER BY slot", (resource_id,))
            else:
                rows = c.execute("SELECT * FROM leases ORDER BY resource_id, slot")
            out = []
            for r in rows.fetchall():
                d = dict(r)
                d["expired"] = d["expires_at"] is not None and d["expires_at"] < now
                d["holder_pid_dead"] = pid_is_dead(d["holder_pid"])
                out.append(d)
            return out

    # ------------------------------------------------------------------ file locks
    def _locks_covering(self, c: sqlite3.Connection, path: str, include_siblings: bool = True) -> List[Dict[str, Any]]:
        """Bidirectional overlap: exact lock, ancestor directory lock, or descendant child lock across host DBs."""
        hits: List[Dict[str, Any]] = []
        for r in c.execute("SELECT * FROM file_locks"):
            lp = r["file_path"]
            if paths_overlap(path, lp):
                hits.append({**dict(r), "project_id": self.project_id})
        if include_siblings:
            for sib_path in self._sibling_db_paths():
                try:
                    sc = self._connect(sib_path)
                    try:
                        sib_proj = sib_path.parent.name
                        for r in sc.execute("SELECT * FROM file_locks"):
                            lp = r["file_path"]
                            if paths_overlap(path, lp):
                                hits.append({**dict(r), "project_id": sib_proj})
                    finally:
                        sc.close()
                except sqlite3.Error:
                    continue
        hits.sort(key=lambda d: (d["file_path"] != path, -len(d["file_path"])))
        return hits

    def acquire_file_lock(
        self,
        file_path: str,
        holder_task_id: str,
        holder_seat: str,
        epoch: Optional[int] = None,
        base_dir: Optional[str] = None,
    ) -> Dict[str, Any]:
        path = normalize_path(file_path, base_dir=base_dir)
        now = time.time()
        with self._tx() as c:
            self._verify_task_epoch_in_tx(c, holder_task_id, epoch, holder_seat)
            for h in self._locks_covering(c, path, include_siblings=True):
                if (
                    h.get("project_id", self.project_id) != self.project_id
                    or (h["holder_task_id"], h["holder_seat"]) != (holder_task_id, holder_seat)
                ):
                    return {"acquired": False, "file_path": path, "holder": h}
            existing = c.execute("SELECT * FROM file_locks WHERE file_path=?", (path,)).fetchone()
            if existing is not None:
                return {"acquired": True, "file_path": path, "already_held": True, "holder": dict(existing)}
            c.execute(
                "INSERT INTO file_locks(file_path, holder_task_id, holder_seat, acquired_at) VALUES(?,?,?,?)",
                (path, holder_task_id, holder_seat, now),
            )
            return {"acquired": True, "file_path": path, "already_held": False,
                    "holder": {"file_path": path, "holder_task_id": holder_task_id,
                               "holder_seat": holder_seat, "acquired_at": now}}

    def release_file_lock(
        self,
        file_path: str,
        holder_task_id: Optional[str] = None,
        holder_seat: Optional[str] = None,
        epoch: Optional[int] = None,
        base_dir: Optional[str] = None,
    ) -> Dict[str, Any]:
        path = normalize_path(file_path, base_dir=base_dir)
        with self._tx() as c:
            if holder_task_id or epoch is not None:
                self._verify_task_epoch_in_tx(c, holder_task_id, epoch, holder_seat)
            row = c.execute("SELECT * FROM file_locks WHERE file_path=?", (path,)).fetchone()
            if row is None:
                # Check case-insensitive exact match in same table
                for cand in c.execute("SELECT * FROM file_locks").fetchall():
                    if cand["file_path"].lower() == path.lower() and sys.platform == "darwin":
                        row = cand
                        path = cand["file_path"]
                        break
            if row is None:
                return {"released": False, "file_path": path, "reason": "not_locked"}
            if (holder_task_id is not None and row["holder_task_id"] != holder_task_id) or (
                holder_seat is not None and row["holder_seat"] != holder_seat
            ):
                return {"released": False, "file_path": path, "reason": "held_by_other", "holder": dict(row)}
            c.execute("DELETE FROM file_locks WHERE file_path=?", (path,))
            return {"released": True, "file_path": path, "holder": dict(row)}

    def check_file_lock(self, file_path: str, base_dir: Optional[str] = None) -> Dict[str, Any]:
        path = normalize_path(file_path, base_dir=base_dir)
        with self._read() as c:
            hits = self._locks_covering(c, path, include_siblings=True)
        if not hits:
            return {"locked": False, "file_path": path}
        return {"locked": True, **hits[0], "file_path": path, "locked_path": hits[0]["file_path"]}

    def list_file_locks(self) -> List[Dict[str, Any]]:
        with self._read() as c:
            return [dict(r) for r in c.execute("SELECT * FROM file_locks ORDER BY file_path").fetchall()]


# ---------------------------------------------------------------------- module-level convenience API
def get_store(project_id: str) -> Store:
    return Store(project_id)


def upsert_task(project_id: str, task_id: str, **kwargs: Any) -> Dict[str, Any]:
    return Store(project_id).upsert_task(task_id, **kwargs)


def list_tasks(project_id: str, status: Optional[str] = None) -> List[Dict[str, Any]]:
    return Store(project_id).list_tasks(status)


def start_run(
    project_id: str,
    task_id: str,
    epoch: int,
    seat_id: str = "",
    host: str = "",
    model: str = "",
    pid: Optional[int] = None,
) -> Dict[str, Any]:
    return Store(project_id).start_run(task_id, epoch, seat_id, host, model, pid)


def update_run_heartbeat(
    project_id: str, run_id: str, epoch: int, status: Optional[str] = None
) -> Dict[str, Any]:
    return Store(project_id).update_run_heartbeat(run_id, epoch, status)


def acquire_lease(
    project_id: str,
    resource_id: str,
    holder_run_id: str,
    holder_pid: Optional[int] = None,
    holder_seat: str = "",
    capacity: Optional[int] = None,
    ttl_sec: Optional[int] = None,
    epoch: Optional[int] = None,
) -> Dict[str, Any]:
    return Store(project_id).acquire_lease(
        resource_id, holder_run_id, holder_pid, holder_seat, capacity, ttl_sec, epoch=epoch
    )


def release_lease(project_id: str, resource_id: str, holder_run_id: str) -> Dict[str, Any]:
    return Store(project_id).release_lease(resource_id, holder_run_id)


def list_leases(project_id: str, resource_id: Optional[str] = None) -> List[Dict[str, Any]]:
    st = Store(project_id, read_only=True)
    return st.list_leases(resource_id) if st.path.exists() else []


def acquire_file_lock(
    project_id: str,
    file_path: str,
    holder_task_id: str,
    holder_seat: str,
    epoch: Optional[int] = None,
    base_dir: Optional[str] = None,
) -> Dict[str, Any]:
    return Store(project_id).acquire_file_lock(
        file_path, holder_task_id, holder_seat, epoch=epoch, base_dir=base_dir
    )


def release_file_lock(
    project_id: str,
    file_path: str,
    holder_task_id: Optional[str] = None,
    holder_seat: Optional[str] = None,
    epoch: Optional[int] = None,
    base_dir: Optional[str] = None,
) -> Dict[str, Any]:
    return Store(project_id).release_file_lock(
        file_path, holder_task_id, holder_seat, epoch=epoch, base_dir=base_dir
    )


def check_file_lock(project_id: str, file_path: str, base_dir: Optional[str] = None) -> Dict[str, Any]:
    return Store(project_id).check_file_lock(file_path, base_dir=base_dir)
