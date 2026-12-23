import json
import uuid

import pytest

import codex_window as window


@pytest.mark.parametrize("used,upcoming,age,hint", [
    (135000, 40000, 3600, "继续原窗"),
    (175000, 50000, 3600, "保存检查点"),
    (210000, 30000, 1799, "拆小"),
    (210000, 30000, 1800, "安全边界"),
    (210000, 210000, 3600, "拆小"),
    (210000, 16100, 3600, "保存检查点"),
    (67000, 170000, 3600, "拆小"),
])
def test_budget(used, upcoming, age, hint):
    assert hint in window.advise(used, 258400, 37000, upcoming, age)["advice"]


def test_telemetry_is_scoped_to_current_controller(tmp_path, monkeypatch):
    thread = str(uuid.uuid4())
    seat = dict(handle="t", provider="codex", registered_at=1, worktree_id="w",
                orca_session_id="s", model="gpt-test")
    agent = dict(orcaSessionId="s", agent="codex", paneKey="p")
    ps = dict(orcaSessionId="s", paneKey="p", hasLivePty=True)
    monkeypatch.setattr(window.seats, "orca_worktree_ps", lambda **kwargs: {
        "ok": True, "worktrees": [{"worktreeId": "w", "agents": [ps]}]})
    monkeypatch.setattr(window.seats, "resolve_seat", lambda *_: seat)
    monkeypatch.setattr(window.seats, "_seat_agent", lambda *_: agent)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_THREAD_ID", thread)
    monkeypatch.setenv("ORCA_TERMINAL_HANDLE", "t")
    monkeypatch.setenv("ORCA_WORKTREE_ID", "w")
    path = tmp_path/f"sessions/2026/12/17/rollout-{thread}.jsonl"
    path.parent.mkdir(parents=True)
    count = {"type": "event_msg", "payload": {"type": "token_count", "info": {
        "last_token_usage": {"total_tokens": 22000}, "model_context_window": 128000,
        "total_token_usage": {"total_tokens": 9000000}}}}
    line = json.dumps(count, separators=(",", ":"))+"\n"
    path.write_text('{"type":"turn_context","payload":{"model":"gpt-test"}}\n'+line+'{"type":"compacted"}\n')
    with pytest.raises(ValueError, match="用量"):
        window.current(30000)
    with path.open("a") as out:
        out.write(line)
    assert window.current(30000)["available"] == 90000
    for row, key, value in [(seat, "provider", "agy"), (seat, "handle", "old"),
                            (seat, "model", "other"), (agent, "orcaSessionId", "stale"),
                            (agent, "agent", "antigravity"), (ps, "hasLivePty", False),
                            (ps, "paneKey", "stale"), (ps, "address", "old")]:
        with monkeypatch.context() as m:
            m.setitem(row, key, value)
            with pytest.raises(ValueError):
                window.current(30000)
