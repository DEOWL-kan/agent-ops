#!/usr/bin/env python3
"""Supervisor health & disk/worktree hygiene engine (zero-token when healthy).

Checks (`ops.py health check`):
  1. Control-plane daemon (`serve.py`) liveness.
  2. Workspace disk usage against threshold (default 80%).
  3. Dead-PID, expired, or overly long-lived resource leases (`cpu_heavy`, etc.).
  4. Active runs whose heartbeat has gone stale (default > 45 min).
  5. Dual-card controller handoff integrity (`CONTROLLER_HANDOFF.md` / `BACKLOG_LEDGER.md` if present).
  6. Reclaimable worktrees belonging to `done` tasks (read-only discovery; NEVER deletes files on check).

Safe reclamation (`ops.py health clean`):
  - Defaults to `--dry-run` preview showing reclaimable disk size and safety status per worktree.
  - With `--apply`, ONLY removes linked git worktrees (`.git` file, never a primary repo) belonging to
    `done` tasks that have no active runs, clean `git status --porcelain`, and no unpushed upstream commits
    (always calls `git worktree remove` without `--force`).
  - With `--release-dead-leases --apply`, safely releases dead-PID or expired resource leases.
"""
from __future__ import annotations

import datetime
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

_SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(_SCRIPT_DIR))
import config as _config  # type: ignore
import events as _events  # type: ignore
import store as _store  # type: ignore


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def resolve_workspace_and_sot(project_id: str, workspace_root: str = "", sot_dir: str = "") -> Tuple[str, Path]:
    """Resolve workspace root and task/handoff SOT directory from arguments, project config, or cwd."""
    cfg: Dict[str, Any] = {}
    try:
        cfg = _config.load_project_config(project_id)
    except Exception:
        cfg = {}
    ws = workspace_root or str(cfg.get("root") or "") or os.environ.get("AGENT_OPS_WORKSPACE") or os.getcwd()
    ws = os.path.normpath(os.path.expanduser(ws))
    sot_raw = sot_dir or str(cfg.get("sot_dir") or "") or os.environ.get("AGENT_OPS_SOT_DIR") or ""
    if sot_raw:
        sot_path = Path(os.path.expanduser(sot_raw))
    else:
        sot_path = Path(ws) / "tasks"
    return ws, sot_path


def supervisor_paths(project_id: str, state_dir: Optional[Path] = None) -> Dict[str, Path]:
    base = Path(state_dir) if state_dir is not None else (_config.STATE_ROOT / project_id)
    return {
        "state": base / "supervisor-state.json",
        "delta": base / "supervisor-delta.json",
    }


def _default_serve_alive() -> bool:
    try:
        r = subprocess.run(["pgrep", "-f", "serve.py"], capture_output=True, text=True, timeout=5)
        return r.returncode == 0 and bool(r.stdout.strip())
    except Exception:
        return False


def _default_disk_usage(path: str) -> Tuple[int, int, int]:
    du = shutil.disk_usage(path)
    return du.total, du.used, du.free


