#!/usr/bin/env python3
"""PR auto-watcher for agent-ops: monitors GitHub Checks, CodeRabbit review, human review & baseline drift.

Designed to be launched right after `git push` (background task or CLI) so the controller
is automatically woken when CI checks and/or CodeRabbit settle on the target head SHA —
replacing legacy `sleep 120` loops with structured `events.jsonl` emission and board sync.

Anti-false-positive rules:
  1. Transient `gh` network / API failure never wipes prior known state.
  2. Transient `mergeable == UNKNOWN` / `mergeStateStatus == UNKNOWN` is treated as pending, not dirty.
  3. Checks and CodeRabbit reviews are strictly matched to the target `head_sha` (or post-push timestamp).
  4. Emits deduplicated structured events into `agent-ops` (`pr.checks_settled`, `pr.coderabbit_reviewed`,
     `pr.review_changed`, `pr.baseline_behind`, `pr.watch_done`) and updates task meta.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import datetime
import hashlib
import fcntl
import re
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config as _config  # type: ignore
import events as _events  # type: ignore
import store as _store  # type: ignore

PENDING_CHECK_STATES = {"IN_PROGRESS", "QUEUED", "PENDING", "WAITING", "REQUESTED", "EXPECTED"}
SUCCESS_CHECK_STATES = {"SUCCESS", "SKIPPED", "NEUTRAL"}
FAILURE_CHECK_STATES = {"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE"}
CODERABBIT_LOGINS = {"coderabbitai[bot]", "coderabbitai"}
# Governance gate checks that naturally stay red while awaiting human approval or mid-CI.
GOVERNANCE_CHECK_NAMES = _config.GOVERNANCE_CHECK_NAMES


def _default_gh_runner(args: List[str], timeout: int = 30) -> Tuple[int, str, str]:
    try:
        r = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout, r.stderr
    except Exception as exc:
        return 127, "", str(exc)


def _gh_json(args: List[str], runner: Callable[..., Tuple[int, str, str]] = _default_gh_runner) -> Optional[Any]:
    rc, out, _ = runner(args)
    if rc != 0 or not out.strip():
        return None
    try:
        return json.loads(out)
    except Exception:
        return None


def _dedupe_rollup_latest(rollup: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Keep only the latest run per (typename, workflowName, name) when GitHub includes superseded check runs."""
    latest: Dict[Tuple[str, str, str], Tuple[Tuple[str, str, int], Dict[str, Any]]] = {}
    order: List[Tuple[str, str, str]] = []
    for idx, item in enumerate(rollup or []):
        name = str(item.get("name") or item.get("context") or "unknown")
        typename = str(item.get("__typename") or "")
        workflow = str(item.get("workflowName") or "")
        key = (typename, workflow, name)
        rank = (
            str(item.get("startedAt") or ""),
            str(item.get("completedAt") or ""),
            idx,
        )
        if key not in latest:
            latest[key] = (rank, item)
            order.append(key)
        elif rank >= latest[key][0]:
            latest[key] = (rank, item)
    return [latest[k][1] for k in order]


