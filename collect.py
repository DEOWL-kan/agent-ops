#!/usr/bin/env python3
"""Multi-project live collector for agent-ops Web board (127.0.0.1:18900).

Aggregates:
1. Real-time session telemetry (ctx %, ctx tokens, tok/s, rolling tok/s) from
   ~/.local/state/agent-ops/telemetry/*.json (written by AGY statusline.sh & Claude statusline-with-ctx.sh).
2. Read-only SQLite state from ~/.local/state/agent-ops/<project>/ops.db
   (tasks, runs, leases, file_locks) + tail of events.jsonl (last 30 events)
   without importing store.py.
3. 4-Pool orthogonal model quota & role/tier routing matrix from config.py.
4. Per-project adapter snapshots with fault isolation (observed_at, stale, collect_error).
5. Atomically writes ~/.local/state/agent-ops/board-snapshot.json (0600).
"""
from __future__ import annotations

import datetime
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

import config
from adapters import collect_for_project
from live_board import build_live_board

RUN_HISTORY_LIMIT = 25

POOL_NOTES = {
    "agy_gemini":"总控、Flutter 写席和 Codex 代码审查",
    "agy_claude":"备用设计，与 AGY GPT 共用额度",
    "agy_gpt":"与 AGY Claude 共用额度",
    "codex_cli":"设计、调研、工程与异构审查",
}


def apply_native_limits(pools,limits):
    now=time.time()
    for key,group in (("agy_gemini","gemini"),("agy_claude","claude_gpt"),("agy_gpt","claude_gpt")):
        row=limits.get(group)
        if not row or row["reset_at"]<=now or (row["remaining_pct"] and now-row["observed_at"]>300):
            continue
        pct=row["remaining_pct"]
        pools[key].update(row,quota_source="agy-native",badge=f"剩余 {pct:g}%",
                          status="exhausted" if pct==0 else "low" if pct<15 else "healthy")
    pct=config.native_remaining("codex")
    if pct is not None:
        pools["codex_cli"].update(remaining_pct=pct,quota_source="codex-native",badge=f"剩余 {pct:g}%",
                                  status="exhausted" if pct==0 else "low" if pct<15 else "healthy")


def _now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _resolve_state_root(state_root: Optional[Path] = None) -> Path:
    if state_root is not None:
        return Path(state_root).resolve()
    env_dir = os.environ.get("AGENT_OPS_STATE_DIR")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return config.STATE_ROOT


