#!/usr/bin/env python3
"""agent-ops unified CLI.

Exit codes: 0 ok · 1 refused (lease full / lock held by another seat / seat not ready) · 2 stale epoch ·
3 not found / bad input.

Examples:
  ops.py status --project my-project --json
  ops.py task upsert --project my-project --id fix-x --title "Fix X" --tier L --bump-epoch
  ops.py run start --project my-project --task-id fix-x --seat w1 --model gemini-4-neon-xhigh
  ops.py run heartbeat --project my-project --run-id <run> --epoch 2 [--status done]
  ops.py lease acquire --project my-project --resource cpu_heavy --run-id <run> --pid <pid> --seat w1
  ops.py lock acquire --project my-project --file src/a.py --task-id fix-x --seat w1
  ops.py event emit --project my-project --type review.done --payload '{"verdict":"PASS"}'
  ops.py seat classify --text "$(tmux capture-pane -p)"
  ops.py seat route --role writer --tier L --shard 1
  ops.py health clean --project my-project [--apply]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Dict, List, Optional

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

import config  # noqa: E402
import events  # noqa: E402
import pr_watch  # noqa: E402
import seats  # noqa: E402
import store  # noqa: E402
import supervisor  # noqa: E402

RC_OK, RC_REFUSED, RC_STALE, RC_BAD = 0, 1, 2, 3


def _out(obj: Any, as_json: bool = True) -> None:
    if as_json:
        print(json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True, default=str))
    else:
        print(obj)


def _project(args: argparse.Namespace) -> str:
    if args.project:
        return args.project
    env_p = os.environ.get("AGENT_OPS_PROJECT", "").strip()
    if env_p:
        return env_p
    projs = config.list_projects()
    if len(projs) == 1 and projs[0].get("id"):
        return str(projs[0]["id"])
    return config.DEFAULT_PROJECT_ID


# ---------------------------------------------------------------------- status
def _snapshot(project_id: str) -> Dict[str, Any]:
    st = store.Store(project_id)
    return {
        "project_id": project_id,
        "db": str(st.path),
        "tasks": st.list_tasks(),
        "active_runs": st.list_runs(active_only=True),
        "leases": st.list_leases(),
        "file_locks": st.list_file_locks(),
        "recent_events": events.recent_events(project_id, limit=10),
    }


def cmd_status(args: argparse.Namespace) -> int:
    if args.project:
        pids = [args.project]
    else:
        pids = [p.get("id") for p in config.list_projects() if p.get("id")]
    snaps = [_snapshot(p) for p in pids]
    if args.json:
        _out(snaps if not args.project else snaps[0])
        return RC_OK
    for s in snaps:
        print(f"== {s['project_id']}  ({s['db']})")
        print(f"  tasks: {len(s['tasks'])}")
        for t in s["tasks"]:
            print(f"    [{t['status']:<9}] {t['task_id']} e{t['epoch']} tier={t['tier']} seat={t['assigned_seat'] or '-'}"
                  f"  {t['title']}")
        print(f"  active runs: {len(s['active_runs'])}")
        for r in s["active_runs"]:
            print(f"    {r['run_id']} seat={r['seat_id']} model={r['model']} status={r['status']}")
        print(f"  leases: {len(s['leases'])}")
        for lz in s["leases"]:
            flag = " (EXPIRED)" if lz["expired"] else (" (PID DEAD)" if lz["holder_pid_dead"] else "")
            print(f"    {lz['resource_id']}#{lz['slot']} run={lz['holder_run_id']} seat={lz['holder_seat']}"
                  f" pid={lz['holder_pid']}{flag}")
        print(f"  file locks: {len(s['file_locks'])}")
        for fl in s["file_locks"]:
            print(f"    {fl['file_path']}  task={fl['holder_task_id']} seat={fl['holder_seat']}")
        print(f"  recent events: {len(s['recent_events'])}")
        for e in s["recent_events"][-5:]:
            print(f"    {e.get('iso_time')} {e.get('type')} task={e.get('task_id') or '-'}")
    return RC_OK


# ---------------------------------------------------------------------- task / run
def cmd_task(args: argparse.Namespace) -> int:
    st = store.Store(_project(args))
    if args.action == "upsert":
        if not args.id:
            print("--id is required", file=sys.stderr)
            return RC_BAD
        meta = json.loads(args.meta) if args.meta else None
        t = st.upsert_task(args.id, title=args.title, tier=args.tier, status=args.status, worktree=args.worktree,
                           branch=args.branch, repo=args.repo, assigned_seat=args.seat, pr_number=args.pr,
                           scope_sha=args.scope_sha, meta=meta, bump_epoch=args.bump_epoch,
                           expected_epoch=args.epoch)
        _out(t)
        return RC_OK
    if args.action == "get":
        t = st.get_task(args.id or "")
        if t is None:
            print(f"task not found: {args.id}", file=sys.stderr)
            return RC_BAD
        _out(t)
        return RC_OK
    tasks = st.list_tasks(args.status)
    if args.json:
        _out(tasks)
    else:
        for t in tasks:
            print(f"[{t['status']:<9}] {t['task_id']} e{t['epoch']} tier={t['tier']} seat={t['assigned_seat'] or '-'}"
                  f"  {t['title']}")
    return RC_OK


def cmd_run(args: argparse.Namespace) -> int:
    st = store.Store(_project(args))
    if args.action == "start":
        task = st.get_task(args.task_id or "")
        if task is None:
            print(f"task not found: {args.task_id}", file=sys.stderr)
            return RC_BAD
        epoch = args.epoch if args.epoch is not None else task["epoch"]
        _out(st.start_run(task["task_id"], epoch, args.seat or "", args.host or "", args.model or "", args.pid))
        return RC_OK
    if args.action == "heartbeat":
        if not args.run_id or args.epoch is None:
            print("--run-id and --epoch are required", file=sys.stderr)
            return RC_BAD
        _out(st.update_run_heartbeat(args.run_id, args.epoch, args.status))
        return RC_OK
    _out(st.list_runs(args.task_id, active_only=args.active))
    return RC_OK


# ---------------------------------------------------------------------- lease / lock
def cmd_lease(args: argparse.Namespace) -> int:
    if args.action == "list":
        _out(store.list_leases(_project(args), args.resource))
        return RC_OK
    st = store.Store(_project(args))
    if not args.resource or not args.run_id:
        print("--resource and --run-id are required", file=sys.stderr)
        return RC_BAD
    if args.action == "acquire":
        res = st.acquire_lease(args.resource, args.run_id, args.pid, args.seat or "", args.capacity, args.ttl,
                               epoch=args.epoch)
        _out(res)
        return RC_OK if res["acquired"] else RC_REFUSED
    res = st.release_lease(args.resource, args.run_id)
    _out(res)
    return RC_OK


def cmd_lock(args: argparse.Namespace) -> int:
    st = store.Store(_project(args))
    if args.action == "list":
        _out(st.list_file_locks())
        return RC_OK
    files: List[str] = args.file or []
    if not files:
        print("--file is required", file=sys.stderr)
        return RC_BAD
    if args.action == "acquire" and (not args.task_id or not args.seat):
        print("--task-id and --seat are required for acquire", file=sys.stderr)
        return RC_BAD
    results, rc = [], RC_OK
    for f in files:
        if args.action == "acquire":
            r = st.acquire_file_lock(f, args.task_id, args.seat, epoch=args.epoch)
            ok = r["acquired"]
        elif args.action == "release":
            r = st.release_file_lock(f, args.task_id, args.seat, epoch=args.epoch)
            ok = r["released"] or r.get("reason") == "not_locked"
        else:
            if args.epoch is not None and args.task_id:
                st.assert_current_epoch(args.task_id, args.epoch)
            r = st.check_file_lock(f)
            ok = (not r["locked"]) or (
                args.task_id is not None and args.seat is not None
                and (r["holder_task_id"], r["holder_seat"]) == (args.task_id, args.seat)
            )
        results.append(r)
        if not ok:
            rc = RC_REFUSED
    _out(results[0] if len(results) == 1 else results)
    return rc


# ---------------------------------------------------------------------- events / seats
def cmd_event(args: argparse.Namespace) -> int:
    p = _project(args)
    if args.action == "emit":
        if not args.type:
            print("--type is required", file=sys.stderr)
            return RC_BAD
        payload = json.loads(args.payload) if args.payload else {}
        ev = events.emit_event(p, args.type, payload, args.task_id or "", args.seat_id or "", args.dedupe_id)
        if args.type in ("worker.done", "worker.blocked") and args.task_id:
            try:
                st = store.Store(p)
                raw_ep = payload.get("epoch")
                ep = int(raw_ep) if isinstance(raw_ep, (int, str)) and str(raw_ep).isdigit() else None
                run_st = "done" if args.type == "worker.done" else "failed"
                st.finish_open_runs(args.task_id, seat_id=args.seat_id or "", status=run_st, epoch=ep)
                task = st.get_task(args.task_id)
                if task and str(task.get("status") or "").lower() in {"running", "working", "active", "in_progress", "pending"}:
                    if args.type == "worker.done":
                        sha = str(payload.get("scope_sha") or "").strip() or None
                        st.upsert_task(args.task_id, status="waiting_review", scope_sha=sha, meta={"phase": "waiting_review"})
                    else:
                        reason = str(payload.get("reason") or payload.get("error") or "写席报告阻塞")
                        st.upsert_task(args.task_id, status="blocked", meta={"phase": "blocked", "blocker": reason})
            except Exception:
                pass
        if (
            args.type in ("worker.done", "worker.blocked")
            and (args.seat_id or "") != "controller"
            and os.environ.get("AGENT_OPS_DISABLE_WORKER_WAKE") != "1"
        ):
            try:
                if any(s.get("seat_id") == "controller" for s in seats.list_seats(p)):
                    wake_msg = (
                        f"[{args.type}] seat={args.seat_id or '?'} task={args.task_id or '?'} "
                        f"dedupe={args.dedupe_id or '-'} scope_sha={str(payload.get('scope_sha') or '')[:12]} "
                        f"report={payload.get('report') or ''}。"
                        "请立即核验交付并按自动收口链路推进下一步（异构 Codex 复审 → 同步基线/提交推送 → 约审通知）。"
                    )
                    state_dir = config.STATE_ROOT / p
                    pr_watch._queue_controller_notice(state_dir, ev.get("iso_time") or "", wake_msg)
                    pr_watch._flush_pending_controller_notices(p, state_dir)
            except Exception:
                pass
        _out(ev)
    elif args.action == "poll":
        _out(events.poll_events(p, args.consumer, args.limit, advance_cursor=not args.peek))
    else:
        _out(events.recent_events(p, args.limit))
    return RC_OK


def cmd_seat(args: argparse.Namespace) -> int:
    if args.action == "classify":
        text = sys.stdin.read() if args.text in (None, "-") else args.text
        state = seats.classify_screen(text)
        _out({"state": state} if args.json else state, as_json=args.json)
        return RC_OK
    if args.action in ("route", "spawn", "send", "rotate"):
        paths = [args.task_config]
        if args.task_id:
            if os.path.basename(args.task_id) != args.task_id or args.task_id in (".", ".."):
                raise ValueError("无效任务 ID")
            try:
                sot = config.load_project_config(_project(args)).get("sot_dir")
            except (FileNotFoundError, ValueError, OSError):
                sot = None
            if sot:
                policy = os.path.join(sot, args.task_id, "dispatch-policy.json")
                if os.path.isfile(policy):
                    paths.append(policy)
        limits = config.task_limits(*paths, providers=args.exclude_provider or (), models=args.exclude_model or ())
    if args.action == "route":
        if getattr(args, "pair", False) or getattr(args, "repo", "") or getattr(args, "task_kind", ""):
            try:
                policy = config.load_project_config(_project(args)).get("review", {})
            except (FileNotFoundError, ValueError, OSError):
                policy = {}
            exhausted = config.exhausted_review_providers(policy)
            if policy.get("same_family_on_quota") is True and args.codex_quota == 0:
                exhausted.add("codex")
            limits["review_policy"] = dict(policy, exhausted=exhausted)
            pair = seats.select_execution_pair(
                role=args.role,
                tier=args.tier,
                repo=getattr(args, "repo", "") or "",
                task_kind=getattr(args, "task_kind", "") or "",
                shard_index=args.shard,
                limits=limits,
                codex_quota_pct=getattr(args, "codex_quota", None),
            )
            if pair["spawn_preset"] == "writer" and pair["author_family"] == "codex" and not pair["heterogeneous"]:
                pair["spawn_preset"] = "codex-state" if pair["tier"] == "L" else "codex-backend"
            if exhausted and pair["spawn_preset"]:
                preview = seats.spawn_orca_seat(
                    "quota-check", _project(args), preset=pair["spawn_preset"], tier=pair["tier"],
                    shard_index=args.shard, limits=limits, dry_run=True)
                if preview.get("model") != pair["executor"]["model"]:
                    raise ValueError("断额后原角色预设无法安全启动所选模型，未派发")
            _out(pair)
        else:
            pick = seats.select_model_for_task(args.role, args.tier, args.shard)
            if not config.model_allowed(pick["model"], limits):
                raise ValueError("任务禁用所选模型")
            _out(pick)
        return RC_OK
    if args.action == "list":
        _out(seats.list_seats(args.project))
        return RC_OK
    if args.action == "register":
        if not (args.seat and args.mode and args.handle):
            print("--seat, --mode and --handle are required", file=sys.stderr)
            return RC_BAD
        _out(seats.register_seat(args.seat, args.mode, args.handle, args.title or "", args.project))
        return RC_OK
    if args.action == "spawn":
        if args.retry_launch is not None and not args.retry_launch.strip():
            raise ValueError("--retry-launch requires a non-empty operation ID")
        seat_id = args.seat or args.preset or "design"
        res = seats.spawn_orca_seat(
            seat_id=seat_id,
            project_id=args.project,
            preset=args.preset or "design",
            title=args.title or "",
            model=args.model or "",
            effort=args.effort or "",
            prompt=args.text or "",
            workdir=args.workdir or "",
            pr_url=getattr(args, "pr_url", "") or "",
            focus=bool(args.focus),
            dry_run=bool(args.dry_run),
            skip_permissions=not bool(args.no_skip_permissions),
            driver=args.driver,
            retry_launch=args.retry_launch or "",
            limits=limits,
            tier=getattr(args, "tier", "") or "",
            shard_index=int(getattr(args, "shard", 0) or 0),
            task_id=getattr(args, "task_id", "") or "",
            epoch=getattr(args, "epoch", None),
        )
        if res.get("spawned") and not args.dry_run and getattr(args, "task_id", ""):
            try:
                st = store.Store(_project(args))
                task = st.get_task(args.task_id)
                if task and str(task.get("status") or "").lower() not in store.TERMINAL_RUN_STATUSES | {"archived"}:
                    st.upsert_task(args.task_id, status="running", assigned_seat=seat_id, meta={"phase": "writing"})
                    try:
                        st.start_run(
                            args.task_id,
                            int(task["epoch"]),
                            seat_id=seat_id,
                            host=str(res.get("provider") or ""),
                            model=str(res.get("model") or ""),
                        )
                    except (store.EpochConflictError, store.StaleEpochError, store.TaskNotFoundError):
                        pass
            except Exception:
                pass
        _out(res)
        return RC_OK if (res.get("spawned") or res.get("dry_run")) else RC_REFUSED
    if args.action == "ps":
        _out(seats.orca_worktree_ps(limit=int(getattr(args, "limit", 30) or 30), since=getattr(args, "since", "") or ""))
        return RC_OK
    if args.action == "gc":
        res = seats.gc_project_seats(
            project_id=_project(args),
            apply=bool(getattr(args, "apply", False)),
            min_age_sec=float(getattr(args, "min_age_sec", 1800.0)),
        )
        _out(res)
        return RC_OK if res.get("ok") else RC_REFUSED
    if args.action == "link":
        urls = list(getattr(args, "url", None) or [])
        wt = getattr(args, "worktree", "") or ""
        res = seats.attach_worktree_reference(wt, urls)
        _out(res)
        return RC_OK if res.get("ok") else RC_BAD
    if args.action == "search":
        res = seats.search_orca_sessions(
            args.text or "",
            agent=getattr(args, "agent", "") or "",
            limit=int(getattr(args, "limit", 30) or 10),
        )
        _out(res)
        return RC_OK if res.get("ok") else RC_BAD
    if args.action == "wait":
        if not args.seat:
            print("--seat is required for wait", file=sys.stderr)
            return RC_BAD
        res = seats.wait_seat_idle(
            args.seat,
            project_id=args.project,
            wait_for=getattr(args, "wait_for", "tui-idle") or "tui-idle",
            timeout_sec=float(getattr(args, "timeout", 120.0) or 120.0),
        )
        _out(res)
        return RC_OK if res.get("ok") else RC_REFUSED
    if args.action == "rotate":
        if not args.seat:
            print("--seat is required for rotate", file=sys.stderr)
            return RC_BAD
        res = seats.rotate_orca_seat(
            seat_id=args.seat,
            project_id=args.project,
            model=args.model, effort=args.effort,
            handoff_doc=args.text or "",
            close_old=not bool(getattr(args, "keep_old", False)),
            focus=bool(args.focus),
            dry_run=bool(args.dry_run),
            fallback_quota=bool(getattr(args, "fallback_quota", False)),
            limits=limits,
        )
        _out(res)
        return RC_OK if (res.get("spawned") or res.get("dry_run")) else RC_REFUSED
    if args.action == "auto-rotate":
        res = seats.auto_rotate_patrol(
            project_id=args.project,
            seat_filter=args.seat,
            handle_filter=args.handle,
            wait_sec=float(getattr(args, "wait_sec", 0.0) or 0.0),
            include_controller=bool(args.force),
            dry_run=bool(args.dry_run),
        )
        _out(res)
        return RC_OK
    if args.action == "check":
        res = seats.check_seat_mail(limit=getattr(args, "limit", 20))
        _out(res)
        return RC_OK if res["ok"] else RC_REFUSED
    if args.action == "reply":
        if not args.id or bool(args.text) == bool(args.body_file):
            raise ValueError("reply requires --id and exactly one of --text or --body-file")
        res = seats.reply_seat_mail(args.id, args.text or "", body_file=args.body_file)
        _out(res)
        return RC_OK if res["ok"] else RC_REFUSED
    if not args.seat:
        print("--seat is required", file=sys.stderr)
        return RC_BAD
    if args.action == "probe":
        _out(seats.probe_seat(args.seat, args.project))
        return RC_OK
    if args.action == "read":
        seat = seats.resolve_seat(args.seat, args.project)
        limit = getattr(args, "limit", 20)
        if not 1 <= limit <= 100:
            raise ValueError("--limit must be between 1 and 100")
        sid = seats.resolve_orca_session_id(seat) if seat["mode"] == "orca" else ""
        transcript = seats.read_orca_agent(sid, limit) if sid else None
        if transcript is not None:
            _out({"source": "orca_agent", "orca_session_id": sid, "transcript": transcript})
            return RC_OK
        screen, error = seats.read_screen(seat, lines=limit)
        _out({"source": "screen", "screen": screen, "error": error})
        return RC_OK if screen is not None else RC_REFUSED
    if args.action == "send":
        if args.text is not None and args.body_file is not None:
            raise ValueError("send accepts at most one of --text or --body-file")
        res = seats.send_to_seat(args.seat, args.text or "", require_ready=not args.force,
                                 project_id=args.project, limits=limits, transport=args.transport,
                                 subject=args.subject, retry_request=args.retry_request,
                                 interrupt=args.interrupt, body_file=args.body_file)
        if res.get("sent") and getattr(args, "task_id", "") and args.seat:
            try:
                st = store.Store(_project(args))
                task = st.get_task(args.task_id)
                if task and str(task.get("status") or "").lower() not in store.TERMINAL_RUN_STATUSES | {"archived"}:
                    st.upsert_task(args.task_id, status="running", assigned_seat=args.seat, meta={"phase": "fixing"})
            except Exception:
                pass
        _out(res)
        return RC_OK if res["sent"] else RC_REFUSED
    print(f"unknown seat action {args.action}", file=sys.stderr)
    return RC_BAD


def cmd_pr(args: argparse.Namespace) -> int:
    proj = _project(args)
    if args.action == "scout-list":
        items = pr_watch.scout_watchlist_get(proj)
        _out({"project": proj, "count": len(items), "prs": items})
        return RC_OK
    if args.action == "scout-check":
        res = pr_watch.scout_check(
            proj,
            seed=bool(getattr(args, "seed", False)),
            notify_controller=bool(getattr(args, "notify_controller", False)),
        )
        _out(res)
        if getattr(args, "seed", False):
            return RC_OK
        return RC_OK if res.get("changed") else RC_REFUSED
    if args.action == "bug-check":
        bug_repo = getattr(args, "repo", "") or pr_watch.DEFAULT_BUG_REPO
        if not bug_repo:
            print("bug-check requires --repo (or AGENT_OPS_ISSUE_REPO)", file=sys.stderr)
            return RC_BAD
        res = pr_watch.bug_check(
            proj,
            repo=bug_repo,
            assignee=getattr(args, "assignee", "") or "@me",
            limit=int(getattr(args, "limit", 20) or 20),
            max_items=int(getattr(args, "max_items", 5) or 5),
            seed=bool(getattr(args, "seed", False)),
        )
        _out(res)
        if getattr(args, "seed", False):
            return RC_OK
        return RC_OK if res.get("changed") else RC_REFUSED
    if not args.repo or args.pr is None:
        print("--repo and --pr are required", file=sys.stderr)
        return RC_BAD
    if args.action == "scout-add":
        res = pr_watch.scout_watchlist_add(
            proj, args.repo, args.pr,
            label=getattr(args, "label", "") or "",
            task_id=args.task_id or "",
        )
        _out(res)
        return RC_OK
    if args.action == "scout-rm":
        res = pr_watch.scout_watchlist_remove(proj, args.repo, args.pr)
        _out(res)
        return RC_OK
    if args.action == "probe":
        snap = pr_watch.probe_pr(args.repo, args.pr, expected_head=args.head or "")
        if snap is None:
            _out({"status": "ERROR", "reason": "gh probe failed"})
            return RC_BAD
        _out(snap)
        return RC_OK
    if args.action == "watch-orca":
        if not getattr(args, "bot", ""):
            print("--bot is required for watch-orca", file=sys.stderr)
            return RC_BAD
        res = pr_watch.watch_pr_orca(
            repo=args.repo,
            pr_number=args.pr,
            bot=args.bot,
            duration=getattr(args, "duration", "2h") or "2h",
            agent=getattr(args, "agent", "codex") or "codex",
            model=getattr(args, "model", "gpt-6-luna") or "gpt-6-luna",
            effort=getattr(args, "effort", "low") or "low",
            results_to=getattr(args, "results_to", "chat") or "chat",
            prompt=getattr(args, "prompt", "") or "",
            dry_run=bool(getattr(args, "dry_run", False)),
        )
        _out(res)
        return RC_OK if res.get("ok") else RC_BAD
    if args.action == "watch":
        res = pr_watch.watch_pr(
            project_id=proj,
            repo=args.repo,
            pr_number=args.pr,
            expected_head=args.head or "",
            task_id=args.task_id,
            seat_id=args.seat or "pr-watcher",
            wait_checks=not args.no_wait_checks,
            wait_coderabbit=bool(args.wait_coderabbit),
            interval_sec=float(args.interval),
            timeout_sec=float(args.timeout),
            once=bool(args.once),
        )
        notify_bot = getattr(args, "notify_bot", "") or ""
        if notify_bot and res.get("status") in ("SETTLED", "CLOSED_OR_MERGED", "HEAD_CHANGED"):
            snap = res.get("snapshot") or {}
            checks = snap.get("checks") or {}
            subject = f"PR #{args.pr} {res.get('status')} ({args.repo})"
            body = (
                f"只读即时盯盘回执（严禁改代码/commit/push/merge）：{args.repo}#{args.pr}\n"
                f"- status: {res.get('status')} | state: {snap.get('state')} | head: {(snap.get('head_sha') or '')[:9]}\n"
                f"- checks: all_green={checks.get('all_green')} failed={[c.get('name') for c in (checks.get('failed') or [])]}\n"
                f"- review_decision: {snap.get('review_decision')} | merge_state: {snap.get('merge_state')}\n"
                f"请用只读 `gh` 核查最新状态并向用户汇报精确下一步。"
            )
            res["bot_notify"] = pr_watch.notify_bot_orca(notify_bot, subject, body)
        _out(res)
        return RC_OK if res.get("status") in ("SETTLED", "CLOSED_OR_MERGED", "HEAD_CHANGED", "ONCE_PENDING") else RC_REFUSED
    return RC_BAD


def cmd_health(args: argparse.Namespace) -> int:
    proj = _project(args)
    ws = getattr(args, "workspace", "") or ""
    sot = getattr(args, "sot_dir", "") or ""
    if args.action == "worktrees":
        items = supervisor.find_reclaimable_worktrees(proj, workspace_root=ws, sot_dir=sot, include_size=True)
        _out({"project": proj, "count": len(items), "reclaimable_worktrees": items})
        return RC_OK
    if args.action == "clean":
        res = supervisor.clean_reclaimable_worktrees(
            proj,
            workspace_root=ws,
            sot_dir=sot,
            apply=bool(getattr(args, "apply", False)),
            release_dead_leases=bool(getattr(args, "release_dead_leases", False)),
        )
        _out(res)
        return RC_OK if res.get("ok") else RC_REFUSED
    if args.action == "check":
        res = supervisor.health_check_precheck(
            proj,
            seed=bool(getattr(args, "seed", False)),
            force=bool(getattr(args, "force", False)),
            workspace_root=ws,
            sot_dir=sot,
            disk_threshold_pct=float(getattr(args, "disk_threshold", 80.0)),
            stale_lease_sec=float(getattr(args, "stale_lease_sec", 1800.0)),
            stale_run_sec=float(getattr(args, "stale_run_sec", 2700.0)),
            check_serve=not bool(getattr(args, "no_serve_check", False)),
        )
        if not getattr(args, "seed", False) and not getattr(args, "no_seat_gc", False):
            try:
                gc_res = seats.gc_project_seats(proj, apply=True)
                res["seat_gc"] = {
                    "ok": gc_res.get("ok"),
                    "removed_count": gc_res.get("removed_count", 0),
                    "pruned_registry_count": gc_res.get("pruned_registry_count", 0),
                }
            except Exception as exc:
                res["seat_gc"] = {"ok": False, "error": str(exc)}
        _out(res)
        if getattr(args, "seed", False):
            return RC_OK
        return RC_OK if res.get("changed") else RC_REFUSED
    return RC_BAD


# ---------------------------------------------------------------------- parser
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="ops", description="agent-ops control plane CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("status", help="ledger snapshot")
    s.add_argument("--project")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_status)

    t = sub.add_parser("task", help="task ledger")
    t.add_argument("action", choices=["upsert", "list", "get"])
    t.add_argument("--project")
    t.add_argument("--id")
    t.add_argument("--title")
    t.add_argument("--tier", choices=["S", "M", "L", "s", "m", "l"])
    t.add_argument("--status")
    t.add_argument("--worktree")
    t.add_argument("--branch")
    t.add_argument("--repo")
    t.add_argument("--seat")
    t.add_argument("--pr", type=int)
    t.add_argument("--scope-sha", dest="scope_sha")
    t.add_argument("--meta", help="JSON object merged into meta")
    t.add_argument("--bump-epoch", action="store_true")
    t.add_argument("--epoch", type=int, help="expected current epoch (StaleEpochError if mismatched)")
    t.add_argument("--json", action="store_true")
    t.set_defaults(func=cmd_task)

    r = sub.add_parser("run", help="runs with epoch fencing")
    r.add_argument("action", choices=["start", "heartbeat", "list"])
    r.add_argument("--project")
    r.add_argument("--task-id", dest="task_id")
    r.add_argument("--run-id", dest="run_id")
    r.add_argument("--epoch", type=int)
    r.add_argument("--seat")
    r.add_argument("--host")
    r.add_argument("--model")
    r.add_argument("--pid", type=int)
    r.add_argument("--status")
    r.add_argument("--active", action="store_true")
    r.set_defaults(func=cmd_run)

    lz = sub.add_parser("lease", help="slot-based resource leases")
    lz.add_argument("action", choices=["acquire", "release", "list"])
    lz.add_argument("--project")
    lz.add_argument("--resource")
    lz.add_argument("--run-id", dest="run_id")
    lz.add_argument("--pid", type=int, help="long-lived holder pid (dead pid => slot reclaimed); omit = TTL only")
    lz.add_argument("--seat")
    lz.add_argument("--capacity", type=int)
    lz.add_argument("--ttl", type=int)
    lz.add_argument("--epoch", type=int, help="expected current epoch of the holder run's task")
    lz.set_defaults(func=cmd_lease)

    lk = sub.add_parser("lock", help="shared-file writer locks")
    lk.add_argument("action", choices=["acquire", "release", "check", "list"])
    lk.add_argument("--project")
    lk.add_argument("--file", action="append", help="repeatable")
    lk.add_argument("--task-id", dest="task_id")
    lk.add_argument("--seat")
    lk.add_argument("--epoch", type=int, help="if given, refuse (rc=2) when not the task's current epoch")
    lk.set_defaults(func=cmd_lock)

    e = sub.add_parser("event", help="events.jsonl stream")
    e.add_argument("action", choices=["emit", "poll", "tail"])
    e.add_argument("--project")
    e.add_argument("--type")
    e.add_argument("--payload", help="JSON object")
    e.add_argument("--task-id", dest="task_id")
    e.add_argument("--seat-id", "--seat", dest="seat_id")
    e.add_argument("--dedupe-id", dest="dedupe_id")
    e.add_argument("--consumer", default="controller")
    e.add_argument("--limit", type=int, default=50)
    e.add_argument("--peek", action="store_true", help="poll without advancing the cursor")
    e.set_defaults(func=cmd_event)

    st = sub.add_parser("seat", help="seat drivers / screen classifier / model routing / Orca sidebar spawner")
    st.add_argument("action", choices=["classify", "route", "list", "register", "probe", "read", "send", "check", "reply",
                                       "spawn", "rotate", "auto-rotate", "wait", "ps", "gc", "link", "search"])
    st.add_argument("--project")
    st.add_argument("--text", help="screen text (classify; '-' = stdin), message (send), prompt (spawn), handoff doc (rotate), or query (search)")
    st.add_argument("--json", action="store_true")
    st.add_argument("--role", default="writer")
    st.add_argument("--tier", default="L")
    st.add_argument("--shard", type=int, default=0)
    st.add_argument("--repo", default="", help="target repo for smart Codex/AGY routing")
    st.add_argument("--task-kind", dest="task_kind", default="", help="task kind (research|triage|audit|backend|state_machine|concurrency|r2_escalation|ble_sync|contract_test|mutation_test|plan_redteam)")
    st.add_argument("--pair", action="store_true", help="return full bidirectional heterogeneous executor+reviewer pair")
    st.add_argument("--exclude-provider", dest="exclude_provider", action="append", help="exclude provider(s) from routing")
    st.add_argument("--codex-quota", dest="codex_quota", type=float, default=None, help="override known Codex remaining quota pct")
    st.add_argument("--seat")
    st.add_argument("--id", help="message id for reply")
    st.add_argument("--body-file", help="UTF-8 message file for send or reply")
    st.add_argument("--transport", choices=["auto", "orchestration", "pty"], default="auto")
    st.add_argument("--subject", default="")
    st.add_argument("--retry-request", default="")
    st.add_argument("--interrupt", action="store_true")
    st.add_argument("--driver", choices=["shell", "launch"], default="shell", help="seat spawn driver")
    st.add_argument("--retry-launch", metavar="opId", help="replay the same native launch using its operation ID")
    st.add_argument("--preset", choices=["design", "ops", "pm", "writer", "writer-orch", "codex-research", "codex-state", "codex-backend", "codex-test"], default="design",
                    help="specialist role preset for 'seat spawn'")
    st.add_argument("--model", help="override model for spawn or controller rotation")
    st.add_argument("--effort", help="override effort for spawn or controller rotation")
    st.add_argument("--workdir", help="override working directory for 'seat spawn'")
    st.add_argument("--pr-url", dest="pr_url", default="", help="auto-attach GitHub PR/Issue URL to spawned Orca worktree")
    st.add_argument("--worktree", default="", help="Orca worktree selector for 'seat link'")
    st.add_argument("--url", action="append", help="PR/Issue URL(s) for 'seat link'")
    st.add_argument("--wait-for", dest="wait_for", choices=["tui-idle", "exit"], default="tui-idle")
    st.add_argument("--timeout", type=float, default=120.0, help="timeout seconds for 'seat wait'")
    st.add_argument("--since", default="", help="time filter for 'seat ps' (e.g. 24h, 7d)")
    st.add_argument("--limit", type=int, default=argparse.SUPPRESS, help="rows for ps/search (30), read (20, max 100) or check (20)")
    st.add_argument("--agent", default="", help="filter agent for 'seat search' (antigravity|codex|claude)")
    st.add_argument("--focus", action="store_true", help="focus the spawned/rotated Orca sidebar seat")
    st.add_argument("--keep-old", action="store_true", help="do not close old terminal tab on rotate")
    st.add_argument("--fallback-quota", action="store_true", help="rotate design seat onto Gemini fallback model when Opus quota is exhausted")
    st.add_argument("--wait-sec", dest="wait_sec", type=float, default=0.0, help="initial sleep before auto-rotate probe")
    st.add_argument("--retry-sec", dest="retry_sec", type=float, default=0.0, help="legacy argument, patrol now probes once")
    st.add_argument("--task-id", default="", help="optional task id metadata")
    st.add_argument("--epoch", type=int, default=None, help="optional task epoch metadata")
    st.add_argument("--task-config", default="", help="optional task dispatch-policy path (compat)")
    st.add_argument("--exclude-model", action="append", help="optional model exclusion (compat)")
    st.add_argument("--dry-run", action="store_true", help="print spawn/rotate plan without calling Orca")
    st.add_argument("--apply", action="store_true", help="apply seat gc removals (default dry-run preview)")
    st.add_argument("--min-age-sec", dest="min_age_sec", type=float, default=1800.0, help="min idle age seconds for 'seat gc'")
    st.add_argument("--no-skip-permissions", action="store_true",
                    help="keep Codex sandbox (workspace network per project preset) or AGY permission checks")
    st.add_argument("--mode", choices=list(seats.MODES))
    st.add_argument("--handle")
    st.add_argument("--title")
    st.add_argument("--force", action="store_true", help="send without READY_FOR_INPUT check")
    st.set_defaults(func=cmd_seat)

    prp = sub.add_parser("pr", help="PR auto-watcher & zero-token GitHub scout")
    prp.add_argument("action", choices=["probe", "watch", "watch-orca", "scout-add", "scout-rm", "scout-list", "scout-check", "bug-check"])
    prp.add_argument("--project")
    prp.add_argument("--repo", default="", help="owner/repo, e.g. your-org/your-repo")
    prp.add_argument("--assignee", default="@me", help="issue assignee filter for 'pr bug-check' (default: @me)")
    prp.add_argument("--limit", type=int, default=20, help="max open issues fetched by 'pr bug-check'")
    prp.add_argument("--max-items", dest="max_items", type=int, default=5, help="max changed issues emitted per 'pr bug-check' run")
    prp.add_argument("--pr", type=int, default=None, help="PR number")
    prp.add_argument("--label", default="", help="short display label for 'pr scout-add'")
    prp.add_argument("--seed", action="store_true", help="seed baseline snapshot without firing delta for 'pr scout-check'")
    prp.add_argument("--notify-controller", dest="notify_controller", action="store_true", help="deterministically push scout delta alert to controller seat (with busy-queue retry)")
    prp.add_argument("--head", default="", help="expected head SHA (prefix or 40-hex)")
    prp.add_argument("--task-id", dest="task_id")
    prp.add_argument("--seat", default="pr-watcher")
    prp.add_argument("--bot", default="", help="Orca bot name for 'pr watch-orca'")
    prp.add_argument("--notify-bot", dest="notify_bot", default="", help="wake Orca bot via orchestration send when 'pr watch' settles")
    prp.add_argument("--results-to", dest="results_to", default="chat", help="results target for 'pr watch-orca' (default chat)")
    prp.add_argument("--for", dest="duration", default="2h", help="deadline window for 'pr watch-orca' (e.g. 45m, 2h)")
    prp.add_argument("--agent", default="codex", help="agent for 'pr watch-orca' (default codex)")
    prp.add_argument("--model", default="gpt-6-luna", help="model for 'pr watch-orca' (default gpt-6-luna)")
    prp.add_argument("--effort", default="low", help="reasoning effort for 'pr watch-orca' (default low)")
    prp.add_argument("--prompt", default="", help="override prompt for 'pr watch-orca'")
    prp.add_argument("--dry-run", action="store_true", help="print command without registering watch-pr")
    prp.add_argument("--wait-coderabbit", dest="wait_coderabbit", action="store_true", help="wait until CodeRabbit settles on head")
    prp.add_argument("--no-wait-checks", dest="no_wait_checks", action="store_true", help="do not wait for all GitHub checks to settle")
    prp.add_argument("--interval", type=float, default=30.0, help="poll interval seconds (default 30)")
    prp.add_argument("--timeout", type=float, default=1800.0, help="max watch duration seconds (default 1800)")
    prp.add_argument("--once", action="store_true", help="single poll & event emission then exit")
    prp.set_defaults(func=cmd_pr)

    hl = sub.add_parser("health", help="supervisor health precheck & safe disk/worktree cleanup")
    hl.add_argument("action", choices=["check", "worktrees", "clean"])
    hl.add_argument("--project")
    hl.add_argument("--workspace", default="", help="workspace root for disk/worktree checks (defaults to project.json root)")
    hl.add_argument("--sot-dir", dest="sot_dir", default="", help="task SOT directory (defaults to project.json sot_dir or <workspace>/tasks)")
    hl.add_argument("--disk-threshold", dest="disk_threshold", type=float, default=80.0)
    hl.add_argument("--stale-lease-sec", dest="stale_lease_sec", type=float, default=1800.0)
    hl.add_argument("--stale-run-sec", dest="stale_run_sec", type=float, default=2700.0)
    hl.add_argument("--no-serve-check", dest="no_serve_check", action="store_true")
    hl.add_argument("--no-seat-gc", dest="no_seat_gc", action="store_true")
    hl.add_argument("--seed", action="store_true", help="seed baseline without waking supervisor bot")
    hl.add_argument("--force", action="store_true", help="report all current alerts even if previously seen")
    hl.add_argument("--apply", action="store_true", help="actually remove eligible clean linked worktrees (default dry-run preview)")
    hl.add_argument("--release-dead-leases", dest="release_dead_leases", action="store_true", help="also release dead-PID or expired resource leases in 'health clean'")
    hl.set_defaults(func=cmd_health)
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except store.StaleEpochError as e:
        print(f"STALE_EPOCH: {e}", file=sys.stderr)
        return RC_STALE
    except (LookupError, ValueError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return RC_BAD


if __name__ == "__main__":
    sys.exit(main())