def classify_checks(rollup: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Summarize GitHub statusCheckRollup into passed / failed / pending buckets (latest run per check)."""
    deduped = _dedupe_rollup_latest(rollup or [])
    passed: List[Dict[str, str]] = []
    failed: List[Dict[str, str]] = []
    pending: List[Dict[str, str]] = []
    tech_failed: List[Dict[str, str]] = []
    tech_pending: List[Dict[str, str]] = []
    tech_total = 0
    coderabbit_check: Optional[Dict[str, str]] = None

    for item in deduped:
        name = str(item.get("name") or item.get("context") or "unknown")
        raw_status = str(item.get("status") or "").upper()
        raw_concl = str(item.get("conclusion") or item.get("state") or "").upper()
        state = raw_concl if raw_concl else (raw_status or "PENDING")
        is_gov = name.strip().lower() in GOVERNANCE_CHECK_NAMES
        entry = {
            "name": name,
            "state": state,
            "url": str(item.get("detailsUrl") or item.get("targetUrl") or ""),
        }
        if name.lower() == "coderabbit":
            coderabbit_check = entry
        if not is_gov:
            tech_total += 1
        if raw_status in PENDING_CHECK_STATES or state in PENDING_CHECK_STATES:
            pending.append(entry)
            if not is_gov:
                tech_pending.append(entry)
        elif state in FAILURE_CHECK_STATES:
            failed.append(entry)
            if not is_gov:
                tech_failed.append(entry)
        elif state in SUCCESS_CHECK_STATES:
            passed.append(entry)
        else:
            pending.append(entry)
            if not is_gov:
                tech_pending.append(entry)

    all_settled = len(deduped) > 0 and len(pending) == 0
    tech_settled = tech_total > 0 and len(tech_pending) == 0
    return {
        "total": len(deduped),
        "passed": passed,
        "failed": failed,
        "pending": pending,
        "tech_failed": tech_failed,
        "tech_all_settled": tech_settled,
        "tech_all_green": tech_settled and len(tech_failed) == 0,
        "all_settled": all_settled,
        "all_green": all_settled and len(failed) == 0,
        "coderabbit_check": coderabbit_check,
    }


def extract_reviews_for_head(
    reviews: List[Dict[str, Any]],
    inline_comments: List[Dict[str, Any]],
    head_sha: str,
    pr_author: str = "",
) -> Dict[str, Any]:
    """Inspect PR reviews & inline comments bound to `head_sha` (prefix or full 40-hex)."""
    target = (head_sha or "").lower()
    author_l = (pr_author or "").strip().lower()
    cr_reviews = []
    human_reviews = []
    bot_reviews = []

    for rv in reviews or []:
        login = str((rv.get("user") or {}).get("login") or "")
        state = str(rv.get("state") or "").upper()
        if state == "PENDING":
            continue
        commit_id = str(rv.get("commit_id") or "").lower()
        matches_head = bool(target and commit_id and (commit_id.startswith(target) or target.startswith(commit_id)))
        rec = {
            "id": rv.get("id"),
            "user": login,
            "state": state,
            "commit_id": commit_id,
            "submitted_at": rv.get("submitted_at") or "",
            "matches_head": matches_head,
        }
        if login.lower() in CODERABBIT_LOGINS:
            cr_reviews.append(rec)
        elif login.lower().endswith("[bot]") or str((rv.get("user") or {}).get("type", "")).lower() == "bot":
            bot_reviews.append(rec)
        elif not login or (author_l and login.lower() == author_l):
            # Ignore PR author's own inline reply comments so they don't mask reviewer state or cause false alerts.
            continue
        else:
            human_reviews.append(rec)

    head_cr_reviews = [r for r in cr_reviews if r["matches_head"]]
    latest_cr = head_cr_reviews[-1] if head_cr_reviews else None

    head_cr_inlines = []
    for c in inline_comments or []:
        login = str((c.get("user") or {}).get("login") or "").lower()
        if login not in CODERABBIT_LOGINS:
            continue
        cid = str(c.get("commit_id") or "").lower()
        ocid = str(c.get("original_commit_id") or "").lower()
        if target and any(c and (c.startswith(target) or target.startswith(c)) for c in (cid,ocid)):
            body = str(c.get("body") or "")
            sev = "critical" if "Critical" in body else ("major" if "Major" in body else ("minor" if "Minor" in body else "other"))
            head_cr_inlines.append({
                "id": c.get("id"),
                "path": c.get("path") or "",
                "line": c.get("line") or c.get("original_line"),
                "severity": sev,
            })

    latest_human = human_reviews[-1] if human_reviews else None
    return {
        "coderabbit_review": latest_cr,
        "coderabbit_inline_count": len(head_cr_inlines),
        "coderabbit_inlines": head_cr_inlines,
        "latest_human_review": latest_human,
        "bot_review": next((r for r in reversed(bot_reviews) if r["matches_head"]), None),
    }


def probe_pr(
    repo: str,
    pr_number: int,
    expected_head: str = "",
    runner: Callable[..., Tuple[int, str, str]] = _default_gh_runner,
) -> Optional[Dict[str, Any]]:
    """Single read-only snapshot of a GitHub PR (returns None on transient gh failure)."""
    pr = _gh_json(
        [
            "pr", "view", str(pr_number), "-R", repo, "--json",
            "number,state,isDraft,author,headRefOid,baseRefName,mergeable,mergeStateStatus,reviewDecision,statusCheckRollup,updatedAt",
        ],
        runner=runner,
    )
    if not isinstance(pr, dict):
        return None

    head_sha = str(pr.get("headRefOid") or "")
    pr_author = str((pr.get("author") or {}).get("login") or "") if isinstance(pr.get("author"), dict) else ""
    target_head = expected_head or head_sha
    reviews = _gh_json(["api", f"repos/{repo}/pulls/{pr_number}/reviews"], runner=runner)
    inlines = _gh_json(["api", f"repos/{repo}/pulls/{pr_number}/comments"], runner=runner)
    if reviews is None or inlines is None:
        return None

    checks = classify_checks(pr.get("statusCheckRollup") or [])
    rev_info = extract_reviews_for_head(reviews, inlines, target_head, pr_author=pr_author)

    cr_check = checks.get("coderabbit_check")
    cr_check_done = bool(cr_check and cr_check["state"] not in PENDING_CHECK_STATES)
    cr_settled = bool(rev_info["coderabbit_review"] is not None or cr_check_done)

    merge_state = str(pr.get("mergeStateStatus") or "UNKNOWN").upper()
    mergeable = str(pr.get("mergeable") or "UNKNOWN").upper()
    pr_state = str(pr.get("state") or "OPEN").upper()

    head_changed = bool(
        expected_head
        and head_sha
        and not (head_sha.lower().startswith(expected_head.lower()) or expected_head.lower().startswith(head_sha.lower()))
    )

    return {
        "observed_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "repo": repo,
        "pr": pr_number,
        "state": pr_state,
        "is_draft": bool(pr.get("isDraft", False)),
        "head_sha": head_sha,
        "expected_head": target_head,
        "head_changed": head_changed,
        "base_branch": str(pr.get("baseRefName") or ""),
        "mergeable": mergeable,
        "merge_state": merge_state,
        "baseline_behind": merge_state == "BEHIND",
        "review_decision": str(pr.get("reviewDecision") or ""),
        "checks": checks,
        "coderabbit_settled": cr_settled,
        "coderabbit_review": rev_info["coderabbit_review"],
        "coderabbit_inline_count": rev_info["coderabbit_inline_count"],
        "coderabbit_inlines": rev_info["coderabbit_inlines"],
        "latest_human_review": rev_info["latest_human_review"],
        "bot_review": rev_info.get("bot_review"),
    }


def watch_pr(
    project_id: str,
    repo: str,
    pr_number: int,
    expected_head: str = "",
    task_id: Optional[str] = None,
    seat_id: str = "pr-watcher",
    wait_checks: bool = True,
    wait_coderabbit: bool = True,
    interval_sec: float = 30.0,
    timeout_sec: float = 1800.0,
    once: bool = False,
    runner: Callable[..., Tuple[int, str, str]] = _default_gh_runner,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    """Poll PR until requested signals settle (or timeout / PR closed / head changed), emitting agent-ops events."""
    deadline = time.monotonic() + max(1.0, timeout_sec)
    last_good: Optional[Dict[str, Any]] = None
    emitted_checks = False
    emitted_cr = False
    emitted_behind = False
    last_human_id: Any = None
    consecutive_errors = 0

    def _emit(ev_type: str, payload: Dict[str, Any], dedupe: str) -> None:
        try:
            _events.emit_event(
                project_id,
                ev_type,
                payload,
                task_id=task_id or "",
                seat_id=seat_id or "",
                dedupe_id=dedupe,
            )
        except Exception:
            pass

    def _sync_task(snap: Dict[str, Any], watch_state: str) -> None:
        if not task_id:
            return
        try:
            st = _store.Store(project_id)
            if st.get_task(task_id):
                st.upsert_task(
                    task_id,
                    meta={
                        "pr_watch": {
                            "state": watch_state,
                            "observed_at": snap["observed_at"],
                            "head_sha": snap["head_sha"],
                            "merge_state": snap["merge_state"],
                            "review_decision": snap["review_decision"],
                            "checks_passed": len(snap["checks"]["passed"]),
                            "checks_failed": [c["name"] for c in snap["checks"]["failed"]],
                            "checks_pending": [c["name"] for c in snap["checks"]["pending"]],
                            "coderabbit_settled": snap["coderabbit_settled"],
                            "coderabbit_state": (snap["coderabbit_review"] or {}).get("state"),
                            "coderabbit_inline_count": snap["coderabbit_inline_count"],
                        }
                    },
                )
        except Exception:
            pass

    while True:
        snap = probe_pr(repo, pr_number, expected_head=expected_head, runner=runner)
        if snap is None:
            consecutive_errors += 1
            if once or time.monotonic() >= deadline:
                result = {
                    "status": "ERROR",
                    "reason": f"gh query failed ({consecutive_errors} consecutive errors)",
                    "last_snapshot": last_good,
                }
                return result
            sleep_fn(min(interval_sec, max(1.0, deadline - time.monotonic())))
            continue

        consecutive_errors = 0
        last_good = snap
        short_head = (snap["head_sha"] or "unknown")[:9]

        if snap["state"] != "OPEN":
            _emit(
                "pr.state_changed",
                {"repo": repo, "pr": pr_number, "state": snap["state"], "head": snap["head_sha"]},
                f"pr-state-{repo}-{pr_number}-{snap['state']}-{short_head}",
            )
            _sync_task(snap, f"pr_{snap['state'].lower()}")
            return {"status": "CLOSED_OR_MERGED", "snapshot": snap}

        if snap["head_changed"]:
            _emit(
                "pr.head_changed",
                {"repo": repo, "pr": pr_number, "expected": expected_head, "actual": snap["head_sha"]},
                f"pr-head-{repo}-{pr_number}-{short_head}",
            )
            _sync_task(snap, "head_changed")
            return {"status": "HEAD_CHANGED", "snapshot": snap}

        if snap["baseline_behind"] and not emitted_behind:
            emitted_behind = True
            _emit(
                "pr.baseline_behind",
                {"repo": repo, "pr": pr_number, "head": snap["head_sha"], "base": snap["base_branch"]},
                f"pr-behind-{repo}-{pr_number}-{short_head}",
            )

        hr = snap["latest_human_review"]
        if hr and hr.get("id") and hr.get("id") != last_human_id:
            if last_human_id is not None:
                _emit(
                    "pr.review_changed",
                    {"repo": repo, "pr": pr_number, "review": hr, "review_decision": snap["review_decision"]},
                    f"pr-human-rev-{repo}-{pr_number}-{hr['id']}",
                )
            last_human_id = hr.get("id")

        if snap["coderabbit_settled"] and not emitted_cr:
            emitted_cr = True
            _emit(
                "pr.coderabbit_reviewed",
                {
                    "repo": repo,
                    "pr": pr_number,
                    "head": snap["head_sha"],
                    "review": snap["coderabbit_review"],
                    "inline_count": snap["coderabbit_inline_count"],
                    "inlines": snap["coderabbit_inlines"],
                },
                f"pr-cr-{repo}-{pr_number}-{short_head}",
            )

        if snap["checks"]["all_settled"] and not emitted_checks:
            emitted_checks = True
            _emit(
                "pr.checks_settled",
                {
                    "repo": repo,
                    "pr": pr_number,
                    "head": snap["head_sha"],
                    "all_green": snap["checks"]["all_green"],
                    "passed_count": len(snap["checks"]["passed"]),
                    "failed": [c["name"] for c in snap["checks"]["failed"]],
                },
                f"pr-checks-{repo}-{pr_number}-{short_head}",
            )

        checks_done = (not wait_checks) or snap["checks"]["all_settled"]
        cr_done = (not wait_coderabbit) or snap["coderabbit_settled"]
        if checks_done and cr_done:
            _sync_task(snap, "settled")
            _emit(
                "pr.watch_done",
                {
                    "repo": repo,
                    "pr": pr_number,
                    "head": snap["head_sha"],
                    "all_green": snap["checks"]["all_green"],
                    "failed_checks": [c["name"] for c in snap["checks"]["failed"]],
                    "coderabbit_state": (snap["coderabbit_review"] or {}).get("state"),
                    "coderabbit_inline_count": snap["coderabbit_inline_count"],
                    "merge_state": snap["merge_state"],
                },
                f"pr-watch-done-{repo}-{pr_number}-{short_head}",
            )
            return {"status": "SETTLED", "snapshot": snap}

        _sync_task(snap, "watching")
        if once or time.monotonic() >= deadline:
            return {
                "status": "ONCE_PENDING" if once else "TIMEOUT",
                "snapshot": snap,
            }
        sleep_fn(min(interval_sec, max(1.0, deadline - time.monotonic())))


def watch_pr_orca(
    repo: str,
    pr_number: int,
    bot: str,
    duration: str = "2h",
    agent: str = "codex",
    model: str = "gpt-6-luna",
    effort: str = "low",
    runs_in: str = "new",
    results_to: str = "chat",
    prompt: str = "",
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Attach an event-driven Orca Bot `watch-pr` monitor (replaces manual CI polling timers).

    Strictly enforces read-only Gate1/Gate2 boundaries in the default prompt and defaults
    `--results-to chat` so bot replies stay in Orca Chat and never auto-comment on public GitHub PRs.
    """
    pr_ref = f"{repo}#{pr_number}"
    final_prompt = (prompt or "").strip() or (
        f"只读事件响应（严禁改代码、严禁 commit/push/merge）："
        f"核查 {pr_ref} 最新 CI 状态、新 Review 与合并冲突。"
        "若技术 CI 全绿且无阻断意见，简明汇报可进入人工复审；"
        "若存在 CI 失败或新审查意见，列出精确失败 job/评论锚点与建议下一步。"
    )
    argv = [
        "orca", "automations", "watch-pr", pr_ref,
        "--bot", bot,
        "--for", duration,
        "--runs-in", runs_in,
        "--results-to", results_to or "chat",
    ]
    if runs_in == "new":
        argv += ["--agent", agent, "--model", model, "--effort", effort]
    argv += [
        "--prompt", final_prompt,
        "--json",
    ]
    if dry_run:
        return {"ok": True, "dry_run": True, "pr_ref": pr_ref, "bot": bot, "argv": argv}
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=30)
    except Exception as exc:
        return {"ok": False, "pr_ref": pr_ref, "bot": bot, "argv": argv, "error": str(exc)}
    parsed: Dict[str, Any] = {}
    try:
        parsed = json.loads(r.stdout) if r.stdout.strip() else {}
    except Exception:
        parsed = {}
    ok = (r.returncode == 0) and bool(parsed.get("ok", True))
    return {
        "ok": ok,
        "pr_ref": pr_ref,
        "bot": bot,
        "argv": argv,
        "result": parsed.get("result"),
        "error": (parsed.get("error") or (r.stderr or r.stdout).strip()) if not ok else "",
    }


