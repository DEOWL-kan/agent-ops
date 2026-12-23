"""Join local delivery, PR scouting and seat state for the board."""
from __future__ import annotations

from collections import Counter, defaultdict
import json
from pathlib import Path
import re
import time
from typing import Any

from config import GOVERNANCE_CHECK_NAMES
from store import TERMINAL_RUN_STATUSES
import operations

STAGES = ("写码", "异构审", "CI 检查", "外部评审", "已合入")
KPIS = ("need_user", "working", "waiting_external", "auto_merge", "done")
BLOCKERS = {"CI 未通过", "有合并冲突", "评审待修", "流程阻塞", "评审阻塞", "等流程门禁"}
RUN_STALE_SEC = 45 * 60  # Kept in sync with the supervisor by the board contract test.
ACTIVE_TASKS = {"running", "working", "active", "in_progress", "review", "reviewing"}
FINISHED_TASKS = {"done", "completed", "succeeded", "merged"}
HUMAN_GATES = {"blocked", "waiting_user", "frozen", "frozen_r2_fail"}
_LOCAL_IN_FLIGHT_TASKS = ACTIVE_TASKS | {"waiting_review", "in_review"}

def _is_awaiting_human_review(group: str, scout: dict, pr: dict | None, status: str = "") -> bool:
    """Return True when an OPEN non-draft PR has settled CI and is genuinely waiting for human approval."""
    if not pr or str(pr.get("state") or "").upper() != "OPEN":
        return False
    st = str(status or "").lower()
    if st in _LOCAL_IN_FLIGHT_TASKS or st in HUMAN_GATES or st.startswith("frozen"):
        return False
    if group in {"done", "backlog", "working", "auto_merge", "need_user"}:
        return False
    if scout.get("is_draft") or scout.get("mergeable") == "CONFLICTING" or scout.get("baseline_behind") is True:
        return False
    if scout.get("checks_all_settled") is not True or pr.get("tech_ci") in {"pending", "failed"}:
        return False
    failed = list(pr.get("tech_failed_checks") or [])
    failed.extend(pr.get("flow_failed_checks") or [])
    if any(str(name).strip().lower() not in GOVERNANCE_CHECK_NAMES for name in failed):
        return False
    review_decision = str(scout.get("review_decision") or "").upper()
    if review_decision == "APPROVED":
        return False
    reviewer_user = str(pr.get("reviewer") or "").lower()
    reviewer_state = str(pr.get("human_review_state") or "").upper()
    matches_head = pr.get("review_matches_head") is True
    if matches_head and not reviewer_user.endswith("[bot]") and reviewer_state in {"APPROVED", "CHANGES_REQUESTED"}:
        return False
    if str(pr.get("bot_state") or "").upper() == "CHANGES_REQUESTED" and matches_head:
        return False
    if review_decision == "CHANGES_REQUESTED":
        return False
    return True


def _object(value: Any) -> dict:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _read_object(path: Path) -> dict:
    try:
        return _object(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError):
        return {}


def _pr_badge(ref: str, number: int, repo: str, scout: dict, meta: dict) -> dict:
    head = str(scout.get("head_sha") or meta.get("pushed_head") or meta.get("head") or "")
    failed = set(scout.get("failed_checks") or []) | set(scout.get("tech_failed_checks") or [])
    flow = sorted(n for n in failed if str(n).strip().lower() in GOVERNANCE_CHECK_NAMES)
    tech = sorted(failed.difference(flow))
    old_bot = str(scout.get("latest_human_review_user") or "").lower().endswith("[bot]")
    if tech:
        ci = "failed"
    elif scout.get("tech_checks_all_green", scout.get("checks_all_green")) is True:
        ci = "green"
    elif flow and scout.get("checks_all_settled") is True:
        ci = "unknown"
    elif scout.get("tech_checks_all_green") is False or scout.get("checks_all_settled") is False:
        ci = "pending"
    else:
        ci = "unknown"
    return {
        "repo": repo,
        "number": number,
        "url": scout.get("pr_url") or (f"https://github.com/{repo}/pull/{number}" if "/" in repo else ""),
        "head_short": head[:12],
        "head_sha": head,
        "state": scout.get("state"),
        "tech_ci": ci,
        "tech_failed_checks": tech,
        "flow_failed_checks": flow,
        "bot_state": scout.get("bot_state") or "",
        "coderabbit": scout.get("coderabbit_state"),
        "human_review_state": None if old_bot else scout.get("latest_human_review_state"),
        "review_round": meta.get("review_round"),
        "review_id": scout.get("latest_human_review_id"),
        "review_matches_head": scout.get("latest_human_review_matches_head"),
        "reviewer": None if old_bot else scout.get("latest_human_review_user"),
    }