def atomic_write_json(path: Path, data: Dict[str, Any]) -> None:
    """Atomically write JSON file with 0600 permissions."""
    os.makedirs(path.parent, mode=0o700, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp-board-", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, str(path))
        os.chmod(str(path), 0o600)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def read_telemetry(telemetry_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Read all session telemetry JSON files from ~/.local/state/agent-ops/telemetry/*.json."""
    tdir = telemetry_dir if telemetry_dir is not None else (_resolve_state_root() / "telemetry")
    if not tdir.is_dir():
        return []

    sessions: List[Dict[str, Any]] = []
    now = time.time()
    for p in sorted(tdir.glob("*.json")):
        if p.name.startswith("."):
            continue
        try:
            with open(p, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if not isinstance(raw, dict):
                continue
            ctx_tokens = int(raw.get("ctx_tokens") or 0)
            ctx_window = int(raw.get("ctx_window") or 1_000_000)
            if ctx_window <= 0:
                ctx_window = 1_000_000
            ctx_pct = raw.get("ctx_pct")
            if ctx_pct is None:
                ctx_pct = round((ctx_tokens / ctx_window) * 100.0, 1)
            else:
                ctx_pct = round(float(ctx_pct), 1)
            if not math.isfinite(ctx_pct):
                continue

            host = str(raw.get("host") or "agy").lower()
            is_agy = host == "agy"
            override = str(raw.get("auto_compact_override") or "").strip()
            compact_pct = config.AGY_AUTO_COMPACT_PCT if is_agy else 80.0
            if is_agy and override:
                try:
                    pct = float(override.removesuffix("%"))
                    if 0 < pct <= 100:
                        compact_pct = pct
                except ValueError:
                    pass
            rotation_pct = min(config.AGY_ROTATE_PCT, compact_pct) if is_agy else 80.0
            compactions = int(raw.get("compaction_count") or 0)

            tok_per_sec = round(float(raw.get("tok_per_sec") or 0.0), 1)
            rolling_tps = round(
                float(raw.get("rolling_tok_per_sec") or tok_per_sec), 1
            )
            updated_epoch = float(raw.get("updated_epoch") or p.stat().st_mtime)
            age_sec = max(0, int(round(now - updated_epoch)))
            is_stale = age_sec > 600

            sessions.append(
                {
                    "host": host,
                    "session_id": str(raw.get("session_id") or p.stem),
                    "project_id": str(raw.get("project_id") or ""),
                    "seat_id": str(raw.get("seat_id") or ""),
                    "orca_terminal_handle": str(raw.get("orca_terminal_handle") or ""),
                    "model": str(raw.get("model") or "unknown"),
                    "effort": str(raw.get("effort") or ""),
                    "ctx_tokens": ctx_tokens,
                    "peak_ctx_tokens": int(raw.get("peak_ctx_tokens") or ctx_tokens),
                    "ctx_window": ctx_window,
                    "ctx_pct": ctx_pct,
                    "compaction_count": compactions,
                    "auto_compact_override": override,
                    "compact_pct": compact_pct,
                    "rotation_pct": rotation_pct,
                    "needs_checkpoint": bool(
                        raw.get("needs_checkpoint")
                        or ctx_pct >= float(getattr(config, "AGY_CHECKPOINT_PCT", 70.0))
                        or compactions >= 1
                    ),
                    "needs_rotation": bool(
                        raw.get("needs_rotation")
                        or ctx_pct >= rotation_pct
                    ),
                    "tok_per_sec": tok_per_sec,
                    "rolling_tok_per_sec": rolling_tps,
                    "last_out_tokens": int(raw.get("last_out_tokens") or 0),
                    "last_turn_sec": round(float(raw.get("last_turn_sec") or 0.0), 1),
                    "agent_state": str(raw.get("agent_state") or "idle"),
                    "active_subagents": int(raw.get("active_subagents") or 0),
                    "active_tasks": int(raw.get("active_tasks") or 0),
                    "quota_remaining_fraction": raw.get("quota_remaining_fraction"),
                    "cwd": str(raw.get("cwd") or ""),
                    "updated_at": str(
                        raw.get("updated_at")
                        or datetime.datetime.fromtimestamp(updated_epoch)
                        .astimezone()
                        .isoformat(timespec="seconds")
                    ),
                    "updated_epoch": updated_epoch,
                    "age_sec": age_sec,
                    "stale": is_stale,
                }
            )
        except Exception:
            continue

    sessions.sort(key=lambda s: s.get("updated_epoch", 0.0), reverse=True)
    return sessions


def _read_ops_db(db_path: Path) -> Dict[str, List[Dict[str, Any]]]:
    """Read the working set from ops.db without modifying its rows."""
    empty: Dict[str, List[Dict[str, Any]]] = {
        "tasks": [],
        "runs": [],
        "leases": [],
        "file_locks": [],
        "events": [],
    }
    if not db_path.is_file():
        return empty

    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        now = time.time()
        out: Dict[str, List[Dict[str, Any]]] = {}
        for table in empty:
            rows_list: List[Dict[str, Any]] = []
            try:
                if table == "runs":
                    order = " ORDER BY COALESCE(finished_at, heartbeat_at, started_at) DESC, run_id DESC"
                    active = conn.execute("SELECT * FROM runs WHERE finished_at IS NULL" + order)
                    history = conn.execute("SELECT * FROM runs WHERE finished_at IS NOT NULL" + order + " LIMIT ?",
                                           (RUN_HISTORY_LIMIT,))
                    rows = active.fetchall() + history.fetchall()
                elif table == "events":
                    rows = conn.execute("SELECT * FROM events ORDER BY ts DESC LIMIT 30")
                else:
                    rows = conn.execute(f"SELECT * FROM {table}")
                for r in rows:
                    item = dict(r)
                    if table == "leases" and item.get("expires_at") is not None:
                        rem = int(round(float(item["expires_at"]) - now))
                        item["remaining_sec"] = max(0, rem)
                        item["expired"] = rem <= 0
                    if table == "events":
                        try:
                            item["payload"] = json.loads(item.get("payload") or item.get("payload_json") or "{}")
                        except (ValueError, TypeError):
                            item["payload"] = {}
                    rows_list.append(item)
            except sqlite3.Error:
                if table=="tasks":
                    out["unavailable"] = True
                rows_list = []
            out[table] = rows_list
        return out
    except Exception:
        return {**empty,"unavailable": True}
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _read_recent_events(events_path: Path, limit: int = 30) -> List[Dict[str, Any]]:
    """Read tail of events.jsonl (up to last `limit` events, newest first)."""
    if not events_path.is_file():
        return []
    try:
        size = events_path.stat().st_size
        tail_bytes = 128 * 1024
        with open(events_path, "rb") as f:
            if size > tail_bytes:
                f.seek(size - tail_bytes)
                f.readline()
            chunk = f.read().decode("utf-8", errors="replace")
        items: List[Dict[str, Any]] = []
        for line in chunk.splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    items.append(obj)
            except Exception:
                continue
        return list(reversed(items[-limit:]))
    except Exception:
        return []


def build_model_pools_summary(
    sessions: Optional[List[Dict[str, Any]]] = None, *, state_root: Optional[Path] = None,
) -> Dict[str, Dict[str, Any]]:
    """Build 4-pool quota & routing status from config.MODEL_POOLS + live session telemetry."""
    observed_by_pool: Dict[str, int] = {}
    for s in sessions or []:
        if s.get("stale"):
            continue
        q = s.get("quota_remaining_fraction")
        if q is None:
            continue
        try:
            q_pct = max(0, min(100, int(round(float(q) * 100))))
        except (TypeError, ValueError):
            continue
        m_low = str(s.get("model") or "").lower()
        if "opus" in m_low or "sonnet" in m_low or "claude" in m_low:
            observed_by_pool.setdefault("agy_claude", q_pct)
        elif "gpt-oss" in m_low:
            observed_by_pool.setdefault("agy_gpt", q_pct)
        elif m_low in config.MODEL_POOLS["codex_cli"]["models"]:
            observed_by_pool.setdefault("codex_cli", q_pct)
        elif "gemini" in m_low:
            observed_by_pool.setdefault("agy_gemini", q_pct)

    pools: Dict[str, Dict[str, Any]] = {}
    for pool_id, meta in config.MODEL_POOLS.items():
        if pool_id in observed_by_pool:
            rem_pct = observed_by_pool[pool_id]
            badge = f"剩余 {rem_pct}%"
            source = "telemetry"
        else:
            rem_pct = None
            badge = "额度未观测"
            source = "configured_baseline"
        status = "unknown"
        if source == "telemetry":
            status = "exhausted" if rem_pct == 0 else "low" if rem_pct < 15 else "healthy"
        pools[pool_id] = {
            "id": pool_id,
            "label": meta.get("label", pool_id),
            "provider": meta.get("provider", "agy"),
            "models": list(meta.get("models", [])),
            "remaining_pct": rem_pct,
            "badge": badge,
            "quota_source": source,
            "status": status,
            "note": POOL_NOTES.get(pool_id,""),
        }
    apply_native_limits(pools,config.agy_limits(state_root=state_root))
    return pools


def _build_lease_lanes(
    project_cfgs: List[Dict[str, Any]],
    db_leases_by_project: Dict[str, List[Dict[str, Any]]],
) -> Dict[str, Any]:
    """Build structured view of CPU 2-lane and real-device exclusive leases."""
    lanes: Dict[str, Any] = {}
    for pcfg in project_cfgs:
        pid = str(pcfg.get("id") or "")
        lease_defs = pcfg.get("leases") or {}
        active_rows = db_leases_by_project.get(pid, [])
        for res_id, res_cfg in lease_defs.items():
            cap = int(res_cfg.get("capacity") or 1)
            ttl_sec = int(res_cfg.get("ttl_sec") or 1800)
            key = res_id if res_id not in lanes else f"{pid}:{res_id}"
            slot_map: Dict[int, Dict[str, Any]] = {}
            for row in active_rows:
                if row.get("resource_id") == res_id and not row.get("expired", False):
                    try:
                        slot_idx = int(row.get("slot") or 0)
                    except (TypeError, ValueError):
                        slot_idx = 0
                    slot_map[slot_idx] = row

            slots: List[Dict[str, Any]] = []
            for idx in range(cap):
                holder = slot_map.get(idx)
                slots.append(
                    {
                        "slot": idx,
                        "occupied": holder is not None,
                        "holder_run_id": holder.get("holder_run_id") if holder else None,
                        "holder_pid": holder.get("holder_pid") if holder else None,
                        "holder_seat": holder.get("holder_seat") if holder else None,
                        "remaining_sec": holder.get("remaining_sec") if holder else None,
                        "expires_at": holder.get("expires_at") if holder else None,
                    }
                )
            lanes[key] = {
                "resource_id": res_id,
                "project_id": pid,
                "capacity": cap,
                "ttl_sec": ttl_sec,
                "description": res_cfg.get("description", ""),
                "occupied_count": sum(1 for s in slots if s["occupied"]),
                "slots": slots,
            }
    return lanes


def collect_snapshot(
    project_filter: str = "all",
    state_root: Optional[Path] = None,
    cmd_runner: Optional[Callable[[List[str], float], Tuple[int, str, str]]] = None,
    project_reader: Callable[..., dict] = collect_for_project,
    persist: bool = True,
    *, patrol: bool = False,
) -> Dict[str, Any]:
    """Collect the requested projects and optionally update the disk snapshot."""
    sroot = _resolve_state_root(state_root)
    os.makedirs(sroot, mode=0o700, exist_ok=True)
    os.makedirs(sroot / "telemetry", mode=0o700, exist_ok=True)

    sessions = read_telemetry(sroot / "telemetry")
    model_pools = build_model_pools_summary(sessions,state_root=sroot)

    project_cfgs = config.list_projects()
    all_project_cfgs = project_cfgs
    if project_filter != "all":
        project_cfgs = [p for p in project_cfgs if p.get("id") == project_filter]

    def session_project(session: dict) -> str:
        if session.get("project_id"):
            return session["project_id"]
        cwd = Path(session["cwd"]) if session.get("cwd") else None
        if cwd:
            for pcfg in all_project_cfgs:
                if pcfg.get("root") and cwd.is_relative_to(Path(pcfg["root"])):
                    return pcfg["id"]
        return ""

    for session in sessions:
        session["project_id"] = session_project(session)
    if project_filter != "all":
        sessions = [s for s in sessions if s["project_id"] == project_filter]

    projects_data: Dict[str, Dict[str, Any]] = {}
    db_leases_by_project: Dict[str, List[Dict[str, Any]]] = {}
    all_file_locks: List[Dict[str, Any]] = []
    all_events: List[Dict[str, Any]] = []
    all_db_tasks: List[Dict[str, Any]] = []
    all_runs: List[Dict[str, Any]] = []
    errors: List[str] = []
    any_stale = False

    for pcfg in project_cfgs:
        pid = str(pcfg.get("id") or "")
        if not pid:
            continue
        p_snap = project_reader(pcfg, cmd_runner=cmd_runner).copy()
        p_state_dir = sroot / pid
        db_state = _read_ops_db(p_state_dir / "ops.db")
        if db_state.get("unavailable"):
            p_snap.update(stale=True,collect_error="任务数据库不可用")
        p_events = _read_recent_events(p_state_dir / "events.jsonl", limit=30)
        known_ids = {event.get("id") for event in p_events if event.get("id")}
        p_events.extend(event for event in db_state["events"] if event.get("id") not in known_ids)
        p_events.sort(key=lambda e: float(e.get("ts") or 0.0), reverse=True)
        p_events = p_events[:30]

        p_snap["db_tasks"] = db_state["tasks"]
        p_snap["runs"] = db_state["runs"]
        p_snap["leases"] = db_state["leases"]
        p_snap["file_locks"] = db_state["file_locks"]
        p_snap["events"] = p_events
        p_snap["live_board"] = build_live_board(
            p_state_dir, pcfg, db_state, [s for s in sessions if s["project_id"] == pid],
        )

        if "quality" in p_snap:
            p_snap["live_board"]["operations"]["quality"] = p_snap.pop("quality")
        db_leases_by_project[pid] = db_state["leases"]
        for fl in db_state["file_locks"]:
            fl_copy = dict(fl)
            fl_copy.setdefault("project_id", pid)
            all_file_locks.append(fl_copy)
        for t in db_state["tasks"]:
            t_copy = dict(t)
            t_copy.setdefault("project_id", pid)
            all_db_tasks.append(t_copy)
        for r in db_state["runs"]:
            r_copy = dict(r)
            r_copy.setdefault("project_id", pid)
            all_runs.append(r_copy)
        all_events.extend(p_events)

        if p_snap.get("stale"):
            any_stale = True
        if p_snap.get("collect_error"):
            errors.append(f"{pid}: {p_snap['collect_error']}")

        p_snap["role_routing"] = config.role_matrix(pcfg)
        projects_data[pid] = p_snap

    all_events.sort(key=lambda e: float(e.get("ts") or 0.0), reverse=True)
    all_events = all_events[:30]
    all_runs.sort(key=lambda r: (r.get("finished_at") or r.get("heartbeat_at") or r.get("started_at") or 0,
                                 r.get("run_id") or ""), reverse=True)
    all_runs = ([r for r in all_runs if r.get("status") == "running"]
                + [r for r in all_runs if r.get("status") != "running"][:RUN_HISTORY_LIMIT])

    lease_lanes = _build_lease_lanes(project_cfgs, db_leases_by_project)
    observed_at = _now_iso()

    snapshot: Dict[str, Any] = {
        "schema_version": 1,
        "seq": int(time.time() * 1000),
        "observed_at": observed_at,
        "stale": any_stale,
        "collect_error": "; ".join(errors) if errors else None,
        "active_project": project_filter or "all",
        "telemetry": {
            "sessions": sessions,
            "active_count": sum(1 for s in sessions if not s.get("stale")),
            "total_count": len(sessions),
            "max_ctx_pct": max((float(s.get("ctx_pct") or 0.0) for s in sessions), default=0.0),
            "latest_tok_per_sec": float(sessions[0].get("tok_per_sec") or 0.0) if sessions else 0.0,
        },
        "sessions": sessions,
        "model_pools": model_pools,
        "role_routing": projects_data.get(project_filter,{}).get("role_routing", config.ROLE_MODEL_ROUTING),
        "leases": lease_lanes,
        "file_locks": all_file_locks,
        "db_tasks": all_db_tasks,
        "runs": all_runs,
        "events": all_events,
        "projects": projects_data,
    }

    if persist:
        try:
            atomic_write_json(sroot / "board-snapshot.json", snapshot)
        except Exception as exc:
            snapshot["stale"] = True
            prev_err = snapshot.get("collect_error")
            snapshot["collect_error"] = (
                f"{prev_err}; write failed: {exc}" if prev_err else f"write failed: {exc}"
            )

    # Collection is read-only with respect to seats, including legacy patrol=True calls.
    return snapshot


def main(argv: Optional[List[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Collect agent-ops live board snapshot.")
    parser.add_argument("--project", default="all", help="Project filter (all|<project-id>)")
    parser.add_argument("--pretty", action="store_true", help="Print formatted JSON to stdout")
    args = parser.parse_args(argv)

    snap = collect_snapshot(project_filter=args.project)
    if args.pretty:
        print(json.dumps(snap, ensure_ascii=False, indent=2))
    else:
        print(
            json.dumps(
                {
                    "observed_at": snap["observed_at"],
                    "stale": snap["stale"],
                    "projects": list(snap["projects"].keys()),
                    "sessions": len(snap["sessions"]),
                },
                ensure_ascii=False,
            )
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