# ------------------------------------------------------------------ local scout (zero-org-admin precheck for Orca Bot)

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


def scout_paths(project_id: str, state_dir: Optional[Path] = None) -> Dict[str, Path]:
    base = Path(state_dir) if state_dir is not None else (_config.STATE_ROOT / project_id)
    return {
        "watchlist": base / "scout-watchlist.json",
        "state": base / "scout-state.json",
        "delta": base / "scout-delta.json",
    }


DEFAULT_SCOUT_REPOS: Tuple[str, ...] = ()


def _project_repos(project_id: str) -> List[str]:
    try:
        cfg = _config.load_project_config(project_id)
        return [
            str(r.get("github") or "").strip()
            for r in (cfg.get("repos") or [])
            if isinstance(r, dict) and str(r.get("github") or "").strip()
        ]
    except Exception:
        return list(DEFAULT_SCOUT_REPOS)


def scout_watchlist_doc(project_id: str, state_dir: Optional[Path] = None) -> Dict[str, Any]:
    raw = _read_json(scout_paths(project_id, state_dir)["watchlist"], {})
    if not isinstance(raw, dict):
        raw = {}
    prs = [p for p in (raw.get("prs") or []) if isinstance(p, dict) and p.get("repo") and p.get("pr") is not None]
    repos = raw.get("auto_discover_repos")
    if not isinstance(repos, list):
        repos = _project_repos(project_id)
    author = str(raw.get("auto_discover_author") or "@me")
    return {"prs": prs, "auto_discover_repos": repos, "auto_discover_author": author}