def _progress(status: str, meta: dict, scout: dict, pr: dict, actor: str, *, silent=False) -> tuple:
    phase = str(meta.get("phase") or "").lower()
    verdict = str(meta.get("review_verdict") or "").upper()
    pr_state = str(pr.get("state") or "").upper()
    ci = pr.get("tech_ci")
    rabbit = str(pr.get("coderabbit") or "").upper()
    human = str(pr.get("human_review_state") or "").upper()
    if pr.get("review_matches_head") is not True:
        human = ""
    reviewer = ("@" + str(pr["reviewer"])) if pr.get("reviewer") else "评审人"
    if pr_state == "MERGED":
        return "done", 5, "已合入", "已合入 " + str(meta.get("base_branch") or "目标分支")
    if pr_state != "OPEN" and status in FINISHED_TASKS:
        return "done", 5, "已完成", "交付任务已完成"
    if status in HUMAN_GATES or status.startswith("frozen") or meta.get("human_confirmation_required") is True:
        round_label = f"R{meta['review_round']} 冻结" if meta.get("review_round") else "需要确认下一步"
        return "need_user", 4 if pr and (scout or meta.get("review_round")) else 2 if verdict else 1, "待拍板", f"卡在人工拍板 · {round_label}"
    if meta.get("archived_readonly") or pr_state == "CLOSED" or status in {"shelved", "cancelled", "canceled", "archived"}:
        return "backlog", 4 if pr else 1, "已搁置", "已归档" if meta.get("archived_readonly") else "当前未安排执行"
    # A stale local phase must not hide a more recent PR blocker.
    if not (silent and scout):
        if "fixing" in phase or "implement" in phase or "writing" in phase:
            return "working", 1, "修复中", f"{actor} 正在修复"
        if status in {"review", "reviewing"} or "reviewing" in phase or "heterogeneous_review" in phase:
            rev_actor = str(meta.get("reviewer_actor") or ("AGY 席" if actor == "Codex 席" else "Codex 席"))
            return "working", 2, "异构审中", f"{rev_actor} 正在复审"
    if pr:
        if not scout and status not in ACTIVE_TASKS:
            return "waiting_external", 4, "待核对 PR", "缺少当前 PR 快照，先核对最新状态"
        if scout.get("is_draft"):
            return ("working" if status in ACTIVE_TASKS else "backlog"), 1, "草稿", f"{actor} 准备提交评审" if status in ACTIVE_TASKS else "草稿等待继续推进"
        if scout.get("mergeable") == "CONFLICTING":
            return "working", 1, "有合并冲突", "核对目标分支，处理冲突后复验"
        if ci == "failed":
            return "working", 3, "CI 未通过", "技术检查未通过 · 待执行席处理"
        bot = pr.get("bot_state")
        if "CHANGES_REQUESTED" in (human, rabbit, bot):
            who = reviewer if human == "CHANGES_REQUESTED" else "CodeRabbit" if rabbit == "CHANGES_REQUESTED" else "Review Bot"
            return "working", 4, "评审待修", f"核对 {who} 在当前提交的改动请求"
        flow = {name.strip().lower() for name in pr.get("flow_failed_checks", [])}
        if ci == "pending":
            return "waiting_external", 3, "等 CI", "等待技术检查结束"
        if scout or "waiting_review" in phase:
            decision = str(scout.get("review_decision") or "").upper()
            gov_failed = bool(flow or scout.get("governance_flow_failed"))
            clear = (not gov_failed and scout.get("checks_all_green") is True
                     and scout.get("checks_all_settled") is True and decision == "APPROVED")
            if clear and ci == "green" and pr_state == "OPEN" and human == "APPROVED":
                return "auto_merge", 5, "待合入", f"{reviewer} 已批 · 等待合入"
            if decision == "CHANGES_REQUESTED" and not gov_failed:
                return "waiting_external", 4, "评审阻塞", "核对改动请求是否对应当前提交"
            if gov_failed:
                if _is_awaiting_human_review("waiting_external", scout, pr, status):
                    return "waiting_external", 4, "等人工评审", "等待本次提交的人工审批"
                if decision == "APPROVED":
                    return "working", 4, "流程阻塞", "人工已批，核对流程检查日志"
                if decision == "CHANGES_REQUESTED":
                    return "waiting_external", 4, "评审阻塞", "核对改动请求是否对应当前提交"
                return "waiting_external", 4, "等流程门禁", "核对评审结果和流程检查"
            if human == "APPROVED":
                return "waiting_external", 4, "等合入门禁", f"{reviewer} 已批 · 等合入检查通过"
            if rabbit != "APPROVED" and human in {"", "PENDING"} and "waiting_review" not in phase:
                return "waiting_external", 4, "等外部评审", "等 CodeRabbit 或人工评审"
            return "waiting_external", 4, "等人工评审", f"待 {reviewer} 评审"
    if status in ACTIVE_TASKS:
        if verdict in {"FAIL", "FAILED"} and meta.get("must_fix"):
            return "working", 1, "修复中", f"{actor} 处理异构审必修项"
        return "working", 1, "推进中", f"{actor} 推进中"
    if verdict == "PASS" and "waiting_gate2" in phase:
        return "waiting_external", 3, "等交付门禁", "异构审已通过 · 等下一道门禁"
    if verdict == "PASS" and status == "waiting":
        return "waiting_external", 2, "异构审已通过", "异构审已通过 · 等后续安排"
    if status in {"waiting_review", "in_review"}:
        return "working", 2, "待异构审", "写席已交卷 · 待总控派异构审"
    return "backlog", 1, "待安排", "等待安排执行"


