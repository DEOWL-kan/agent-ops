"""Project adapters for agent-ops live board collector."""
from __future__ import annotations

import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

ADAPTER_MAP: Dict[str, Callable[..., Dict[str, Any]]] = {}


def register_adapter(name: str, fn: Callable[..., Dict[str, Any]]) -> None:
    """Register a custom project snapshot adapter at runtime."""
    ADAPTER_MAP[name] = fn


def now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _generic_snapshot(project_cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Read-only generic snapshot scanning configured `sot_dir` tasks and linked git worktrees."""
    sot_raw = project_cfg.get("sot_dir") or ""
    tasks: List[Dict[str, Any]] = []
    worktrees: List[Dict[str, Any]] = []
    artifacts: List[Dict[str, Any]] = []
    if sot_raw and Path(sot_raw).is_dir():
        sot_dir = Path(sot_raw)
        for entry in sorted(sot_dir.iterdir()):
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            has_task = (entry / "task.md").is_file() or (entry / "progress.md").is_file()
            if has_task:
                tasks.append({
                    "id": entry.name,
                    "path": str(entry),
                    "has_task_md": (entry / "task.md").is_file(),
                    "has_progress_md": (entry / "progress.md").is_file(),
                    "has_review_ledger": (entry / "review-ledger.md").is_file(),
                })
            for child in sorted(entry.iterdir()):
                if child.is_dir() and (child / ".git").exists():
                    worktrees.append({"task_id": entry.name, "path": str(child), "name": child.name})
    return {
        "id": project_cfg.get("id") or "default",
        "name": project_cfg.get("name") or project_cfg.get("id") or "Default Project",
        "observed_at": now_iso(),
        "stale": False,
        "collect_error": None,
        "worktrees": worktrees,
        "tasks": tasks,
        "artifacts": artifacts,
        "batches": [],
        "prs": [],
        "seats": [],
    }


def collect_for_project(
    project_cfg: Dict[str, Any],
    cmd_runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Dispatch collection to the configured project adapter with fault isolation."""
    adapter_name = str(project_cfg.get("adapter") or project_cfg.get("id") or "")
    fn = ADAPTER_MAP.get(adapter_name)
    if fn is None:
        return _generic_snapshot(project_cfg)
    try:
        return fn(project_cfg=project_cfg, cmd_runner=cmd_runner)
    except Exception as exc:
        return {
            "id": project_cfg.get("id") or adapter_name,
            "name": project_cfg.get("name") or adapter_name,
            "observed_at": now_iso(),
            "stale": True,
            "collect_error": f"Adapter uncaught error: {exc}",
            "worktrees": [],
            "tasks": [],
            "artifacts": [],
            "batches": [],
            "prs": [],
            "seats": [],
        }