def scout_watchlist_get(project_id: str, state_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    return scout_watchlist_doc(project_id, state_dir)["prs"]


def _discover_open_prs(
    repos: List[str],
    author: str = "@me",
    runner: Callable[..., Tuple[int, str, str]] = _default_gh_runner,
) -> List[Dict[str, Any]]:
    if not repos:
        return []

    def _list_repo(repo: str) -> List[Dict[str, Any]]:
        args = ["pr", "list", "-R", repo, "--state", "open", "--json", "number,title"]
        if author:
            args += ["--author", author]
        rows = _gh_json(args, runner=runner)
        if not isinstance(rows, list):
            return []
        out = []
        for r in rows:
            if isinstance(r, dict) and r.get("number") is not None:
                out.append({"repo": repo, "pr": int(r["number"]), "title": str(r.get("title") or "")})
        return out

    found: List[Dict[str, Any]] = []
    if len(repos) > 1:
        with ThreadPoolExecutor(max_workers=min(4, len(repos))) as ex:
            for batch in ex.map(_list_repo, repos):
                found.extend(batch)
    else:
        found.extend(_list_repo(repos[0]))
    return found


def scout_watchlist_add(
    project_id: str,
    repo: str,
    pr_number: int,
    label: str = "",
    task_id: str = "",
    state_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    paths = scout_paths(project_id, state_dir)
    doc = scout_watchlist_doc(project_id, state_dir)
    items = doc["prs"]
    key = f"{repo}#{pr_number}"
    updated = False
    for it in items:
        if f"{it['repo']}#{it['pr']}" == key:
            if label:
                it["label"] = label
            if task_id:
                it["task_id"] = task_id
            updated = True
            break
    if not updated:
        items.append({
            "repo": repo,
            "pr": int(pr_number),
            "label": label or "",
            "task_id": task_id or "",
            "added_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        })
    items.sort(key=lambda x: (str(x["repo"]), int(x["pr"])))
    doc["prs"] = items
    _atomic_write_json(paths["watchlist"], doc)
    return {"ok": True, "action": "updated" if updated else "added", "pr_ref": key, "count": len(items), "prs": items}


def scout_watchlist_remove(
    project_id: str,
    repo: str,
    pr_number: int,
    state_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    paths = scout_paths(project_id, state_dir)
    doc = scout_watchlist_doc(project_id, state_dir)
    items = doc["prs"]
    key = f"{repo}#{pr_number}"
    kept = [it for it in items if f"{it['repo']}#{it['pr']}" != key]
    removed = len(kept) != len(items)
    doc["prs"] = kept
    _atomic_write_json(paths["watchlist"], doc)
    state = _read_json(paths["state"], {})
    if isinstance(state, dict) and key in state:
        state.pop(key, None)
        _atomic_write_json(paths["state"], state)
    return {"ok": True, "removed": removed, "pr_ref": key, "count": len(kept), "prs": kept}


def scout_fingerprint(snap: Dict[str, Any], prev_fp: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Canonical anti-false-positive PR state fingerprint for zero-token delta prechecks."""
    prev = prev_fp or {}
    raw_mergeable = str(snap.get("mergeable") or "UNKNOWN").upper()
    mergeable = prev.get("mergeable", "UNKNOWN") if (raw_mergeable == "UNKNOWN" and prev) else raw_mergeable
    raw_merge_state = str(snap.get("merge_state") or "UNKNOWN").upper()
    baseline_behind = (
        bool(prev.get("baseline_behind", False))
        if (raw_merge_state == "UNKNOWN" and prev)
        else bool(snap.get("baseline_behind", False))
    )
    checks = snap.get("checks") or {}
    failed_checks = sorted({str(c.get("name") or "") for c in (checks.get("failed") or []) if c.get("name")})
    if "tech_failed" in checks:
        tech_failed_checks = sorted({str(c.get("name") or "") for c in (checks.get("tech_failed") or []) if c.get("name")})
    else:
        tech_failed_checks = [n for n in failed_checks if n.strip().lower() not in GOVERNANCE_CHECK_NAMES]
    governance_flow_failed = any(n.strip().lower() in GOVERNANCE_CHECK_NAMES for n in failed_checks)
    tech_all_green = (
        bool(checks.get("tech_all_green"))
        if "tech_all_green" in checks
        else bool(checks.get("all_settled", False) and len(tech_failed_checks) == 0)
    )
    cr_rev = snap.get("coderabbit_review") or {}
    human_rev = snap.get("latest_human_review") or {}
    bot_rev = snap.get("bot_review") or {}
    return {
        "state": str(snap.get("state") or "OPEN").upper(),
        "is_draft": bool(snap.get("is_draft", False)),
        "head_sha": str(snap.get("head_sha") or ""),
        "mergeable": mergeable,
        "baseline_behind": baseline_behind,
        "review_decision": str(snap.get("review_decision") or ""),
        "checks_all_settled": bool(checks.get("all_settled", False)),
        "checks_all_green": bool(checks.get("all_green", False)),
        "tech_checks_all_green": tech_all_green,
        "failed_checks": failed_checks,
        "tech_failed_checks": tech_failed_checks,
        "governance_flow_failed": governance_flow_failed,
        "coderabbit_state": str(cr_rev.get("state") or ""),
        "bot_state": bot_rev.get("state", ""),
        "bot_review_id": bot_rev.get("id"),
        "latest_human_review_id": human_rev.get("id"),
        "latest_human_review_user": str(human_rev.get("user") or ""),
        "latest_human_review_state": str(human_rev.get("state") or ""),
        "latest_human_review_matches_head": bool(human_rev.get("matches_head", False)),
    }


def scout_actionable_changes(prev_fp: Dict[str, Any], curr_fp: Dict[str, Any]) -> List[str]:
    """Filter raw fingerprint diff down to high-signal actionable events that merit waking an LLM bot.

    Silences pure process noise: self-push `head_sha`, pure `baseline_behind`, pre-approval/mid-CI
    governance flow red status, `checks_all_settled` dropping to False after push, and `coderabbit_state`
    resetting to empty right after push.
    """
    actionable: List[str] = []

    # 1. Terminal / PR lifecycle change (e.g. OPEN -> MERGED / CLOSED)
    if prev_fp.get("state") != curr_fp.get("state"):
        actionable.append("state")

    # 2. Newly entered merge conflict
    if prev_fp.get("mergeable") != "CONFLICTING" and curr_fp.get("mergeable") == "CONFLICTING":
        actionable.append("mergeable")

    # 3. Formal review decision moved to/from APPROVED or CHANGES_REQUESTED
    prev_dec = str(prev_fp.get("review_decision") or "")
    curr_dec = str(curr_fp.get("review_decision") or "")
    if prev_dec != curr_dec and (prev_dec in ("APPROVED", "CHANGES_REQUESTED") or curr_dec in ("APPROVED", "CHANGES_REQUESTED")):
        actionable.append("review_decision")

    # 4. New external human review submitted (author self-comments are already excluded in extract_reviews_for_head)
    if curr_fp.get("latest_human_review_id") is not None:
        if prev_fp.get("latest_human_review_id") != curr_fp.get("latest_human_review_id"):
            actionable.append("latest_human_review_id")
            if prev_fp.get("latest_human_review_state") != curr_fp.get("latest_human_review_state"):
                actionable.append("latest_human_review_state")
        elif prev_fp.get("latest_human_review_state") != curr_fp.get("latest_human_review_state"):
            actionable.append("latest_human_review_state")

    if curr_fp.get("bot_review_id") is not None and curr_fp["bot_review_id"] != prev_fp.get("bot_review_id"):
        actionable.append("bot_review_id")

    # 5. Full CI or Technical CI just flipped False -> True
    if not prev_fp.get("checks_all_green") and curr_fp.get("checks_all_green"):
        actionable.append("checks_all_green")
    elif not prev_fp.get("tech_checks_all_green") and curr_fp.get("tech_checks_all_green"):
        actionable.append("tech_checks_all_green")

    # 6. Any NEW technical check failure (shards, Lint, Security, Preflight; excludes pre-approval governance flow)
    prev_tech_fail = set(prev_fp.get("tech_failed_checks") or [])
    curr_tech_fail = set(curr_fp.get("tech_failed_checks") or [])
    if curr_tech_fail - prev_tech_fail:
        actionable.append("tech_failed_checks")

    # 7. Governance flow failed when PR is already human-APPROVED and checks have settled
    if (
        curr_dec == "APPROVED"
        and curr_fp.get("checks_all_settled")
        and curr_fp.get("governance_flow_failed")
        and not (prev_fp.get("governance_flow_failed") and prev_dec == "APPROVED")
    ):
        actionable.append("governance_flow_failed")

    # 8. CodeRabbit settled with a concrete verdict change (ignore reset to "" on fresh push)
    prev_cr = str(prev_fp.get("coderabbit_state") or "")
    curr_cr = str(curr_fp.get("coderabbit_state") or "")
    if curr_cr and curr_cr != prev_cr:
        actionable.append("coderabbit_state")
    return actionable


def _format_scout_precheck_alert(changes: List[Dict[str, Any]], observed_at: str, delta_path: Optional[Path] = None) -> str:
    parts: List[str] = []
    for c in changes:
        pr_ref = str(c.get("pr_ref") or f"#{c.get('pr')}")
        short_pr = f"#{c.get('pr')}" if c.get("pr") is not None else pr_ref
        fields = c.get("changed_fields") or []
        snap = c.get("snapshot") or {}
        detail_bits: List[str] = []
        if "state" in fields:
            detail_bits.append(f"state={snap.get('state')}")
        if "bot_review_id" in fields:
            detail_bits.append(f"Bot={snap.get('bot_state')}")
        if "latest_human_review_id" in fields or "latest_human_review_state" in fields:
            detail_bits.append(
                f"review={snap.get('latest_human_review_user')}:{snap.get('latest_human_review_state')}(id={snap.get('latest_human_review_id')})"
            )
        if "checks_all_green" in fields or "tech_checks_all_green" in fields:
            detail_bits.append("技术CI全绿" if snap.get("tech_checks_all_green") else "CI全绿")
        if "tech_failed_checks" in fields:
            detail_bits.append(f"技术CI红={snap.get('tech_failed_checks')}")
        if "governance_flow_failed" in fields:
            detail_bits.append("流程门禁检查阻塞，请核对 PR 声明与合入条件")
        if "mergeable" in fields:
            detail_bits.append(f"mergeable={snap.get('mergeable')}")
        if "coderabbit_state" in fields:
            detail_bits.append(f"CR={snap.get('coderabbit_state')}")
        if not detail_bits:
            detail_bits = [",".join(fields)]
        parts.append(f"{short_pr}({'; '.join(detail_bits)})")
    delta_hint = str(delta_path) if delta_path else "scout-delta.json"
    return (
        f"[pr-scout 预检速报 @ {observed_at}] 检测到 {len(changes)} 条 PR 真变动："
        + " | ".join(parts)
        + f"。详见 {delta_hint}，请按需用 `gh api .../reviews/<id>` 拉取精准详情并推进。"
    )


# High-priority PR change fields that actually merit waking the controller.
# Pure `coderabbit_state` changes stay logged in `scout-delta.json` / scout chat
# without burning controller tokens on minor bot comments.
CONTROLLER_NOTIFY_FIELDS = frozenset({
    "state",
    "latest_human_review_id",
    "latest_human_review_state",
    "bot_review_id",
    "review_decision",
    "checks_all_green",
    "tech_checks_all_green",
    "tech_failed_checks",
    "governance_flow_failed",
    "mergeable",
    "baseline_behind",
})


def _queue_controller_notice(
    state_dir: Path,
    observed_at: str,
    msg: str,
    supersede_keys: Optional[List[str]] = None,
) -> None:
    pending_path = state_dir / "scout-pending-controller.json"
    existing = _read_json(pending_path, {})
    entries: List[Dict[str, Any]] = []
    if isinstance(existing, dict):
        if isinstance(existing.get("entries"), list):
            for e in existing["entries"]:
                if isinstance(e, dict) and str(e.get("msg") or "").strip():
                    entries.append({
                        "msg": str(e["msg"]).strip(),
                        "keys": [str(k) for k in (e.get("keys") or []) if str(k).strip()],
                        "observed_at": str(e.get("observed_at") or ""),
                    })
        elif isinstance(existing.get("messages"), list):
            for m in existing["messages"]:
                if str(m).strip():
                    entries.append({"msg": str(m).strip(), "keys": [], "observed_at": str(existing.get("observed_at") or "")})
        elif existing.get("message"):
            entries.append({"msg": str(existing["message"]).strip(), "keys": [], "observed_at": str(existing.get("observed_at") or "")})

    clean_keys = sorted({str(k).strip() for k in (supersede_keys or []) if str(k).strip()})
    clean_msg = str(msg).strip()
    if clean_keys:
        key_set = set(clean_keys)
        # Supersede any older queued scout notice whose keys are a subset of this fresher update
        # (prevents stale e.g. 16:06 CI-red alert from waking controller after 16:24 CI-green!).
        entries = [
            e for e in entries
            if not (e["keys"] and set(e["keys"]).issubset(key_set))
        ]
    if not any(e["msg"] == clean_msg for e in entries):
        entries.append({"msg": clean_msg, "keys": clean_keys, "observed_at": observed_at})
    entries = entries[-10:]
    msgs = [e["msg"] for e in entries]
    _atomic_write_json(
        pending_path,
        {"observed_at": observed_at, "message": msgs[-1], "messages": msgs, "entries": entries},
    )


def _flush_pending_controller_notices(
    project_id: str,
    state_dir: Path,
    notify_fn: Optional[Callable[[str, str], bool]] = None,
) -> bool:
    pending_path = state_dir / "scout-pending-controller.json"
    if not pending_path.exists():
        return False
    pending_doc = _read_json(pending_path, {})
    if not isinstance(pending_doc, dict):
        return False
    msgs: List[str] = []
    if isinstance(pending_doc.get("messages"), list):
        msgs = [str(m).strip() for m in pending_doc["messages"] if str(m).strip()]
    elif pending_doc.get("message"):
        msgs = [str(pending_doc["message"]).strip()]
    if not msgs:
        return False
    combined = "\n".join(msgs)
    sender = notify_fn or _deliver_controller_notice
    if sender(project_id, combined):
        try:
            pending_path.unlink()
        except OSError:
            pass
        return True
    return False


def _deliver_controller_notice(project_id: str, msg: str) -> bool:
    try:
        import seats as _seats  # type: ignore
        res = _seats.send_to_seat("controller", msg, require_ready=True, project_id=project_id)
        return bool(res.get("sent"))
    except Exception:
        return False


def _sync_terminal_pr_to_store(
    project_id: str,
    repo: str,
    pr_num: int,
    pr_state: str,
    task_id_hint: str = "",
    state_dir: Optional[Path] = None,
) -> None:
    if pr_state not in ("MERGED", "CLOSED"):
        return
    base_dir = Path(state_dir) if state_dir is not None else (_config.STATE_ROOT / project_id)
    if not (base_dir / "ops.db").is_file():
        return
    try:
        st = _store.Store(project_id, db_path_override=base_dir / "ops.db")
        short_repo = repo.split("/")[-1].lower()
        repo_l = repo.lower()
        matched: List[Dict[str, Any]] = []
        if task_id_hint:
            t = st.get_task(task_id_hint)
            if t is not None:
                matched.append(t)
        for t in st.list_tasks():
            if t.get("pr_number") == pr_num:
                tr = str(t.get("repo") or "").lower()
                if not tr or tr in (repo_l, short_repo):
                    if all(m["task_id"] != t["task_id"] for m in matched):
                        matched.append(t)
        for t in matched:
            cur = str(t.get("status") or "").lower()
            if pr_state == "MERGED" and cur != "merged":
                st.upsert_task(t["task_id"], status="merged", meta={"merged_at": _store.iso_now()})
            elif pr_state == "CLOSED" and cur not in ("merged", "archived"):
                st.upsert_task(
                    t["task_id"],
                    status="archived",
                    meta={"archived_readonly": True, "human_confirmation_required": False},
                )
    except Exception:
        pass


def scout_check(
    project_id: str,
    seed: bool = False,
    auto_discover: bool = True,
    runner: Callable[..., Tuple[int, str, str]] = _default_gh_runner,
    state_dir: Optional[Path] = None,
    emit_events: bool = True,
    notify_controller: bool = False,
    notify_fn: Optional[Callable[[str, str], bool]] = None,
) -> Dict[str, Any]:
    """Zero-token local `gh` precheck for Orca PR Scout Bot.

    Auto-discovers open PRs authored by `@me` across `auto_discover_repos` (loaded from project.json or watchlist),
    compares live PR snapshots against `scout-state.json`, auto-prunes already-reported MERGED/CLOSED PRs on
    subsequent ticks, and returns `changed=True` (CLI rc=0) ONLY when a real state change occurs.
    """
    paths = scout_paths(project_id, state_dir)
    doc = scout_watchlist_doc(project_id, state_dir)
    items = list(doc["prs"])
    now = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    watchlist_dirty = False
    auto_added: List[str] = []

    if auto_discover and doc.get("auto_discover_repos"):
        existing_keys = {f"{it['repo']}#{it['pr']}" for it in items}
        discovered = _discover_open_prs(
            list(doc["auto_discover_repos"]),
            author=str(doc.get("auto_discover_author") or "@me"),
            runner=runner,
        )
        for d in discovered:
            k = f"{d['repo']}#{d['pr']}"
            if k not in existing_keys:
                items.append({
                    "repo": d["repo"],
                    "pr": d["pr"],
                    "label": d.get("title", "")[:48],
                    "task_id": "",
                    "auto_discovered": True,
                    "added_at": now,
                })
                existing_keys.add(k)
                auto_added.append(k)
                watchlist_dirty = True

    if not items:
        return {
            "changed": False, "seeded": seed, "checked": 0,
            "auto_added": auto_added, "pruned": [], "changes": [], "errors": [], "observed_at": now,
        }

    prev_state = _read_json(paths["state"], {})
    if not isinstance(prev_state, dict):
        prev_state = {}
    new_state = dict(prev_state)
    changes: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    pruned: List[str] = []
    checked = 0

    def _probe_one(item: Dict[str, Any]) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
        return item, probe_pr(str(item["repo"]), int(item["pr"]), runner=runner)

    if len(items) > 1:
        with ThreadPoolExecutor(max_workers=min(4, len(items))) as ex:
            probed = list(ex.map(_probe_one, items))
    else:
        probed = [_probe_one(items[0])]

    kept_items: List[Dict[str, Any]] = []
    for item, snap in probed:
        repo = str(item["repo"])
        pr_num = int(item["pr"])
        key = f"{repo}#{pr_num}"
        if snap is None:
            errors.append({"pr_ref": key, "reason": "gh probe failed"})
            kept_items.append(item)
            continue
        checked += 1
        prev_fp = prev_state.get(key) if isinstance(prev_state.get(key), dict) else None
        curr_fp = scout_fingerprint(snap, prev_fp=prev_fp)
        new_state[key] = curr_fp

        if curr_fp["state"] in ("MERGED", "CLOSED"):
            _sync_terminal_pr_to_store(
                project_id,
                repo,
                pr_num,
                curr_fp["state"],
                task_id_hint=str(item.get("task_id") or ""),
                state_dir=paths["state"].parent,
            )

        # Already-terminal PR whose transition was already reported in an earlier tick -> prune cleanly
        if prev_fp is not None and prev_fp.get("state") in ("MERGED", "CLOSED") and curr_fp["state"] in ("MERGED", "CLOSED"):
            pruned.append(key)
            new_state.pop(key, None)
            watchlist_dirty = True
            continue

        kept_items.append(item)
        if seed:
            continue
        if prev_fp is None:
            # First observation of a newly discovered PR: baseline cleanly so CI settle / review change wakes scout
            continue
        changed_fields = scout_actionable_changes(prev_fp, curr_fp)
        if changed_fields:
            changes.append({
                "pr_ref": key,
                "repo": repo,
                "pr": pr_num,
                "label": item.get("label") or "",
                "task_id": item.get("task_id") or "",
                "changed_fields": changed_fields,
                "previous": {k: prev_fp.get(k) for k in changed_fields},
                "current": {k: curr_fp.get(k) for k in changed_fields},
                "snapshot": curr_fp,
            })

    if watchlist_dirty:
        kept_items.sort(key=lambda x: (str(x["repo"]), int(x["pr"])))
        doc["prs"] = kept_items
        _atomic_write_json(paths["watchlist"], doc)

    _atomic_write_json(paths["state"], new_state)

    if changes and not seed:
        delta_doc = {
            "observed_at": now,
            "project_id": project_id,
            "changes": changes,
            "auto_added": auto_added,
            "pruned": pruned,
            "errors": errors,
        }
        _atomic_write_json(paths["delta"], delta_doc)
        if emit_events:
            try:
                _events.emit_event(
                    project_id,
                    "pr.scout_delta",
                    {
                        "observed_at": now,
                        "prs": [c["pr_ref"] for c in changes],
                        "delta_path": str(paths["delta"]),
                        "changes": [
                            {"pr_ref": c["pr_ref"], "changed_fields": c["changed_fields"], "current": c["current"]}
                            for c in changes
                        ],
                    },
                    seat_id="pr-scout",
                    dedupe_id="",
                )
            except Exception:
                pass
        controller_notified = False
        controller_changes: List[Dict[str, Any]] = []
        controller_skipped_noise: List[str] = []
        for c in changes:
            ctrl_fields = set(c.get("changed_fields") or ()) & CONTROLLER_NOTIFY_FIELDS
            if not ctrl_fields:
                controller_skipped_noise.append(c["pr_ref"])
                continue
            controller_changes.append(c)

        if notify_controller:
            if controller_changes:
                msg = _format_scout_precheck_alert(controller_changes, now, delta_path=paths["delta"])
                _queue_controller_notice(
                    paths["state"].parent,
                    now,
                    msg,
                    supersede_keys=[str(c.get("pr_ref") or f"#{c.get('pr')}") for c in controller_changes],
                )
            controller_notified = _flush_pending_controller_notices(project_id, paths["state"].parent, notify_fn=notify_fn)
        return {
            "changed": True,
            "seeded": False,
            "checked": checked,
            "auto_added": auto_added,
            "pruned": pruned,
            "changes": changes,
            "errors": errors,
            "delta_path": str(paths["delta"]),
            "controller_notified": controller_notified,
            "controller_skipped_noise": controller_skipped_noise,
            "observed_at": now,
        }

    # Flush any previously deferred controller notices when controller is ready
    flushed_pending = False
    if notify_controller and not seed:
        flushed_pending = _flush_pending_controller_notices(project_id, paths["state"].parent, notify_fn=notify_fn)

    return {
        "changed": False,
        "seeded": seed,
        "checked": checked,
        "auto_added": auto_added,
        "pruned": pruned,
        "changes": [],
        "errors": errors,
        "flushed_pending_controller_notice": flushed_pending,
        "state_path": str(paths["state"]),
        "observed_at": now,
    }


def notify_bot_orca(
    bot: str,
    subject: str,
    body: str,
    runner: Optional[Callable[..., Tuple[int, str, str]]] = None,
) -> Dict[str, Any]:
    """Wake an Orca Bot immediately via `orca orchestration send --to bot:<name>`."""
    argv = [
        "orca", "orchestration", "send",
        "--to", f"bot:{bot}",
        "--subject", subject,
        "--body", body,
        "--type", "status",
        "--json",
    ]
    if runner is None:
        try:
            r = subprocess.run(argv, capture_output=True, text=True, timeout=25)
            rc, out, err = r.returncode, r.stdout, r.stderr
        except Exception as exc:
            return {"ok": False, "bot": bot, "argv": argv, "error": str(exc)}
    else:
        rc, out, err = runner(argv)
    parsed: Dict[str, Any] = {}
    try:
        parsed = json.loads(out) if out.strip() else {}
    except Exception:
        parsed = {}
    ok = (rc == 0) and bool(parsed.get("ok", True))
    return {"ok": ok, "bot": bot, "argv": argv, "result": parsed.get("result"), "error": "" if ok else (err or out).strip()}


# ------------------------------------------------------------------ local issue triage precheck
DEFAULT_BUG_REPO = os.environ.get("AGENT_OPS_ISSUE_REPO", "")


def bug_triage_paths(project_id: str, state_dir: Optional[Path] = None) -> Dict[str, Path]:
    base = Path(state_dir) if state_dir is not None else (_config.STATE_ROOT / project_id)
    return {
        "state": base / "bug-triage-state.json",
        "delta": base / "bug-triage-delta.json",
    }


def triage_receipt(project_id, state_dir, delta):
    """A daily report can contain several batches. Require every issue in this receipt."""
    if not delta.get("issues"):
        return "empty"
    if delta.get("project")!=project_id:
        return "verify"
    try:
        stamp = datetime.datetime.fromisoformat(delta["observed_at"])
        path = Path(_config.load_project_config(project_id)["sot_dir"])/"codex-triage"/(stamp.date().isoformat()+".md")
        if not path.is_file():
            return "pending"
        if path.is_symlink() or path.parent.is_symlink():
            return "verify"
        if path.stat().st_mtime < stamp.timestamp():
            return "pending"
        expected = {int(it["number"]) for it in delta["issues"]}
        if len(expected) != len(delta["issues"]) or delta.get("count", len(expected)) != len(expected):
            return "verify"
        report = path.read_text(encoding="utf-8")
        numbers = {int(n) for n in re.findall(r"^#{1,4}\s+#(\d+)\b",report,re.M)}
        if not expected.issubset(numbers):
            return "verify"
        custom = (delta.get("repo"),delta.get("assignee"))!=(DEFAULT_BUG_REPO,"@me")
        events = Path(state_dir)/"events.jsonl"
        if events.exists():
            with events.open(encoding="utf-8") as f:
                for line in f:
                    if '"bug.triage_done"' not in line:
                        continue
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(ev, dict) or not isinstance(ev.get("payload"), dict):
                        continue
                    payload = ev["payload"]
                    if not isinstance(ev.get("ts"), (int, float)) or type(payload.get("count")) is not int:
                        continue
                    if (ev.get("type")=="bug.triage_done" and ev.get("project_id")==project_id
                        and ev.get("ts",0)>=stamp.timestamp() and payload.get("report")==str(path)
                        and payload.get("count")==len(expected)
                        and (not custom or bool(payload.get("batch_id")))
                        and payload.get("batch_id",delta.get("batch_id"))==delta.get("batch_id")):
                        return "delivered"
        return "verify"
    except (OSError,ValueError,TypeError,KeyError,AttributeError):
        return "verify"


def bug_check(project_id, repo=DEFAULT_BUG_REPO, assignee="@me", limit=20, max_items=5,
              seed=False, state_dir=None, runner=_default_gh_runner):
    base = Path(state_dir) if state_dir is not None else _config.STATE_ROOT/project_id
    project_state = base
    if (repo,assignee)!=(DEFAULT_BUG_REPO,"@me"):
        base = base/"triage"/hashlib.sha256(json.dumps([repo,assignee]).encode()).hexdigest()[:24]
    base.mkdir(mode=0o700,parents=True,exist_ok=True)
    with (base/"bug-triage.lock").open("a") as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            return {"changed":False,"changes":[],"status":"precheck_running"}
        return _bug_check(project_id,repo,assignee,limit,max_items,seed,base,runner,project_state)


def _bug_check(project_id,repo,assignee,limit,max_items,seed,state_dir,runner,project_state):
    paths = bug_triage_paths(project_id,state_dir)
    clock = datetime.datetime.now().astimezone()
    now = clock.isoformat(timespec="microseconds")
    def read_checked(path):
        obj = _read_json(path,None) if path.exists() else {}
        if not isinstance(obj,dict):
            raise ValueError("预诊状态不可读，保留原文件")
        return obj
    prev_state = read_checked(paths["state"])
    previous = read_checked(paths["delta"])
    receipt = triage_receipt(project_id,project_state,previous)
    if previous and (previous.get("repo")!=repo or previous.get("assignee")!=assignee):
        raise ValueError("预诊归属发生变化，请先核对旧批次")
    if receipt in ("verify", "pending") and not seed:
        # A missing or unmatched receipt cannot freeze all future issue checks.
        try:
            due = float(previous.get("retry_after") or 0) if "retry_after" in previous else (
                datetime.datetime.fromisoformat(previous["observed_at"]).timestamp() + 3600)
        except (TypeError, ValueError, KeyError):
            return {"changed": False, "changes": [], "error": "预诊批次时间不可读", "status": "verify"}
        if clock.timestamp() < due:
            if receipt == "verify":
                return {"changed": False, "changes": [], "error": "交付回执待核对", "status": "verify"}
            return {"changed": False, "changes": [], "status": "awaiting_receipt"}
    retried = set()
    for it in previous.get("issues",[]):
        key = str(it["number"])
        if receipt=="delivered":
            prev_state[key] = {**{k:it[k] for k in ("updatedAt","title","labels")},
                               "delivered_at":previous["observed_at"]}
        elif receipt in ("pending", "verify"):
            # Older versions wrote seen_at before dispatch. Reconsider just that batch.
            if prev_state.get(key,{}).get("seen_at")==previous["observed_at"]:
                del prev_state[key]
            retried.add((key,it["updatedAt"]))
    if receipt=="delivered":
        _atomic_write_json(paths["state"],prev_state)
        _atomic_write_json(paths["delta"],{**previous,"issues":[],"count":0,"status":"delivered"})


    gh_args = [
        "issue", "list",
        "-R", repo,
        "--state", "open",
        "--assignee", assignee,
        "--limit", str(max(1, int(limit))),
        "--json", "number,title,labels,assignees,updatedAt,url",
    ]
    rows = _gh_json(gh_args, runner=runner)
    if not isinstance(rows, list):
        return {
            "changed": False,
            "seeded": seed,
            "repo": repo,
            "assignee": assignee,
            "checked": 0,
            "changes": [],
            "error": "gh issue list failed or returned non-list JSON",
            "observed_at": now,
        }

    normalized: List[Dict[str, Any]] = []
    assignee_l = (assignee or "").strip().lower()
    for raw in rows:
        if not isinstance(raw, dict) or raw.get("number") is None:
            continue
        assignees = [
            str(a.get("login") or "").strip()
            for a in (raw.get("assignees") or [])
            if isinstance(a, dict) and str(a.get("login") or "").strip()
        ]
        if assignee_l and assignee_l != "@me":
            if assignee_l not in {a.lower() for a in assignees}:
                continue
        labels = sorted(
            str(lb.get("name") or "").strip()
            for lb in (raw.get("labels") or [])
            if isinstance(lb, dict) and str(lb.get("name") or "").strip()
        )
        normalized.append({
            "number": int(raw["number"]),
            "title": str(raw.get("title") or "").strip(),
            "updatedAt": str(raw.get("updatedAt") or "").strip(),
            "url": str(raw.get("url") or f"https://github.com/{repo}/issues/{raw['number']}").strip(),
            "labels": labels,
            "assignees": assignees,
        })

    if not seed and retried and len(rows)>=max(1,int(limit)) and not {k for k,_ in retried}.issubset({str(it["number"]) for it in normalized}):
        if int(limit)<1000:
            return _bug_check(project_id,repo,assignee,1000,max_items,seed,state_dir,runner,project_state)
        return {"changed":False,"changes":[],"error":"列表已达上限，无法核实待补版本归属"}
    # Newest updated first so `max_items` always prioritizes freshest assigned bugs
    normalized.sort(key=lambda item: (item["updatedAt"], item["number"]), reverse=True)
    open_keys = {str(it["number"]) for it in normalized}
    full_window = len(rows)<max(1,int(limit))
    next_state = {k:v for k,v in prev_state.items() if not full_window or k in open_keys}
    pruned = [k for k in prev_state if k not in next_state]

    if seed:
        for it in normalized:
            next_state[str(it["number"])] = {
                "updatedAt": it["updatedAt"],
                "title": it["title"],
                "labels": it["labels"],
                "seen_at": now,
            }
        _atomic_write_json(paths["state"], next_state)
        _atomic_write_json(paths["delta"],{})
        return {
            "changed": False,
            "seeded": True,
            "repo": repo,
            "assignee": assignee,
            "checked": len(normalized),
            "pruned": pruned,
            "changes": [],
            "state_path": str(paths["state"]),
            "observed_at": now,
        }

    pending_changes: List[Dict[str, Any]] = []
    for it in normalized:
        k = str(it["number"])
        prev = next_state.get(k)
        if not isinstance(prev, dict):
            pending_changes.append({**it, "reason": "new"})
        else:
            changed_fields: List[str] = []
            if prev.get("updatedAt") != it["updatedAt"]:
                changed_fields.append("updatedAt")
            if prev.get("labels") != it["labels"]:
                changed_fields.append("labels")
            if changed_fields:
                pending_changes.append({**it, "reason": "updated", "changed_fields": changed_fields})

    for change in pending_changes:
        if (str(change["number"]),change["updatedAt"]) in retried:
            change["reason"] = "retry"
    pending_changes.sort(key=lambda x:x["reason"]!="retry")
    selected = pending_changes[: max(1, int(max_items))]
    deferred = max(0, len(pending_changes) - len(selected))

    if selected:
        _atomic_write_json(paths["state"], next_state)
        delta_doc = {
            "batch_id": hashlib.sha256(json.dumps([repo,assignee,[(it["number"],it["updatedAt"],it["labels"]) for it in selected]]).encode()).hexdigest(),
            "retry_after": clock.timestamp()+3600,
            "status": "pending",
            "project": project_id,
            "repo": repo,
            "assignee": assignee,
            "observed_at": now,
            "count": len(selected),
            "deferred_count": deferred,
            "issues": selected,
        }
        _atomic_write_json(paths["delta"], delta_doc)
        return {
            "changed": True,
            "seeded": False,
            "repo": repo,
            "assignee": assignee,
            "checked": len(normalized),
            "pruned": pruned,
            "deferred_count": deferred,
            "changes": selected,
            "batch_id": delta_doc["batch_id"],
            "delta_path": str(paths["delta"]),
            "state_path": str(paths["state"]),
            "observed_at": now,
        }

    if pruned or not paths["state"].exists() or retried:
        _atomic_write_json(paths["state"], next_state)
    if retried:
        _atomic_write_json(paths["delta"],{})
    return {
        "changed": False,
        "seeded": False,
        "repo": repo,
        "assignee": assignee,
        "checked": len(normalized),
        "pruned": pruned,
        "deferred_count": 0,
        "changes": [],
        "state_path": str(paths["state"]),
        "observed_at": now,
    }