def _stages(group, stage, label, pr, meta, *, silent=False):
    """Advancing a task does not prove that CI passed, or that a local completion was merged."""
    def state(i):
        if group=="done" and label=="已合入":
            return "done"
        if i==stage and group not in {"done","backlog"}:
            if group=="need_user" or label in BLOCKERS:
                return "blocked"
            if silent and group=="working":
                return "unknown"
            if label=="异构审已通过":
                return "done"
            return "active"
        if i>=stage:
            return "pending"
        if i==2:
            return {"PASS":"done","FAIL":"blocked","FAILED":"blocked"}.get(str(meta.get("review_verdict")).upper(),"unknown")
        if i==3:
            return {"green":"done","failed":"blocked","pending":"active"}.get(pr.get("tech_ci"),"unknown")
        if i==4 and group=="done":
            return "unknown"
        return "done"
    return [{"label":name, "state":state(i)} for i,name in enumerate(STAGES,1)]


def build_live_board(state_dir: Path, cfg: dict, db: dict, sessions: list[dict]) -> dict:
    scout = {k.lower(): (k, v) for k, v in _read_object(state_dir / "scout-state.json").items()
             if isinstance(v, dict) and re.fullmatch(r"[\w.-]+/[\w.-]+#\d+", k)}
    seats = {k: v for k, v in _read_object(state_dir / "seats.json").items() if isinstance(v, dict)}
    seat_by_handle = {v["handle"]: k for k, v in seats.items() if v.get("handle")}
    seats_by_dir = defaultdict(list)
    for key, seat in seats.items():
        if seat.get("workdir"):
            seats_by_dir[seat["workdir"]].append(key)
    current = {}
    for session in sessions:
        if session["stale"]:
            continue
        handle = session.get("orca_terminal_handle")
        key = seat_by_handle.get(handle) or session.get("seat_id")
        if not key and not handle and len(seats_by_dir.get(session.get("cwd"), [])) == 1:
            candidate = seats_by_dir[session["cwd"]][0]
            if not seats[candidate].get("model") or seats[candidate]["model"] == session["model"]:
                key = candidate
        if key in seats and handle and seats[key].get("handle") not in (None, "", handle):
            continue
        current.setdefault(key or session["session_id"], (key, session))

    tasks = {row["task_id"]: row for row in db["tasks"]}
    runs = {r["task_id"]: r for r in reversed(db["runs"]) if r.get("status") == "running" and not r.get("finished_at")
            and r.get("epoch") == tasks.get(r["task_id"], {}).get("epoch")
            and tasks.get(r["task_id"], {}).get("status") not in TERMINAL_RUN_STATUSES | {"archived", "shelved", "waiting_review", "pr_pushed"}}
    # An unfinished run can outlive its terminal. Keep ownership, not a claim of liveness.
    now = time.time()
    silent = set()
    for task_id, run in runs.items():
        stamp = run.get("heartbeat_at")
        if stamp is None:
            stamp = run.get("started_at")
        if type(stamp) not in (int,float) or not now-RUN_STALE_SEC < stamp <= now:
            silent.add(task_id)
    running_by_seat = {r["seat_id"]: tid for tid, r in runs.items() if r.get("seat_id") and tid not in silent}
    assigned = {}
    for task in sorted(tasks.values(), key=lambda t: t.get("updated_at") or "", reverse=True):
        if task.get("assigned_seat") and task.get("status") in ACTIVE_TASKS and task["task_id"] not in silent:
            assigned.setdefault(task["assigned_seat"], task["task_id"])

    active_seats = []
    for idx in dict.fromkeys([*current, *running_by_seat]):
        key, session = current.get(idx, (idx, {}))
        task_id = running_by_seat.get(key) or assigned.get(key)
        if not task_id and session.get("cwd") and session["cwd"] != cfg.get("root"):
            matches = [t for t in tasks.values() if t.get("worktree") == session["cwd"]
                       and t.get("status") in ACTIVE_TASKS and t["task_id"] not in silent]
            if len(matches) == 1:
                task_id = matches[0]["task_id"]
        task = tasks.get(task_id, {})
        seat = seats.get(key, {})
        active_seats.append({
            "seat_id": key,
            "title": seat.get("title") or key or f"{session.get('host', 'AI').upper()} 会话",
            "model": session.get("model") or seat.get("model") or runs.get(task_id, {}).get("model"),
            "preset": seat.get("preset"),
            "workdir": seat.get("workdir") or session.get("cwd"),
            "task_id": task_id,
            "task_title": task.get("title"),
            "pr_number": task.get("pr_number"),
            "is_busy": idx in running_by_seat or session.get("agent_state") == "working" or bool(session.get("active_tasks")),
            **{field: session[field] for field in ("session_id", "ctx_pct", "compact_pct", "rotation_pct",
                                                  "needs_rotation", "rolling_tok_per_sec") if field in session},
        })
    active_by_id = {s["seat_id"]: s for s in active_seats if s["seat_id"]}

    repo_slugs = {r.get("id"): r["github"] for r in cfg.get("repos", []) if r.get("github")}
    repo_branches = {r["github"].lower(): r.get("base_branch") for r in cfg.get("repos", []) if r.get("github")}
    items, needs, awaiting_human = [], [], {}

    def append(task: dict, ref: str, pr_scout: dict) -> None:
        task_id = task.get("task_id")
        meta = _object(task.get("meta_json") or task.get("meta"))
        number = int(ref.rsplit("#", 1)[1]) if ref else task.get("pr_number")
        repo = ref.split("#", 1)[0] if ref else ""
        title = task.get("title") or pr_scout.get("title") or task_id or f"{repo.split('/')[-1]} #{number}"
        if not meta.get("review_round"):
            match = re.search(r"\bR(\d+)/\d+\b|review_r(\d+)\b", title + " " + str(meta.get("phase") or ""), re.I)
            if match:
                meta["review_round"] = next(g for g in match.groups() if g)
        if not meta.get("base_branch"):
            meta["base_branch"] = repo_branches.get(repo.lower())
        pr = _pr_badge(ref, number, repo, pr_scout, meta) if number else None
        status = str(task.get("status") or "").lower()
        if pr and not pr["state"] and (status == "merged" or meta.get("merged_at") or (
            status in FINISHED_TASKS and (meta.get("merge_commit") or meta.get("merge_commit_oid"))
        )):
            pr["state"] = "MERGED"
        run = runs.get(task_id, {})
        key = run.get("seat_id") or task.get("assigned_seat")
        seat = seats.get(key, {})
        quiet = task_id in silent
        seat_info = {
            "seat_id": key, "title": seat.get("title") or key,
            "model": run.get("model") if quiet else (
                seat.get("model") or active_by_id.get(key, {}).get("model") or run.get("model")),
            "silent_run": quiet,
            "is_busy": active_by_id.get(key, {}).get("is_busy", False)
                       and active_by_id[key]["task_id"] == task_id,
        } if key else None
        provider = str(seat.get("provider") or seat.get("preset") or run.get("host") or "").lower()
        actor = "Codex 席" if provider.startswith("codex") else "AGY 席" if provider == "agy" or "gemini" in str(seat.get("model")) else "执行席"
        group, stage, label, owner = _progress(status, meta, pr_scout, pr or {}, actor, silent=quiet)
        if quiet and group=="working" and label in {"推进中","修复中","异构审中","草稿"}:
            if label!="草稿":
                label = "心跳待核实"
            owner = "先核对原窗口，避免重复派活"
        reason = (meta.get("freeze_reason") or meta.get("frozen_reason") or meta.get("blocker")
                  or meta.get("reason") or "请确认后续处理方式")
        items.append({
            "task_id": task_id, "title": title, "epoch": task.get("epoch"), "group": group,
            "repo": repo or task.get("repo"), "updated_at": task.get("updated_at"),
            "blocked": group=="need_user" or label in BLOCKERS,
            "stage_index": stage, "status_label": label, "owner_label": owner, "seat_info": seat_info,
            "pr_badge": pr, "stages": _stages(group, stage, label, pr or {}, meta, silent=quiet),
        })
        if group == "need_user":
            question = meta.get("decision_question")
            choices = meta.get("decision_options")
            if isinstance(question,str):
                items[-1]["decision_question"] = question
            if isinstance(choices,list) and all(isinstance(x,str) for x in choices):
                items[-1]["decision_options"] = choices
            needs.append({
                "kind": "task", "task_id": task_id, "pr_number": number, "title": title,
                "reason": reason, "review_round": meta.get("review_round"),
                "round": meta.get("round"), "must_fix": meta.get("must_fix"),
                "review_verdict": meta.get("review_verdict"),
                "pr_url": pr["url"] if pr else None,
            })
        if pr and number and _is_awaiting_human_review(group, pr_scout, pr, status):
            short_repo = repo.split("/")[-1] if repo else ""
            awaiting_human[(repo.lower(), int(number))] = {
                "repo": repo,
                "short_repo": short_repo,
                "number": int(number),
                "url": pr["url"],
            }

    seen = set()
    for task in tasks.values():
        num = task.get("pr_number")
        repo = str(task.get("repo") or "")
        repo = repo_slugs.get(repo, repo)
        ref = f"{repo}#{num}" if repo and num else ""
        if num and ref.lower() not in scout:
            matches = [value[0] for k, value in scout.items() if k.endswith(f"#{num}") and
                       (not repo or k.split("#")[0].endswith(f"/{repo.lower()}"))]
            if len(matches) == 1:
                ref = matches[0]
        canonical, info = scout.get(ref.lower(), (ref, {}))
        if canonical:
            seen.add(canonical.lower())
        append(task, canonical, info)
    for key, (ref, info) in scout.items():
        if key not in seen and str(info.get("state") or "").upper() == "OPEN":
            append({}, ref, info)

    for seat_id, entry in seats.items():
        if entry.get("pending_handoff"):
            needs.append({"kind":"rotation","task_id":entry.get("task_id"),"title":entry.get("title") or seat_id,
                          "reason":"新窗口待确认，请核对接手清单和原窗口状态"})
    for seat in active_seats:
        if seat.get("needs_rotation") and not seats.get(seat["seat_id"],{}).get("pending_handoff"):
            needs.append({
                "kind": "rotation", "task_id": seat["task_id"], "pr_number": seat["pr_number"],
                "title": seat["title"],
                "reason": (f"上下文 {seat['ctx_pct']:.1f}% · " if isinstance(seat.get("ctx_pct"),(float,int)) else "")+
                          "请先保存进度，再换窗接力",
            })
    counts = Counter(item["group"] for item in items)
    repo_order = {r["github"].lower(): idx for idx, r in enumerate(cfg.get("repos", [])) if r.get("github")}
    human_prs = sorted(
        awaiting_human.values(),
        key=lambda p: (repo_order.get(p["repo"].lower(), 999), p["short_repo"], -p["number"]),
    )
    return {
        "operations": {"health":dict(operations.health(state_dir,tasks,db,seats),silent_runs=len(silent)),"routes":operations.routes(cfg)},
        "kpis": {k: len(needs) if k == "need_user" else counts[k] for k in KPIS},
        "needs_user": needs, "awaiting_human_prs": human_prs, "pipeline_items": items, "active_seats": active_seats,
    }
