"""Opt2 regressions. All terminal actions, reviews and network responses are local fixtures."""
import io
import json
import os
from pathlib import Path
import runpy
import shlex
import subprocess
import sys
import time
from unittest.mock import Mock

import pytest

import config
import guards
import ops
import pr_watch
import review
import seats
import store

APP = "demo-proj"
ASTRA = "gpt-6.3-astra"
NEON = "gemini-4-neon-xhigh"
CARBON = "gemini-4-carbon-high"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_OPS_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_OPS_PROJECT", APP)
    monkeypatch.delenv("AGENT_OPS_TASK_CONFIG", raising=False)
    monkeypatch.setattr(config, "STATE_ROOT", tmp_path)
    monkeypatch.setattr(config, "TELEMETRY_DIR", tmp_path / "telemetry")
    monkeypatch.setattr(guards, "STATE_ROOT", str(tmp_path))
    monkeypatch.setattr(config, "native_remaining", lambda _: None)
    monkeypatch.setattr(seats, "_run_cmd", Mock(side_effect=AssertionError("unexpected terminal call")))
    default_projects = {
        APP: {"id": APP, "root": str(tmp_path), "sot_dir": str(tmp_path),
              "review": {"cross_model_fallback_enabled": True, "same_family_on_quota": True}},
        "other-proj": {"id": "other-proj", "root": str(tmp_path), "sot_dir": str(tmp_path),
                       "review": {"cross_model_fallback_enabled": True, "same_family_on_quota": False}},
    }
    monkeypatch.setattr(config, "load_project_config", lambda pid: default_projects.get(pid, {"id": pid, "root": str(tmp_path), "review": {}}))


@pytest.mark.parametrize("role,executor,effort,reviewer", [
    ("writer", NEON, "xhigh", ASTRA), ("design", ASTRA, "high", CARBON),
    ("backend", ASTRA, "xhigh", CARBON), ("review", ASTRA, "xhigh", CARBON),
])
def test_pair_and_policy_metadata(tmp_path, capsys, role, executor, effort, reviewer):
    policy = tmp_path / "dispatch-policy.json"
    policy.write_text(json.dumps({"notes": "legacy", "constraints": {"exclude_models": ["gpt-6-luna"]}}))
    argv = ["seat", "route", "--project", APP, "--role", role, "--tier", "L", "--pair", "--task-config", str(policy)]
    assert ops.main(argv) == 0
    pair = json.loads(capsys.readouterr().out)
    assert (pair["executor"]["model"], pair["executor"]["effort"]) == (executor, effort)
    assert pair["heterogeneous"] and pair["reviewer"]["model"] == reviewer
    assert ops.main(argv + ["--exclude-provider", "agy", "--exclude-provider", "codex"]) != 0
    assert config.select_worker_model("review", "M")["model"] == "gpt-6.3-astra"
    assert config.select_worker_model("bot", "S")["model"] == "gpt-6-luna"


def test_legacy_bans_survive_send_and_spawn(tmp_path):
    path = tmp_path / "dispatch-policy.json"
    path.write_text('{"notes":"old","constraints":{"exclude_models":["codex:gpt-6.3-*"]}}')
    limits = config.task_limits(path)
    seats.register_seat("s", "orca", "old", project_id=APP, model=ASTRA, constraints=limits)
    assert not seats.send_to_seat("s", "run", False, APP)["sent"]
    with pytest.raises(ValueError):
        seats.spawn_orca_seat("w", APP, preset="codex-backend", limits=limits, dry_run=True)
    path.write_text('{"exclude_providers":"codex"}')
    with pytest.raises(ValueError):
        config.task_limits(path)


def test_design_writer_and_research_boundaries(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "load_project_config", lambda _: {"root": str(tmp_path)})
    def plan(preset):
        return seats.spawn_orca_seat("s", APP, preset=preset, workdir=str(tmp_path / "wt"),
                                     prompt="任务", dry_run=True)["command"]
    assert "--dangerously-bypass-approvals-and-sandbox" in plan("codex-backend")
    assert "任务目录" in plan("codex-backend")
    assert "只读" in plan("design") and "设计目录" in plan("design")
    assert "-s read-only" in plan("codex-research") and "--dangerously-bypass" not in plan("codex-research")


def test_stale_seat_name_reusable_but_live_owner_protected(monkeypatch, tmp_path):
    seats.register_seat("s", "orca", "old", project_id=APP)
    calls = Mock(side_effect=[(0, '{"result":{"terminals":[{"handle":"old"}]}}', ""),
                              (0, '{"result":{"terminals":[]}}', ""),
                              (0, '{"result":{"terminal":{"handle":"new"}}}', "")])
    monkeypatch.setattr(seats, "_run_cmd", calls)
    def spawn():
        return seats.spawn_orca_seat("s", APP, worktree_id="wt", workdir=str(tmp_path))
    assert not spawn()["spawned"] and seats.resolve_seat("s", APP)["handle"] == "old"
    assert spawn()["spawned"] and seats.resolve_seat("s", APP)["handle"] == "new"
    assert calls.call_count == 3