def _is_git_worktree_clean(wt_path: str) -> Optional[bool]:
    try:
        r = subprocess.run(
            ["git", "-C", wt_path, "status", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if r.returncode != 0:
            return None
        return r.stdout.strip() == ""
    except Exception:
        return None


def _is_linked_git_worktree(wt_path: str) -> bool:
    """True ONLY for a linked worktree (`.git` is a regular file containing `gitdir:`), never a main clone."""
    dot_git = Path(wt_path) / ".git"
    if not dot_git.is_file() or dot_git.is_symlink():
        return False
    try:
        first = dot_git.read_text(encoding="utf-8", errors="replace").strip()
        return first.startswith("gitdir:")
    except OSError:
        return False


def _git_common_repo_dir(wt_path: str) -> Optional[str]:
    """Return the main repository directory that owns this linked worktree."""
    try:
        r = subprocess.run(
            ["git", "-C", wt_path, "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if r.returncode != 0 or not r.stdout.strip():
            return None
        common = Path(r.stdout.strip())
        # Usually `<main-repo>/.git`; return parent if named `.git`, else common dir (bare repo).
        return str(common.parent if common.name == ".git" else common)
    except Exception:
        return None


def _has_unpushed_commits(wt_path: str) -> Optional[bool]:
    """Return True if an upstream branch is configured and HEAD has unpushed commits; False if clean/no upstream; None on error."""
    try:
        up = subprocess.run(
            ["git", "-C", wt_path, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if up.returncode != 0:
            return False
        cnt = subprocess.run(
            ["git", "-C", wt_path, "rev-list", "--count", "@{u}..HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if cnt.returncode != 0:
            return None
        return int(cnt.stdout.strip() or "0") > 0
    except Exception:
        return None


def _dir_size_bytes(path: str) -> int:
    """Estimate directory disk size in bytes without following symlinks."""
    total = 0
    for root, dirs, files in os.walk(path, followlinks=False):
        for fn in files:
            fp = os.path.join(root, fn)
            try:
                if not os.path.islink(fp):
                    total += os.path.getsize(fp)
            except OSError:
                continue
    return total


def find_reclaimable_worktrees(
    project_id: str,
    workspace_root: str = "",
    sot_dir: str = "",
    st: Optional[_store.Store] = None,
    include_size: bool = False,
) -> List[Dict[str, Any]]:
    """Read-only list of existing worktree directories whose task is already marked `done`."""
    store_obj = st or _store.Store(project_id)
    _, sot_path = resolve_workspace_and_sot(project_id, workspace_root=workspace_root, sot_dir=sot_dir)
    found: List[Dict[str, Any]] = []
    seen: set[str] = set()

    for task in store_obj.list_tasks(status="done"):
        tid = str(task.get("task_id") or "")
        candidates: List[str] = []
        wt = str(task.get("worktree") or "").strip()
        if wt:
            candidates.append(wt)
        task_dir = sot_path / tid
        if tid and task_dir.is_dir():
            for child in sorted(task_dir.iterdir()):
                if child.is_dir() and (child / ".git").exists():
                    candidates.append(str(child))
        for cand in candidates:
            norm = os.path.normpath(cand)
            if norm in seen or not os.path.isdir(norm):
                continue
            seen.add(norm)
            linked = _is_linked_git_worktree(norm)
            clean = _is_git_worktree_clean(norm)
            unpushed = _has_unpushed_commits(norm) if linked else None
            safe = bool(linked and clean is True and unpushed is False)
            item: Dict[str, Any] = {
                "task_id": tid,
                "title": str(task.get("title") or ""),
                "worktree": norm,
                "linked_worktree": linked,
                "clean": clean,
                "unpushed_commits": unpushed,
                "safe_to_remove": safe,
                "safe_remove_cmd": f"git worktree remove {norm}" if safe else "",
            }
            if include_size:
                sz = _dir_size_bytes(norm)
                item["size_bytes"] = sz
                item["size_mb"] = round(sz / (1024 * 1024), 1)
            found.append(item)
    return found


def clean_reclaimable_worktrees(
    project_id: str,
    *,
    workspace_root: str = "",
    sot_dir: str = "",
    apply: bool = False,
    release_dead_leases: bool = False,
    st: Optional[_store.Store] = None,
    emit_events: bool = True,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """Preview (`apply=False`) or safely remove (`apply=True`) clean linked git worktrees of `done` tasks.

    Hard safety invariants:
      1. NEVER deletes unless `apply=True`.
      2. NEVER removes a main repository (requires `.git` file = linked worktree).
      3. NEVER removes a worktree with uncommitted/untracked files or unpushed upstream commits.
      4. NEVER removes a worktree whose task still has an active run in the ledger.
      5. Calls `git worktree remove` WITHOUT `--force`.
    """
    store_obj = st or _store.Store(project_id)
    now = time.time() if now_ts is None else float(now_ts)
    active_task_ids = {str(r.get("task_id") or "") for r in store_obj.list_runs(active_only=True)}
    candidates = find_reclaimable_worktrees(
        project_id, workspace_root=workspace_root, sot_dir=sot_dir, st=store_obj, include_size=True
    )

    eligible: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    removed: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    pruned_repos: set[str] = set()

    for item in candidates:
        wt = item["worktree"]
        tid = item["task_id"]
        if tid in active_task_ids:
            skipped.append({**item, "skip_reason": "active_run_exists"})
            continue
        if not item["linked_worktree"]:
            skipped.append({**item, "skip_reason": "not_linked_worktree"})
            continue
        if item["clean"] is not True:
            skipped.append({**item, "skip_reason": "dirty_or_unreadable"})
            continue
        if item["unpushed_commits"] is not False:
            skipped.append({**item, "skip_reason": "unpushed_commits"})
            continue
        main_repo = _git_common_repo_dir(wt)
        if not main_repo:
            skipped.append({**item, "skip_reason": "main_repo_unknown"})
            continue

        entry = {**item, "main_repo": main_repo}
        eligible.append(entry)
        if not apply:
            continue

        try:
            r = subprocess.run(
                ["git", "-C", main_repo, "worktree", "remove", wt],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if r.returncode == 0:
                removed.append(entry)
                pruned_repos.add(main_repo)
            else:
                errors.append({
                    "task_id": tid,
                    "worktree": wt,
                    "error": (r.stderr or r.stdout or f"rc={r.returncode}").strip()[:300],
                })
        except Exception as exc:
            errors.append({"task_id": tid, "worktree": wt, "error": str(exc)})

    for repo_dir in sorted(pruned_repos):
        try:
            subprocess.run(["git", "-C", repo_dir, "worktree", "prune"], capture_output=True, text=True, timeout=15)
        except Exception:
            pass

    dead_leases_candidates: List[Dict[str, Any]] = []
    dead_leases_released: List[Dict[str, Any]] = []
    if release_dead_leases:
        for lz in store_obj.list_leases():
            pid = lz.get("holder_pid")
            exp = float(lz.get("expires_at") or 0.0)
            dead_pid = pid is not None and _store.pid_is_dead(pid)
            expired = exp > 0 and now >= exp
            if not (dead_pid or expired):
                continue
            rec = {
                "resource_id": str(lz.get("resource_id") or ""),
                "slot": lz.get("slot"),
                "holder_run_id": str(lz.get("holder_run_id") or ""),
                "holder_pid": pid,
                "reason": "dead_pid" if dead_pid else "expired",
            }
            dead_leases_candidates.append(rec)
            if apply:
                try:
                    store_obj.release_lease(rec["resource_id"], rec["holder_run_id"])
                    dead_leases_released.append(rec)
                except Exception as exc:
                    errors.append({"lease": rec, "error": str(exc)})

    reclaimable_bytes = sum(int(x.get("size_bytes") or 0) for x in eligible)
    freed_bytes = sum(int(x.get("size_bytes") or 0) for x in removed)

    if apply and emit_events and (removed or dead_leases_released):
        try:
            _events.emit_event(
                project_id,
                "supervisor.worktree_cleaned",
                {
                    "removed_count": len(removed),
                    "freed_mb": round(freed_bytes / (1024 * 1024), 1),
                    "removed": [x["worktree"] for x in removed],
                    "released_leases": len(dead_leases_released),
                },
                seat_id="bot-supervisor",
                dedupe_id="",
            )
        except Exception:
            pass

    return {
        "ok": len(errors) == 0,
        "project_id": project_id,
        "dry_run": not apply,
        "eligible_count": len(eligible),
        "removed_count": len(removed),
        "skipped_count": len(skipped),
        "reclaimable_bytes": reclaimable_bytes,
        "reclaimable_mb": round(reclaimable_bytes / (1024 * 1024), 1),
        "freed_bytes": freed_bytes,
        "freed_mb": round(freed_bytes / (1024 * 1024), 1),
        "eligible": eligible,
        "removed": removed,
        "skipped": skipped,
        "dead_leases_candidates": dead_leases_candidates,
        "dead_leases_released": dead_leases_released,
        "errors": errors,
    }


def inspect_health(
    project_id: str,
    workspace_root: str = "",
    sot_dir: str = "",
    disk_threshold_pct: float = 80.0,
    stale_lease_sec: float = 1800.0,
    stale_run_sec: float = 2700.0,
    check_serve: bool = True,
    serve_alive_fn: Callable[[], bool] = _default_serve_alive,
    disk_usage_fn: Callable[[str], Tuple[int, int, int]] = _default_disk_usage,
    now_ts: Optional[float] = None,
    st: Optional[_store.Store] = None,
    state_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Run read-only operational health checks and return structured alert list."""
    now = time.time() if now_ts is None else float(now_ts)
    store_obj = st or _store.Store(project_id)
    ws_root, sot_path = resolve_workspace_and_sot(project_id, workspace_root=workspace_root, sot_dir=sot_dir)
    ops_py = _SCRIPT_DIR / "ops.py"
    serve_py = _SCRIPT_DIR / "serve.py"
    alerts: List[Dict[str, Any]] = []

    # 1. serve.py liveness
    serve_alive = True
    if check_serve:
        serve_alive = bool(serve_alive_fn())
        if not serve_alive:
            alerts.append({
                "key": "serve_down",
                "kind": "service",
                "severity": "high",
                "summary": "agent-ops serve.py 控制面守护进程未运行",
                "hint": f"nohup python3 {serve_py} >/tmp/agent-ops-serve.log 2>&1 &",
            })

    # 2. Disk usage
    disk_info: Dict[str, Any] = {}
    try:
        total, used, free = disk_usage_fn(ws_root)
        used_pct = round((used / total) * 100.0, 1) if total > 0 else 0.0
        free_gb = round(free / (1024 ** 3), 1)
        disk_info = {"used_pct": used_pct, "free_gb": free_gb, "threshold_pct": disk_threshold_pct}
        if used_pct >= disk_threshold_pct:
            band = int(used_pct // 5) * 5
            alerts.append({
                "key": f"disk_high:{band}",
                "kind": "disk",
                "severity": "high" if used_pct >= 90.0 else "medium",
                "summary": f"磁盘已用 {used_pct}%（剩余 {free_gb} GB，超过 {disk_threshold_pct}% 阈值）",
                "hint": f"运行 `python3 {ops_py} health clean --project {project_id}` 预览可安全回收的已完成 worktree",
            })
    except Exception as exc:
        disk_info = {"error": str(exc)}

    # 3. Stale or dead-PID leases
    leases = store_obj.list_leases()
    stale_leases: List[Dict[str, Any]] = []
    for lz in leases:
        res_id = str(lz.get("resource_id") or "")
        slot = lz.get("slot")
        run_id = str(lz.get("holder_run_id") or "")
        pid = lz.get("holder_pid")
        acquired = float(lz.get("acquired_at") or 0.0)
        expires = float(lz.get("expires_at") or 0.0)
        age = max(0.0, now - acquired) if acquired > 0 else 0.0
        dead_pid = pid is not None and _store.pid_is_dead(pid)
        expired = expires > 0 and now >= expires
        too_old = age >= stale_lease_sec
        if dead_pid or expired or too_old:
            reason = "dead_pid" if dead_pid else ("expired" if expired else f"age_{int(age)}s")
            stale_leases.append({
                "resource_id": res_id,
                "slot": slot,
                "holder_run_id": run_id,
                "holder_seat": lz.get("holder_seat") or "",
                "holder_pid": pid,
                "age_sec": int(age),
                "reason": reason,
            })
            alerts.append({
                "key": f"stale_lease:{res_id}:{slot}:{run_id}",
                "kind": "lease",
                "severity": "high",
                "summary": f"疑似卡死租约 {res_id}#{slot}（run={run_id}, seat={lz.get('holder_seat') or '?'}, reason={reason}）",
                "hint": f"核实后可释放: python3 {ops_py} lease release --project {project_id} --resource {res_id} --run-id {run_id}",
            })

    # 4. Stuck active runs (heartbeat stale)
    active_runs = store_obj.list_runs(active_only=True)
    stuck_runs: List[Dict[str, Any]] = []
    tasks = {t["task_id"]: t for t in store_obj.list_tasks()}
    orphaned = []
    for run in active_runs:
        task = tasks.get(run.get("task_id"), {})
        if task.get("status") in _store.TERMINAL_RUN_STATUSES or task.get("epoch") != run.get("epoch"):
            orphaned.append(run.get("run_id"))
            continue
        hb = float(run.get("heartbeat_at") or run.get("started_at") or 0.0)
        if hb <= 0:
            continue
        silence = now - hb
        if silence >= stale_run_sec:
            rid = str(run.get("run_id") or "")
            tid = str(run.get("task_id") or "")
            seat = str(run.get("seat_id") or "")
            stuck_runs.append({
                "run_id": rid,
                "task_id": tid,
                "seat_id": seat,
                "silence_sec": int(silence),
            })
            alerts.append({
                "key": f"stuck_run:{rid}",
                "kind": "run",
                "severity": "medium",
                "summary": f"运行中任务 {tid}（{rid} / 席位 {seat}）已 {int(silence // 60)} 分钟无心跳",
                "hint": f"检查席位状态: python3 {ops_py} seat probe --project {project_id} --seat {seat}",
            })

    if orphaned:
        alerts.append({
            "key": "run_reconcile",
            "kind": "accounting",
            "severity": "low",
            "summary": f"{len(orphaned)} 条历史运行待对账",
            "hint": "仅核对任务终态与代次，不能据此清理进程、租约或工作树",
        })

    # 4b. Pending seat handoff timeout & dual-card controller ledger checks (generic for any project)
    base = Path(state_dir) if state_dir is not None else (_config.STATE_ROOT / project_id)
    registry = _read_json(base / "seats.json", {})
    for sid, seat in (registry.items() if isinstance(registry, dict) else ()):
        pending = seat.get("pending_handoff") if isinstance(seat, dict) else None
        if not pending:
            continue
        new = pending.get("new") or {}
        if now - float(new.get("registered_at") or now) >= 1200:
            alerts.append({
                "key": f"handoff:{sid}:{new.get('handle')}",
                "kind": "handoff",
                "severity": "medium",
                "summary": f"{sid} 等待接手确认已超过 20 分钟",
                "hint": "总控先核对交接回复与代次，Bot 不得自动转移写权或关闭旧窗",
            })

    handoff_path = sot_path / "CONTROLLER_HANDOFF.md"
    ledger_path = sot_path / "BACKLOG_LEDGER.md"
    if ledger_path.is_file():
        try:
            ledger_text = ledger_path.read_text(encoding="utf-8")
        except OSError:
            ledger_text = ""
        if handoff_path.is_file():
            try:
                handoff_text = handoff_path.read_text(encoding="utf-8")
            except OSError:
                handoff_text = ""
            if handoff_text and "BACKLOG_LEDGER.md" not in handoff_text:
                alerts.append({
                    "key": "handoff_missing_ledger_ref",
                    "kind": "ledger",
                    "severity": "medium",
                    "summary": "CONTROLLER_HANDOFF.md 缺少 BACKLOG_LEDGER.md 全局总账指向",
                    "hint": "在 CONTROLLER_HANDOFF.md 顶部补回 BACKLOG_LEDGER.md 引用以防换窗丢失挂起任务",
                })
        scout_state = _read_json(base / "scout-state.json", {})
        if isinstance(scout_state, dict):
            for pr_key, item in sorted(scout_state.items()):
                if not isinstance(item, dict):
                    continue
                if item.get("state") != "OPEN" or item.get("mergeable") != "CONFLICTING":
                    continue
                m = re.search(r"#(\d+)$", str(pr_key))
                if not m:
                    continue
                pr_num = m.group(1)
                if not re.search(rf"#{pr_num}(?!\d)", ledger_text):
                    alerts.append({
                        "key": f"untracked_dirty_pr:{pr_key}",
                        "kind": "ledger",
                        "severity": "low",
                        "summary": f"OPEN DIRTY PR {pr_key} 未登记在 BACKLOG_LEDGER.md 总账中",
                        "hint": "只读提醒：请总控核实该 PR 是否仍需保留，并补登或核销 BACKLOG_LEDGER.md",
                    })

    # 5. Reclaimable worktrees for `done` tasks
    reclaimable = find_reclaimable_worktrees(project_id, workspace_root=ws_root, sot_dir=str(sot_path), st=store_obj)
    for item in reclaimable:
        alerts.append({
            "key": f"done_worktree:{item['task_id']}:{item['worktree']}",
            "kind": "worktree",
            "severity": "low",
            "summary": f"已完结任务 {item['task_id']} 仍残留 worktree: {item['worktree']} (clean={item['clean']})",
            "hint": item["safe_remove_cmd"] or "存在未提交改动或非 linked worktree，请人工核对后再决定是否清理",
        })

    return {
        "observed_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "project_id": project_id,
        "serve_alive": serve_alive,
        "disk": disk_info,
        "active_leases_count": len(leases),
        "stale_leases": stale_leases,
        "active_runs_count": len(active_runs) - len(orphaned),
        "reconciliation_run_ids": orphaned,
        "stuck_runs": stuck_runs,
        "reclaimable_worktrees": reclaimable,
        "alerts": alerts,
    }


def health_check_precheck(
    project_id: str,
    seed: bool = False,
    force: bool = False,
    state_dir: Optional[Path] = None,
    emit_events: bool = True,
    **inspect_kwargs: Any,
) -> Dict[str, Any]:
    """Zero-token delta precheck for Orca `bot:监督`.

    Returns `changed=True` (CLI rc=0) ONLY when new alerts appear (or `force=True` with alerts).
    """
    paths = supervisor_paths(project_id, state_dir=state_dir)
    snap = inspect_health(project_id, state_dir=paths["state"].parent, **inspect_kwargs)
    prev = _read_json(paths["state"], {})
    prev_keys = set(prev.get("alert_keys") or []) if isinstance(prev, dict) else set()
    curr_alerts = snap["alerts"]
    curr_keys = sorted({a["key"] for a in curr_alerts})
    new_alerts = [a for a in curr_alerts if a["key"] not in prev_keys]

    _atomic_write_json(paths["state"], {
        "observed_at": snap["observed_at"],
        "alert_keys": curr_keys,
        "disk": snap["disk"],
        "serve_alive": snap["serve_alive"],
    })

    if seed:
        return {
            "changed": False,
            "seeded": True,
            "alert_count": len(curr_alerts),
            "new_alerts": [],
            "snapshot": snap,
            "state_path": str(paths["state"]),
        }

    triggered = new_alerts if not force else curr_alerts
    if triggered:
        delta_doc = {
            "observed_at": snap["observed_at"],
            "project_id": project_id,
            "new_alerts": triggered,
            "all_alerts_count": len(curr_alerts),
            "disk": snap["disk"],
            "serve_alive": snap["serve_alive"],
        }
        _atomic_write_json(paths["delta"], delta_doc)
        if emit_events:
            try:
                _events.emit_event(
                    project_id,
                    "supervisor.delta",
                    {
                        "observed_at": snap["observed_at"],
                        "count": len(triggered),
                        "keys": [a["key"] for a in triggered],
                        "delta_path": str(paths["delta"]),
                    },
                    seat_id="bot-supervisor",
                    dedupe_id="",
                )
            except Exception:
                pass
        return {
            "changed": True,
            "seeded": False,
            "alert_count": len(curr_alerts),
            "new_alerts": triggered,
            "delta_path": str(paths["delta"]),
            "snapshot": snap,
        }

    return {
        "changed": False,
        "seeded": False,
        "alert_count": len(curr_alerts),
        "new_alerts": [],
        "state_path": str(paths["state"]),
        "snapshot": snap,
    }
