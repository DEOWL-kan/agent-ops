"""Read-only budget check for a Codex controller seat. Argument = next phase tokens."""
import json
import os
import sys
import time
import uuid
from pathlib import Path

import seats


def advise(used, capacity, cold, upcoming, age):
    if not (0 < used <= capacity and 0 < cold <= capacity and upcoming >= 0 and age >= 0):
        raise ValueError("用量、容量或登记时间异常")
    reserve = capacity // 8
    free = max(0, capacity - used - reserve)
    if upcoming <= free:
        action = "保存检查点，继续原窗" if used >= capacity * .60 else "继续原窗"
    elif (age >= 1800 and used - cold >= capacity * .25
          and upcoming <= capacity - cold - reserve):
        action = "先缩小输入，仍装不下才在安全边界考虑换窗"
    else:
        action = "保留原窗，拆小下一阶段或等压缩后复核"
    return dict(used=used, capacity=capacity, reserve=reserve, available=free,
                next_tokens=upcoming, advice=action)


def current(upcoming, project_id=None):
    proj = project_id or os.environ.get("AGENT_OPS_PROJECT") or "default"
    seat = seats.resolve_seat("controller", proj)
    if seat["provider"] != "codex":
        raise ValueError("非 Codex 总控，沿用原宿主的换窗机制")
    if seat["handle"] != os.environ["ORCA_TERMINAL_HANDLE"] or seat["worktree_id"] != os.environ["ORCA_WORKTREE_ID"]:
        raise ValueError("当前终端没有 Codex 总控登记")
    agent = seats._seat_agent(seat)
    if (agent.get("agent", agent.get("agentType")) != "codex" or agent.get("hasLivePty") is False
            or agent["orcaSessionId"] != seat["orca_session_id"]):
        raise ValueError("Orca 活动会话与登记不一致")
    if agent.get("hasLivePty") is not True:
        # Some Orca versions expose only paneKey, without a terminal address, in worktree ps.
        ps = seats.orca_worktree_ps(limit=200, agent_wait=False)
        live = [a for w in ps["worktrees"] if w.get("worktreeId") == seat["worktree_id"]
                for a in w["agents"] if a.get("orcaSessionId") == seat["orca_session_id"]
                and (a.get("address") == seat["handle"] if a.get("address")
                     else agent.get("paneKey") and a.get("paneKey") == agent["paneKey"])]
        if not ps["ok"] or len(live) != 1 or live[0].get("hasLivePty") is not True:
            raise ValueError("无法确认当前终端仍在运行")
    thread = uuid.UUID(os.environ["CODEX_THREAD_ID"])
    home = Path(os.environ.get("CODEX_HOME", Path.home()/".codex"))
    path, = (home/"sessions").glob(f"*/*/*/*{thread}.jsonl")
    first = latest = model = None
    with path.open("rb") as stream:
        for line in stream:
            if b'"type":"turn_context"' in line[:200]:
                model = json.loads(line)["payload"]["model"]
            elif b'"type":"compacted"' in line[:200] or b'"type":"context_compacted"' in line[:200]:
                latest = None
            elif b'"type":"token_count"' in line[:200]:
                info = json.loads(line)["payload"]["info"]
                if info:
                    latest = info
                    first = first or info["last_token_usage"]["total_tokens"]
    if model != seat["model"]:
        raise ValueError("本会话模型与总控登记不一致")
    if not latest:
        raise ValueError("缺少当前上下文的用量事件")
    return advise(latest["last_token_usage"]["total_tokens"], latest["model_context_window"],
                  first, upcoming, time.time() - seat["registered_at"])


if __name__ == "__main__":
    try:
        proj_arg = sys.argv[2] if len(sys.argv) > 2 else None
        print(json.dumps(current(int(sys.argv[1]), project_id=proj_arg), ensure_ascii=False))
    except (LookupError, OSError, ValueError, TypeError) as exc:
        sys.exit(f"水位未知，保持原窗，先核对现场。{exc}")