def test_gate_uses_actual_diff_even_with_pack_and_unrelated_old_ledger(tmp_path, monkeypatch, capsys):
    (tmp_path / "review-ledger.md").write_text("历史说明，其他仓库已结束。")
    pack = tmp_path / "pack.md"
    pack.write_text("补充包")
    base = "a" * 40
    monkeypatch.setattr(review, "scope", lambda wt: {"repo": "test", "merge_base": base, "scope_sha": "b" * 64})
    git = Mock(return_value="真实变动")
    monkeypatch.setattr(review, "_git", git)
    argv = ["cmd", "--mode", "gate", "--worktree", str(tmp_path), "--task-dir", str(tmp_path),
            "--gate", "10", "--pack", str(pack), "--dry-run"]
    assert review.main(argv) == 0
    prompt = Path(json.loads(capsys.readouterr().out)["prompt_file"]).read_text()
    assert "真实变动" in prompt and "补充包" in prompt
    assert any(c.args == (str(tmp_path), "diff", base + "...HEAD") for c in git.call_args_list)
    assert review.main(argv + ["--base", "other"]) == 3


def test_quota_fallback_respects_bans_and_calls_no_live_reviewer(tmp_path, monkeypatch, capsys):
    def quota(argv, prompt, log, timeout):
        Path(log).write_text("RESOURCE_EXHAUSTED")
        return 1, False
    def success(argv, prompt, out, log, cwd, timeout):
        Path(out).write_text("结论：PASS")
        return 0, False
    monkeypatch.setattr(review, "run_codex", quota)
    agy = Mock(side_effect=success)
    monkeypatch.setattr(review, "run_agy", agy)
    args = ["cmd", "--mode", "plan", "--worktree", str(tmp_path), "--task-dir", str(tmp_path), "--section", "S"]
    assert review.main(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["fallback_used"] and result["model"] == CARBON and not result["heterogeneous"]
    assert review.main(args + ["--exclude-model", CARBON]) == 3
    monkeypatch.setattr(config, "load_project_config", lambda _: {"review": {"cross_model_fallback_enabled": False}})
    assert review.main(args) == 3
    assert agy.call_count == 1


def test_unmatched_receipt_retries_instead_of_freezing_or_claiming_success(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "load_project_config", lambda _: {"sot_dir": str(tmp_path)})
    issue = {"number": 1, "updatedAt": "v1", "title": "one", "labels": []}
    def check():
        return pr_watch.bug_check(APP, state_dir=tmp_path, runner=lambda *a, **k: (0, json.dumps([issue]), ""))
    delta = Path(check()["delta_path"])
    first = json.loads(delta.read_text())
    path = tmp_path / "codex-triage" / (first["observed_at"][:10] + ".md")
    path.parent.mkdir()
    path.write_text("## #1 title\n")
    event = {"type": "bug.triage_done", "ts": time.time(), "project_id": APP,
             "payload": {"report": str(path), "count": 1, "batch_id": "wrong"}}
    events = tmp_path / "events.jsonl"
    events.write_text(json.dumps(event) + "\n")
    assert check()["status"] == "verify"
    delta.write_text(json.dumps(dict(first, retry_after=0)))
    assert check()["changes"][0]["reason"] == "retry"
    current = json.loads(delta.read_text())
    path.write_text("## #1 title\n")
    event["payload"]["batch_id"] = current["batch_id"]
    event["ts"] = time.time()
    events.write_text('{"type":"bug.triage_done","payload":true}\n' + json.dumps(event) + "\n")
    assert pr_watch.triage_receipt(APP, tmp_path, current) == "delivered"
    assert not check()["changed"]


@pytest.fixture
def controller(tmp_path):
    return seats.register_seat("controller", "orca", "old", project_id=APP, preset="writer", model=NEON,
                               workdir=str(tmp_path), worktree_id="wt", task_id="task", epoch=3)


@pytest.mark.parametrize("tail", ["❯ 新消息", "› 刚刚发出\n› ", "正在回复\nWorking (esc to interrupt)\n› ", "› hello", "1 queued message\n> ", "timer running\n> ", ""])
def test_rotation_refuses_pending_input_or_busy(controller, monkeypatch, tail):
    monkeypatch.setattr(seats, "read_screen", lambda _, **kw: (tail, ""))
    result = seats.rotate_orca_seat("controller", APP)
    assert not result["spawned"] and not result["closed_old_terminal"]
    assert seats.resolve_seat("controller", APP) == controller


def test_input_during_debounce_and_after_flush(controller, tmp_path, monkeypatch):
    monkeypatch.setattr(seats.time, "sleep", lambda _: None)
    state = config.TELEMETRY_DIR / ".auto-rotate-old.json"
    state.write_text(json.dumps({"phase": "flushed_ready_to_rotate", "handle": "old", "ts": time.time() - 30}))
    screen = Mock(side_effect=[("done\n> ", ""), ("new reply\n> ", "")])
    monkeypatch.setattr(seats, "read_screen", screen)
    def patrol():
        return seats.auto_rotate_patrol(APP, handle_filter="old")[0]
    assert patrol()["action"] == "debounce_recheck_not_ready"
    monkeypatch.setattr(guards, "_payload", lambda: {"conversationId": "conv", "lastUserInput": "继续"})
    monkeypatch.setenv("ORCA_TERMINAL_HANDLE", "old")
    monkeypatch.setenv("AGENT_OPS_ADAPTIVE_MODEL", "0")
    guards.cmd_pre_invocation()
    monkeypatch.setattr(seats, "read_screen", lambda seat, **kw: ("done\n> ", ""))
    assert not patrol()["result"]["spawned"]
    assert seats.resolve_seat("controller", APP) == controller
    assert json.loads(state.read_text())["phase"] == "flushed_ready_to_rotate"
    assert not seats.auto_rotate_patrol(APP, handle_filter="unknown")


@pytest.mark.parametrize("last,close_rc", [("› 临时补充", 0), ("new answer\n> ", 0), ("", 0), ("> ", 1), ("> ", 0)])
def test_final_old_handle_recheck_and_single_owner(controller, monkeypatch, last, close_rc):
    def screen(seat, **kw):
        assert seat["handle"] == "old"
        return (last if cmd.called else "> "), ""
    cmd = Mock(side_effect=[(0, '{"result":{"terminal":{"handle":"new"}}}', ""), (close_rc, "", "close failed")])
    monkeypatch.setattr(seats, "_run_cmd", cmd)
    monkeypatch.setattr(seats, "read_screen", screen)
    result = seats.rotate_orca_seat("controller", APP)
    active = seats.resolve_seat("controller", APP)
    assert result["closed_old_terminal"] == result["spawned"] == (last == "> " and not close_rc)
    assert active["handle"] == ("new" if result["spawned"] else "old")
    assert (active["task_id"], active["epoch"]) == ("task", 3)
    assert cmd.call_count == (2 if last == "> " else 1)
    if cmd.call_count == 2:
        assert cmd.call_args.args[0] == ["orca", "terminal", "close", "--terminal", "old"]
    # Run only the shell's registration check, never its agent command.
    gate = cmd.call_args_list[0].args[0]
    check = gate[gate.index("--command") + 1].split(" && ", 1)[0]
    assert (subprocess.run(shlex.split(check)).returncode == 0) == result["spawned"]


def test_pr_size_boundaries(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), "-c", "core.hooksPath=/dev/null",
                                        "-c", "user.name=fixture", "-c", "user.email=test@example.invalid",
                                        "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args])
    git("init", "-q", "-b", "feature/opt2")
    git("commit", "--allow-empty", "-qm", "fixture base")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    (tmp_path / "demo.txt").write_text("a\n" * 400, encoding="utf-8")
    git("add", "demo.txt")
    git("commit", "-qm", "ok")
    ok = guards._pr_size_check(str(tmp_path), "origin/main")
    assert ok["lines"] == 400 and not ok.get("warning") and not ok.get("error")
    (tmp_path / "demo.txt").write_text("a\n" * 650, encoding="utf-8")
    git("add", "demo.txt")
    git("commit", "-qm", "warn")
    warn = guards._pr_size_check(str(tmp_path), "origin/main")
    assert warn["lines"] == 650 and warn.get("warning") and not warn.get("error")
    (tmp_path / "demo.txt").write_text("a\n" * 1001, encoding="utf-8")
    git("add", "demo.txt")
    git("commit", "-qm", "err")
    err = guards._pr_size_check(str(tmp_path), "origin/main")
    assert err["lines"] == 1001 and err.get("error")


def test_empty_lease_list_has_no_side_effects(tmp_path):
    assert store.list_leases(APP) == []
    assert not (tmp_path / APP).exists()


def test_registered_state_write_failure_never_closes_old(controller, monkeypatch):
    cmd = Mock(return_value=(0, '{"result":{"terminal":{"handle":"new"}}}', ""))
    monkeypatch.setattr(seats, "_run_cmd", cmd)
    monkeypatch.setattr(seats, "read_screen", lambda seat, **kw: ("> ", ""))
    monkeypatch.setattr(seats.json, "dump", Mock(side_effect=OSError("disk full")))
    with pytest.raises(OSError):
        seats.rotate_orca_seat("controller", APP)
    assert cmd.call_count == 1
    assert seats.resolve_seat("controller", APP) == controller


def test_no_scroll_back_fallback_or_stale_handle_close(controller, monkeypatch):
    cmd = Mock(return_value=(1, "", "screen unavailable"))
    monkeypatch.setattr(seats, "_run_cmd", cmd)
    assert not seats.rotate_orca_seat("controller", APP, expected_handle="other")["spawned"]
    cmd.assert_not_called()
    assert not seats.rotate_orca_seat("controller", APP)["spawned"]
    assert cmd.call_count == 1 and "--screen" in cmd.call_args.args[0]


def test_dashboard_never_schedules_rotation(tmp_path, monkeypatch):
    import collect
    import threading
    monkeypatch.delenv("AGENT_OPS_STATE_DIR")
    monkeypatch.setenv("AGENT_OPS_AUTO_ROTATE", "1")
    monkeypatch.setattr(config, "list_projects", lambda: [{"id": "fixture"}])
    monkeypatch.setattr(collect, "build_live_board", lambda *a, **kw: {})
    monkeypatch.setattr(threading, "Thread", Mock())
    collect.collect_snapshot(state_root=tmp_path, persist=False, patrol=True, project_reader=lambda *a, **kw: {})
    threading.Thread.assert_not_called()
    assert not (tmp_path / "telemetry/.last-auto-rotate-patrol").exists()


@pytest.mark.parametrize("observed,rc", [(ASTRA, 0), ("wrong", 3)])
def test_new_gate_unblocked_but_model_mismatch_never_signs(tmp_path, monkeypatch, observed, rc):
    sha = "e" * 64
    identity = {"repo": "repo", "merge_base": "a" * 40, "scope_sha": sha}
    ledger = tmp_path / "review-ledger.md"
    old = dict(gate=9, round=2, repo="repo", scope_sha="b"*64, verdict="FAIL", must_fix=1,
               reviewer="codex", reviewed_at="2026-12-12T12:00:00+08:00", artifact="review-old.md")
    def marker(record):
        return review.MARKER_HEAD + json.dumps(record) + review.MARKER_TAIL + "\n"
    ledger.write_text(marker(old))
    def run(argv, prompt, log, timeout):
        Path(log).write_text(f"model: {observed}\n")
        rec = dict(old, gate=10, round=1, verdict="PASS", must_fix=0, scope_sha=sha, artifact="review-new.md")
        Path(argv[argv.index("-o") + 1]).write_text(marker(rec))
        return 0, False
    monkeypatch.setattr(review, "run_codex", run)
    monkeypatch.setattr(review, "scope", lambda wt: identity)
    monkeypatch.setattr(review, "_git", lambda *args: "diff")
    args = ["cmd", "--mode", "gate", "--worktree", str(tmp_path), "--task-dir", str(tmp_path),
            "--gate", "10", "--tier", "L", "--out-name", "review-new.md"]
    assert review.main(args) == rc
    assert (sha in ledger.read_text()) == (rc == 0)



@pytest.mark.parametrize("tier,model", [("L", ASTRA), ("M", ASTRA), ("S", ASTRA)])
def test_gemini_zero_pair_matches_fresh_review(tmp_path, monkeypatch, capsys, tier, model):
    monkeypatch.setattr(config, "agy_limits", lambda: {"gemini": {"remaining_pct": 0}})
    assert ops.main(["seat", "route", "--project", APP, "--role", "backend", "--tier", tier, "--pair"]) == 0
    pair = json.loads(capsys.readouterr().out)
    args = ["cmd", "--mode", "plan", "--worktree", str(tmp_path), "--task-dir", str(tmp_path),
            "--section", "S", "--tier", tier, "--author-family", "codex"]
    assert review.main(args + ["--dry-run"]) == 0
    info = json.loads(capsys.readouterr().out)
    assert pair["reviewer"]["model"] == info["model"] == model
    assert not pair["heterogeneous"] and not info["heterogeneous"] and info["fallback_used"]
    assert ops.main(["seat", "route", "--project", APP, "--role", "writer", "--tier", tier, "--pair"]) == 0
    writer = json.loads(capsys.readouterr().out)
    assert seats.get_seat_preset(writer["spawn_preset"])["model"] == writer["executor"]["model"] == ASTRA
    assert info["argv"][:2] == ["codex", "exec"] and "--ephemeral" in info["argv"]
    assert "read-only" in info["argv"] and "resume" not in info["argv"]
    assert ops.main(["seat", "route", "--project", APP, "--role", "backend", "--tier", tier,
                     "--pair", "--exclude-provider", "agy"]) != 0
    monkeypatch.setattr(review, "run_agy", Mock(side_effect=AssertionError("exhausted")))
    monkeypatch.setattr(review, "run_codex", Mock(side_effect=AssertionError("forbidden")))
    for blocked in [["--exclude-model", model], ["--exclude-provider", "codex"], ["--fallback", "off"]]:
        assert review.main(args + blocked) == 3
    monkeypatch.setattr(config, "native_remaining", lambda _: 0)
    assert review.main(args) == 3


AGY_EMPTY = "generating and executing: transport error (ResourceExhausted, HTTP 429): Individual quota reached."


@pytest.mark.parametrize("log,timeout,change,expected", [
    (AGY_EMPTY, False, "", 1),
    (AGY_EMPTY, False, "ban", 0),
    (AGY_EMPTY, False, "epoch", 0),
    (AGY_EMPTY, True, "", 0),
    ("ERROR: storage write failed\nquota exceeded", False, "", 0),
    ("ERROR: storage write failed\ninsufficient_quota", False, "", 0),
    ("ERROR: quota exceeded", False, "", 0),
    (f"model: {CARBON}\nmodel: wrong\n{AGY_EMPTY}", False, "", 0),
    ("429\tcode = 'quota exceeded'", False, "", 0),
    ("ERROR: invalid token", False, "", 0),
    ("HTTP 429", False, "", 0),
    ("ERROR: disk quota exceeded", False, "", 0),
    ("ERROR: unable to read usage limit: permission denied", False, "", 0),
    ("ERROR: quota exceeded by another tool", False, "", 0),
    ("model: wrong\nERROR: quota exceeded", False, "", 0),
    (AGY_EMPTY, False, "verdict", 0),
])
def test_agy_quota_runtime_only_once(tmp_path, monkeypatch, capsys, log, timeout, change, expected):
    args = ["cmd", "--mode", "plan", "--worktree", str(tmp_path), "--task-dir", str(tmp_path),
            "--section", "S", "--author-family", "codex", "--tier", "L"]
    def agy(argv, prompt, out, stderr, cwd, seconds):
        Path(stderr).write_text(log)
        Path(out).write_text("do not inherit this answer")
        if change == "verdict":
            Path(out).write_text("结论 FAIL")
            return 0, False
        if change == "ban":
            (tmp_path / "dispatch-policy.json").write_text('{"exclude_providers":["codex"]}')
        if change == "epoch":
            monkeypatch.setattr(review, "_check_task_epoch", lambda *a: "stale")
        return 1, timeout
    def codex(argv, prompt, stderr, seconds):
        assert "do not inherit" not in Path(prompt).read_text()
        Path(argv[argv.index("-o")+1]).write_text("结论 PASS")
        Path(stderr).write_text(f"model: {ASTRA}\n")
        return 0, False
    monkeypatch.setattr(review, "run_agy", Mock(side_effect=agy))
    monkeypatch.setattr(review, "run_codex", Mock(side_effect=codex))
    assert review.main(args) == (1 if change == "verdict" else 0 if expected else 3)
    assert review.run_agy.call_count == 1 and review.run_codex.call_count == expected
    result = json.loads(capsys.readouterr().out)
    if change == "verdict":
        assert result["state"] == "FAIL" and result["provider"] == "agy" and not result["fallback_used"]
    if expected:
        assert result["provider"] == "codex" and result["fallback_used"] and not result["heterogeneous"]
        artifact = Path(result["artifact"]).read_text()
        assert "零上下文" in artifact and "回退原因" in artifact and ASTRA in artifact


@pytest.mark.parametrize("cached", [True, False])
@pytest.mark.parametrize("drift", ["", "scope", "epoch", "ban", "switch", "late_scope", "late_ban", "identity"])
def test_codex_fallback_gate_identity(tmp_path, monkeypatch, capsys, cached, drift):
    initial = {"repo": "test", "scope_sha": "a"*64, "merge_base": "b"*40}
    st = store.Store(APP)
    st.upsert_task("test-review-epoch", status="waiting_review")
    project = {"id": APP, "review": {"cross_model_fallback_enabled": True, "same_family_on_quota": True}}
    monkeypatch.setattr(config, "load_project_config", lambda _: project)
    def scopes():
        yield initial
        if drift == "epoch":
            st.upsert_task("test-review-epoch", bump_epoch=True, expected_epoch=1, status="waiting")
        if drift == "ban":
            (tmp_path/"dispatch-policy.json").write_text('{"exclude_providers":["codex"]}')
        if drift == "switch":
            project["review"]["cross_model_fallback_enabled"] = False
        yield dict(initial, scope_sha="c"*64) if drift == "scope" else initial
        if drift == "late_ban":
            (tmp_path/"dispatch-policy.json").write_text('{"exclude_models":["gpt-6.3-astra"]}')
        yield dict(initial, scope_sha="c"*64) if drift == "late_scope" else initial
        yield initial
    monkeypatch.setattr(review, "scope", Mock(side_effect=scopes()))
    monkeypatch.setattr(review, "_git", lambda *args: "diff")
    if cached:
        monkeypatch.setattr(config, "agy_limits", lambda: {"gemini": {"remaining_pct": 0}})
    def fail(argv, prompt, out, log, cwd, timeout):
        Path(log).write_text(AGY_EMPTY)
        return 1, False
    def sign(argv, prompt, log, timeout):
        assert 'reviewer="codex"' in Path(prompt).read_text() and "memories" in argv
        Path(log).write_text(f"model: {ASTRA}\n" + ("model: wrong\n" if drift == "identity" else ""))
        rec = dict(gate=1, round=1, repo="test", scope_sha=initial["scope_sha"], artifact="review-test.md",
                   reviewer="codex", verdict="PASS", must_fix=0, reviewed_at="2026-12-17T07:00:00Z")
        Path(argv[argv.index("-o")+1]).write_text(review.MARKER_HEAD + json.dumps(rec) + review.MARKER_TAIL)
        return 0, False
    monkeypatch.setattr(review, "run_agy", Mock(side_effect=fail))
    monkeypatch.setattr(review, "run_codex", Mock(side_effect=sign))
    args = ["cmd", "--mode", "gate", "--worktree", str(tmp_path), "--task-dir", str(tmp_path),
            "--author-family", "codex", "--tier", "L", "--out-name", "review-test.md",
            "--task-id", "test-review-epoch", "--epoch", "1"]
    assert review.main(args) == (3 if drift else 0)
    assert review.run_agy.call_count == int(not cached) and review.run_codex.call_count == 1
    result = json.loads(capsys.readouterr().out)
    ledger = tmp_path / "review-ledger.md"
    if drift:
        assert not ledger.exists() and result["state"] == "UNUSABLE"
        assert not (tmp_path/"review-test.md").exists()
        if drift == "epoch":
            assert st.get_task("test-review-epoch")["status"] == "waiting"
    else:
        assert result["observed_model"] == ASTRA and result["requested_model"] == CARBON
        assert review.parse_marker(ledger.read_text())["reviewer"] == "codex"
        assert "同族独立审查" in Path(result["artifact"]).read_text()


def test_quota_is_project_and_pool_scoped(tmp_path, monkeypatch, capsys):
    args = ["cmd", "--mode", "plan", "--worktree", str(tmp_path), "--task-dir", str(tmp_path),
            "--section", "S", "--author-family", "codex", "--tier", "L", "--dry-run"]
    monkeypatch.setattr(config, "agy_limits", lambda: {"claude_gpt": {"remaining_pct": 0}})
    assert review.main(args) == 0
    assert json.loads(capsys.readouterr().out)["heterogeneous"]
    monkeypatch.setattr(config, "agy_limits", lambda: {"gemini": {"remaining_pct": 0}})
    assert review.main(args + ["--project", "other-proj"]) == 0
    assert json.loads(capsys.readouterr().out)["heterogeneous"]
    monkeypatch.setattr(config, "native_remaining", lambda _: 0)
    monkeypatch.setattr(config, "agy_limits", lambda: {})
    assert review.main(args + ["--author-family", "gemini"]) == 0
    info = json.loads(capsys.readouterr().out)
    assert info["model"] == CARBON and info["fallback_used"] and not info["heterogeneous"]


@pytest.mark.parametrize("role,extra", [("research", []), ("backend", []), ("test_engineer", []),
                                          ("design", []), ("writer", ["--task-kind", "triage"]),
                                          ("writer", ["--shard", "2"])])
def test_quota_never_changes_preset_permissions(monkeypatch, role, extra):
    args = ["seat", "route", "--project", APP, "--role", role, "--tier", "L", "--pair", *extra]
    assert ops.main(args + ["--codex-quota", "0"]) != 0
    monkeypatch.setattr(config, "native_remaining", lambda _: 0)
    assert ops.main(args) != 0


@pytest.mark.parametrize("text,retry", [("status code: 429", True), ("You’ve hit your usage limit.", True),
                                          ("ERROR: quota exhausted", False)])
def test_legacy_codex_signals_do_not_change(text, retry):
    result = review.classify(1, False, "", text)
    assert review._is_quota_failure(result, text) == retry


@pytest.mark.parametrize("screen", [
    "› Ask Codex to do anything", "› Explain this codebase", "› Find and fix a bug in @filename",
    "› Write tests for @filename", "› Summarize recent commits", "› Implement {feature}",
    '❯ Try "refactor main.dart"', "> [!NOTE] 已完成全部单测\n❯ ",
    "› \x1b[2mNew placeholder\x1b[0m", "\x1b[90m❯ Another hint\x1b[0m",
    "│ › \x1b[38;5;245mTry something else\x1b[0m │",
    "›   Explain this codebase", "❯ \x1b[2;90mA new hint\x1b[0m", "> Auto mode: enabled",
])
def test_r2_idle_prompts_allow_send_and_rotation(controller, monkeypatch, screen):
    monkeypatch.setattr(seats, "read_screen", lambda *a, **kw: (screen, ""))
    send = Mock(return_value=(0, "", ""))
    monkeypatch.setattr(seats, "_run_cmd", send)
    assert not seats._pending_input(screen)
    assert seats._rotation_frame(controller, 0) is not None
    assert seats.send_to_seat("controller", "go", project_id=APP)["sent"]
    send.assert_called_once_with(["orca", "terminal", "send", "--terminal", "old", "--text", "go", "--enter"])


@pytest.mark.parametrize("screen", [
    "> 刚刚发出的新指令\n╭────╮\n│ >  │\n╰────╯",
    "› 刚提交\n╭────╮\n│ › Explain this codebase │\n╰────╯",
    "❯ 正在输入", "› Write tests for server.py", "1 queued message\n› Explain this codebase",
    "\x1b[90m›\x1b[0m user text", "› user text\x1b[2m completion\x1b[0m",
])
def test_r2_pending_blocks_send_and_rotation(controller, monkeypatch, screen):
    monkeypatch.setattr(seats, "read_screen", lambda *a, **kw: (screen, ""))
    assert seats._pending_input(screen)
    result = seats.send_to_seat("controller", "go", project_id=APP)
    assert not result["sent"] and result["state"] == seats.READY_FOR_INPUT
    assert "pending input" in result["reason"]
    assert not seats.rotate_orca_seat("controller", APP)["spawned"]
    (config.TELEMETRY_DIR / ".auto-rotate-old.json").write_text(json.dumps({"phase": "flushed_ready_to_rotate"}))
    assert seats.auto_rotate_patrol(APP, handle_filter="old")[0]["action"] == "waiting_for_state1"
    assert seats.resolve_seat("controller", APP) == controller


def test_r2_debounce_checks_style_even_when_plain_tail_is_unchanged(controller, monkeypatch):
    state = config.TELEMETRY_DIR / ".auto-rotate-old.json"
    state.write_text(json.dumps({"phase": "flushed_ready_to_rotate", "ts": time.time() - 30}))
    monkeypatch.setattr(seats.time, "sleep", lambda _: None)
    screens = Mock(side_effect=[("› \x1b[2m下一步\x1b[0m", ""), ("› 下一步", "")])
    monkeypatch.setattr(seats, "read_screen", screens)
    assert seats.auto_rotate_patrol(APP, handle_filter="old")[0]["action"] == "debounce_recheck_not_ready"
    assert seats.resolve_seat("controller", APP) == controller


def test_r2_handoff_reason():
    seats.register_seat("s", "orca", "old", project_id=APP, pending_handoff={"from": "prior"})
    assert seats.send_to_seat("s", "go", project_id=APP)["reason"] == "seat has pending handoff"


@pytest.mark.parametrize("tags,provider", [(["prototype-only", "no-product-writes"], "auto"), (None, "  AuTo  "), ([], "")])
def test_r2_policy_metadata_and_auto(tmp_path, tags, provider):
    path = tmp_path / "dispatch-policy.json"
    path.write_text(json.dumps({"constraints": tags, "provider": provider, "exclude_models": ["codex:gpt-6-luna*"]}))
    limits = config.task_limits(path)
    assert "provider" not in limits and not config.model_allowed("gpt-6-luna", limits)
    assert all(config.model_allowed(m, limits) and config.model_allowed(m, {"provider": provider}) for m in (NEON, ASTRA))
    pinned = config.task_limits(path, inherited={"provider": " CoDeX "})
    assert pinned["provider"] == "codex" and not config.model_allowed(NEON, pinned)
    assert config.model_allowed(ASTRA, pinned)


@pytest.mark.parametrize("invalid", [{"constraints": "codex"}, {"constraints": 0}, {"constraints": [{}]},
                                     {"provider": 1}, {"provider": None}, {"constraints": {"provider": []}}])
def test_r2_invalid_policy_rejected(tmp_path, invalid):
    path = tmp_path / "dispatch-policy.json"
    path.write_text(json.dumps(invalid))
    with pytest.raises(ValueError):
        config.task_limits(path)


def test_r2_same_day_two_triage_batches(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "load_project_config", lambda _: {"sot_dir": str(tmp_path)})
    rows = [{"number": n, "updatedAt": "v1", "title": str(n)} for n in range(1, 11)]
    def check():
        return pr_watch.bug_check(APP, repo="example-org/issues", state_dir=tmp_path, runner=lambda *a, **kw: (0, json.dumps(rows), ""))
    events = tmp_path / "events.jsonl"
    delta = Path(check()["delta_path"])
    first = json.loads(delta.read_text())
    path = tmp_path / "codex-triage" / (first["observed_at"][:10] + ".md")
    path.parent.mkdir()
    for batch in range(2):
        current = json.loads(delta.read_text())
        assert current["count"] == 5
        headings = "".join(f"## #{it['number']} title\n" for it in current["issues"])
        with path.open("a") as out:
            out.write(headings)
        event = {"type": "bug.triage_done", "ts": time.time(), "project_id": APP,
                 "payload": {"report": str(path), "count": 5, "batch_id": current["batch_id"]}}
        with events.open("a") as out:
            out.write(json.dumps(event) + "\n")
        assert pr_watch.triage_receipt(APP, tmp_path, current) == "delivered"
        if batch == 0:
            assert check()["changed"]
    report = path.read_text()
    assert report.count("## #") == 10 and first["batch_id"] != current["batch_id"]
    path.write_text(report.replace("## #1 ", "## #99 "))
    assert pr_watch.triage_receipt(APP, tmp_path, current) == "verify"
    path.write_text(report)
    for bad in (dict(current, count=4), dict(current, issues=[current["issues"][0]] * 5)):
        assert pr_watch.triage_receipt(APP, tmp_path, bad) == "verify"
    for wrong in ({"ts": 0}, {"payload": dict(event["payload"], count=10)},
                  {"payload": dict(event["payload"], batch_id=first["batch_id"])}):
        events.write_text(json.dumps({**event, **wrong}) + "\n")
        assert pr_watch.triage_receipt(APP, tmp_path, current) == "verify"
    events.write_text(json.dumps(event) + "\n")
    delta.write_text(json.dumps(dict(current, retry_after=0)))
    assert not check()["changed"]
    assert json.loads(delta.read_text())["status"] == "delivered"


@pytest.mark.parametrize("cmd,branch,base,head", [
    ("gh pr create --head owner:feature/x --base develop", "feature/x", "origin/develop", "feature/x"),
    ("gh pr create -H owner:candidate/x", "feature/y", "origin/staging", "candidate/x"),
    ("git push origin HEAD", "candidate/rc", "origin/staging", "HEAD"),
    ("git push origin HEAD", "staging-fix/x", "origin/staging", "HEAD"),
])
def test_r2_gate2_size_refs(tmp_path, monkeypatch, cmd, branch, base, head):
    wt = str(tmp_path)
    monkeypatch.setenv("AGENT_OPS_TEST_GATE2_WORKTREE", wt)
    monkeypatch.setattr(guards, "task_of", lambda _: ("task", wt))
    monkeypatch.setattr(guards, "_load_legacy", lambda: None)
    monkeypatch.setattr(guards, "verify_review", lambda *a: ("ok", "reviewed"))
    monkeypatch.setattr(guards, "_git_bytes", lambda *a, **kw: branch.encode())
    monkeypatch.setattr(guards, "_git_ok", lambda *a, **kw: True)
    monkeypatch.setattr(guards, "ask_or_deny_gate2", lambda *a: 0)
    size = Mock(return_value={})
    monkeypatch.setattr(guards, "_pr_size_check", size)
    assert guards.check_gate2({}, cmd, wt) == 0
    size.assert_called_once_with(wt, base, head=head)


@pytest.mark.parametrize("registered,change", [
    (registered, change) for registered in (True, False)
    for change in ("none", "ban", "switch", "scope", "replace")
] + [(True, "epoch")])
@pytest.mark.parametrize("cached", [True, False])
@pytest.mark.parametrize("author", ["codex", "gemini"])
def test_ledger_wait_rechecks_signing(tmp_path, monkeypatch, capsys, registered, cached, author, change):
    import fcntl
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    ledger = tmp_path / "review-ledger.md"
    report = tmp_path / "review-race.md"
    ledger.write_text("history\n")
    identity = {"repo": "test", "merge_base": "b"*40, "scope_sha": "a"*64}
    project = {"id": APP, "review": {"cross_model_fallback_enabled": True, "same_family_on_quota": True}}
    target = "codex" if author == "codex" else "agy"
    primary = "agy" if target == "codex" else "codex"
    monkeypatch.setattr(config, "load_project_config", lambda _: project)
    monkeypatch.setattr(config, "exhausted_review_providers", lambda _: {primary} if cached else set())
    monkeypatch.setattr(review, "scope", lambda _: dict(identity))
    monkeypatch.setattr(review, "_git", lambda *args: "diff")

    def run(provider, out, log):
        if provider == primary:
            Path(log).write_text(AGY_EMPTY if provider == "agy" else "RESOURCE_EXHAUSTED")
            return 1, False
        rec = dict(gate=1, round=1, repo="test", scope_sha=identity["scope_sha"], artifact=report.name,
                   reviewer=provider, verdict="PASS", must_fix=0, reviewed_at="2026-12-18T00:00:00Z")
        Path(out).write_text(review.MARKER_HEAD + json.dumps(rec) + review.MARKER_TAIL)
        return 0, False

    monkeypatch.setattr(review, "run_codex", lambda argv, p, log, t: run("codex", argv[argv.index("-o")+1], log))
    monkeypatch.setattr(review, "run_agy", lambda argv, p, out, log, cwd, t: run("agy", out, log))
    args = ["cmd", "--mode", "gate", "--worktree", str(tmp_path), "--task-dir", str(tmp_path),
            "--author-family", author, "--tier", "L", "--out-name", report.name]
    if registered:
        store.Store(APP).upsert_task("race", status="waiting_review")
        args += ["--task-id", "race", "--epoch", "1"]

    waiting = Event()
    flock = fcntl.flock
    def observe(fd, op):
        if op == fcntl.LOCK_EX and os.path.samefile(fd, ledger):
            with pytest.raises(BlockingIOError):
                flock(fd, op | fcntl.LOCK_NB)
            waiting.set()
        return flock(fd, op)

    monkeypatch.setattr(fcntl, "flock", observe)
    with ThreadPoolExecutor(1) as worker:
        with ledger.open("r+") as holder:
            flock(holder, fcntl.LOCK_EX)
            result = worker.submit(review.main, args)
            assert waiting.wait(5)
            premature = report.exists()
            if registered:
                with (tmp_path / ".host.lock").open("a") as host:
                    flock(host, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if change == "ban":
                (tmp_path / "dispatch-policy.json").write_text(json.dumps({"exclude_providers": [target]}))
            elif change == "switch":
                project["review"]["cross_model_fallback_enabled"] = False
            elif change == "scope":
                identity["scope_sha"] = "c"*64
            elif change == "epoch":
                store.Store(APP).upsert_task("race", bump_epoch=True, expected_epoch=1, status="waiting")
            elif change == "replace":
                ledger.rename(tmp_path / "prior.md")
                ledger.write_text("history\n")
        assert result.result(timeout=5) == (0 if change == "none" else 3)
    assert not premature
    receipt = json.loads(capsys.readouterr().out)
    if change == "none":
        assert receipt["fallback_used"] and receipt["provider"] == target and report.is_file()
        assert review.parse_marker(ledger.read_text())["verdict"] == "PASS"
    else:
        assert receipt["state"] == "UNUSABLE" and not report.exists()
        assert ledger.read_text() == "history\n"
