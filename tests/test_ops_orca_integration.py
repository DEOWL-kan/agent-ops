"""Unit tests for Orca v1.4+ workflow integration (`wait`, `ps`, `link`, `search`, `watch-pr`, `scout`)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import argparse
import io
import contextlib
import ops
import pr_watch
import seats


class TestNativeAgent(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.object(seats.config, "STATE_ROOT", Path(tmp)))
        self.run_cmd = self.enterContext(mock.patch.object(seats, "_run_cmd"))
        self.screen = self.enterContext(mock.patch.object(seats, "read_screen", return_value=("❯ ", "")))
        self.seat = seats.register_seat("w", "orca", "term_a", project_id="demo-proj", worktree_id="wt")
        self.agent = {"orcaSessionId": "new", "paneKey": "tab:1", "state": "done"}

    def test_spawn_cli_and_workspace(self):
        root = os.path.realpath(self.enterContext(tempfile.TemporaryDirectory()))
        wt = "repo::" + root + "::workspace:one"
        with mock.patch.object(seats.config, "load_project_config", return_value={"id": "demo-proj", "root": root}), \
             mock.patch.dict("os.environ", ORCA_WORKTREE_ID=wt), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            rc = ops.main(["seat", "spawn", "--project", "demo-proj", "--preset", "writer", "--workdir",
                           root + "/sub", "--driver", "launch", "--retry-launch", "op", "--dry-run"])
        self.assertEqual(rc, 0)
        plan = json.loads(out.getvalue())
        argv = plan["launch_argv"]
        self.assertEqual(plan["effective_driver"], "launch")
        self.assertEqual(argv[argv.index("--worktree")+1], "id:" + wt)
        self.assertIn(root + "/sub", argv[argv.index("--prompt")+1])
        self.assertEqual(argv[-3:], ["--retry-launch", "op", "--json"])
        self.run_cmd.assert_not_called()

    def test_list_shapes_and_failures(self):
        for obj in ([self.agent], {"agents": [self.agent]}, {"result": [self.agent]},
                    {"result": {"agents": [self.agent, None]}}):
            self.run_cmd.return_value = (0, json.dumps(obj), "")
            self.assertEqual(seats.list_orca_agents("wt", "done"), [self.agent])
            self.run_cmd.assert_called_with(["orca", "agent", "list", "--worktree", "wt",
                                             "--state", "done", "--json"], timeout=10)
        for failed in ((1, "[]", ""), (0, "bad", ""), (0, '{"ok":false,"result":{"entries":[]}}', "")):
            self.run_cmd.return_value = failed
            self.assertEqual(seats.list_orca_agents(), [])
            self.assertIsNone(seats.read_orca_agent("new"))

    def test_exact_pane_and_cached_session(self):
        other = dict(self.agent, paneKey="tab:2", worktreeId="wt", orcaSessionId="other")
        terms = [{"handle": "term_a", "tabId": "tab", "leafId": "1"}]
        resolve = seats.resolve_orca_session_id
        self.assertEqual(resolve(self.seat, [other], terms), "")
        self.assertEqual(resolve(self.seat, [other, self.agent], terms), "new")
        self.assertEqual(resolve(self.seat, [dict(other, paneKey={}), self.agent], terms), "new")
        ps = {"ok": True, "worktrees": [{"agents": [dict(self.agent, address="term_a", hasLivePty=True)]}]}
        self.run_cmd.return_value = (0, json.dumps([other, self.agent]), "")
        with mock.patch.object(seats, "_default_list_orca_terminals", return_value=(True, terms)), \
             mock.patch.object(seats, "orca_worktree_ps", return_value=ps):
            self.assertEqual(seats.probe_seat("w", "demo-proj")["state"], seats.READY_FOR_INPUT)
            self.assertEqual(seats.resolve_seat("w", "demo-proj"), dict(self.seat, orca_session_id="new"))
            terms.clear()
            p = seats.probe_seat("w", "demo-proj")
            self.assertEqual((p["state"], p["agent_state"]), (seats.UNREACHABLE, "done"))

    def test_ambiguous_pane_ignores_cache(self):
        seat = dict(self.seat, orca_session_id="old")
        rows = [self.agent, dict(self.agent, orcaSessionId="old")]
        terminals = [dict(handle="term_a", tabId="tab", leafId="1")]
        self.assertEqual(seats.resolve_orca_session_id(seat, rows, terminals), "")
        self.assertEqual(seats.resolve_orca_session_id(seat, [], terminals), "old")

    def test_live_pty_normalizes_id_and_checks_known_pane(self):
        row = dict(self.agent, address="term_a", hasLivePty=True)
        ps = {"ok": True, "worktrees": [{"agents": [row]}]}
        with mock.patch.object(seats, "orca_worktree_ps", return_value=ps) as query:
            self.assertTrue(seats._live_pty({"orcaSessionId": "orca_session_id:new"}, "term_a"))
            query.assert_called_once_with(limit=200, agent_wait=False)
            self.assertFalse(seats._live_pty(dict(self.agent, paneKey="other"), "term_a"))

    def test_done_veto_reports_screen(self):
        self.run_cmd.return_value = (0, json.dumps([dict(self.agent, address="term_a", hasLivePty=True)]), "")
        self.screen.return_value = ("Working\n❯ ", "")
        p = seats.probe_seat("w", "demo-proj")
        self.assertEqual((p["state"], p["state_source"], p["agent_state"]), (seats.BUSY_RUNNING, "screen", "done"))

    def test_native_states_and_screen_guards(self):
        screen = "timer running\n❯ draft\nctx 83K/1048K ⛔建议换新窗"
        self.screen.return_value = (screen, "")
        for state, expected in (("working", seats.BUSY_RUNNING), ("blocked", seats.WAITING_APPROVAL),
                                ("waiting", seats.WAITING_APPROVAL), ("done", seats.READY_FOR_INPUT)):
            row = dict(self.agent, address="term_a", state=state, hasLivePty=True)
            with self.subTest(state=state), mock.patch.object(seats, "list_orca_agents", return_value=[row]):
                p = seats.probe_seat("w", "demo-proj")
                self.assertEqual((p["state"], p["state_source"], p["agent_state"]), (expected, "orca_agent", state))
                self.assertTrue(p["pending_input"] and p["has_background_task"] and p["needs_rotation_on_screen"])
                self.assertEqual(p["tail"], screen)
                self.assertFalse(seats.send_to_seat("w", "go", project_id="demo-proj")["sent"])
        self.run_cmd.assert_not_called()

    def test_live_done_without_screen_cannot_blind_send(self):
        self.screen.return_value = (None, "unavailable")
        self.run_cmd.return_value = (0, json.dumps([dict(self.agent, address="term_a", hasLivePty=True)]), "")
        p = seats.probe_seat("w", "demo-proj")
        self.assertEqual((p["state"], p["error"]), (seats.READY_FOR_INPUT, "unavailable"))
        self.assertFalse(seats.send_to_seat("w", "go", project_id="demo-proj")["sent"])

    def test_sleeping_done_never_sends(self):
        agent = dict(self.agent, terminalHandle="term_a", hasLivePty=False)
        with mock.patch.object(seats, "list_orca_agents", return_value=[agent]):
            for frame in (("❯ ", ""), (None, "asleep")):
                self.screen.return_value = frame
                p = seats.probe_seat("w", "demo-proj")
                self.assertEqual(p["agent_state"], "done")
                self.assertNotEqual(p["state"], seats.READY_FOR_INPUT)
                self.assertFalse(seats.send_to_seat("w", "go", project_id="demo-proj")["sent"])
        self.run_cmd.assert_not_called()

    def test_no_session_or_state_uses_screen(self):
        for rows in ([], [{"address": "term_a", "state": "working"}],
                     [{"terminalHandle": "term_a", "orcaSessionId": "new"}]):
            self.run_cmd.return_value = (0, json.dumps(rows), "")
            p = seats.probe_seat("w", "demo-proj")
            self.assertEqual((p["state_source"], p["state"]), ("screen", seats.READY_FOR_INPUT))
        self.run_cmd.return_value = (1, "", "unsupported")
        self.assertEqual(self.read_cli()["source"], "screen")

    def read_cli(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(ops.main(["seat", "read", "--project", "demo-proj", "--seat", "w", "--json"]), 0)
        return json.loads(out.getvalue())

    def test_sleeping_read(self):
        transcript = {"orcaSessionId": "new", "entries": [{"text": "reply"}], "source": "transcript"}
        seats.register_seat("w", "orca", "term_a", project_id="demo-proj", orca_session_id="orca_session_id:new")
        self.run_cmd.side_effect = [(0, "[]", ""), (0, json.dumps({"result": transcript}), "")]
        result = self.read_cli()
        self.assertEqual((result["source"], result["transcript"]), ("orca_agent", transcript))
        self.run_cmd.assert_called_with(["orca", "agent", "read", "orca_session_id:new", "--limit", "20", "--json"], timeout=10)
        self.screen.assert_not_called()

    def test_read_failure_uses_screen(self):
        self.run_cmd.side_effect = [(0, json.dumps([dict(self.agent, address="term_a")]), ""), (1, "", "unsupported")]
        result = self.read_cli()
        self.assertEqual(self.run_cmd.call_args.args[0][2:4], ["read", "orca_session_id:new"])
        self.screen.assert_called_once_with(self.seat, lines=20)
        self.assertEqual((result["source"], result["screen"]), ("screen", "❯ "))
        self.assertEqual(seats.resolve_seat("w", "demo-proj"), self.seat)


class TestSeatMail(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(seats.config, "STATE_ROOT", root))
        seats.register_seat("w", "orca", "term_a", project_id="demo-proj", orca_session_id="cached")
        self.probe = self.enterContext(mock.patch.object(seats, "probe_seat", return_value={"state": seats.READY_FOR_INPUT}))
        self.cmd = self.enterContext(mock.patch.object(seats, "_run_cmd"))
        self.body = "你好\n'quoted' $HOME\r\n" * 8000
        self.file = root / "input.txt"
        self.file.write_bytes(self.body.encode())
        self.cmd.side_effect = self.accept

    def accept(self, argv, timeout):
        self.assertNotIn(self.body, argv)
        self.assertNotIn("--body", argv)
        self.temp = Path(argv[argv.index("--body-file") + 1])
        self.assertNotEqual(self.temp, self.file)
        self.assertEqual(self.temp.read_bytes(), self.file.read_bytes())
        self.assertIn("--json", argv)
        return 0, '{"ok":true,"result":{"messageId":"m1"}}', ""

    def cli(self, *args):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(ops.main(["seat", *args, "--project", "demo-proj", "--json"]), 0)
        return json.loads(out.getvalue())

    def test_tmux_explicit_transport_and_errors(self):
        self.cmd.side_effect = None
        self.cmd.return_value = (0, "", "")
        result = seats.send_to_seat("tmux:%1", "go", transport="orchestration")
        self.assertFalse(result["sent"])
        self.assertEqual(result["transport"], "orchestration")
        self.cmd.assert_not_called()
        for error in (OSError("E2BIG"), ValueError("NUL")):
            self.cmd.side_effect = error
            result = seats.send_to_seat("tmux:%1", "go")
            self.assertEqual((result["sent"], result["transport"], result["reason"]), (False, "pty", str(error)))

    def test_send_rejects_two_sources(self):
        for text in ("go", ""):
            with contextlib.redirect_stderr(io.StringIO()) as err:
                rc = ops.main(["seat", "send", "--seat", "w", "--text", text, "--body-file", str(self.file)])
            self.assertEqual(rc, ops.RC_BAD)
            self.assertIn("send accepts at most one of --text or --body-file", err.getvalue())
        self.cmd.assert_not_called()
        self.cmd.side_effect = None
        self.cmd.return_value = (0, "", "")
        self.assertTrue(self.cli("send", "--seat", "w", "--transport", "pty")["sent"])

    def test_reply_local_rejections(self):
        self.cmd.side_effect = None
        self.cmd.return_value = (0, '{"ok":true,"result":{"messageId":"m"}}', "")
        for mid, text, file in ((" ", "yes", ""), ("q", " ", ""), ("q", "", str(self.file)+"x")):
            result = seats.reply_seat_mail(mid, text, body_file=file)
            self.cmd.assert_not_called()
            self.assertTrue(result["error"])
            self.assertEqual((result["ok"], result["transport"], result["message_id"], result["retry_request"]),
                             (False, "orchestration", "", ""))

    def test_long_send_and_replay(self):
        result = self.cli("send", "--seat", "w", "--body-file", str(self.file), "--subject", "Task",
                          "--transport", "orchestration", "--retry-request", "request-1")
        self.assertTrue(result["sent"])
        self.assertEqual((result["transport"], result["message_id"], result["retry_request"]),
                         ("orchestration", "m1", "request-1"))
        argv = self.cmd.call_args.args[0]
        self.assertEqual(argv[:5], ["orca", "orchestration", "send", "--to", "term_a"])
        for flag, value in (("--subject", "Task"), ("--delivery", "immediate"), ("--retry-request", "request-1")):
            self.assertEqual(argv[argv.index(flag) + 1], value)
        self.assertFalse(self.temp.exists())
        self.assertEqual(self.cmd.call_count, 1)

    def test_queue_and_interrupt_are_exclusive(self):
        for interrupt in (False, True):
            self.assertTrue(seats.send_to_seat("w", self.body, False, "demo-proj", interrupt=interrupt)["sent"])
            argv = self.cmd.call_args.args[0]
            self.assertEqual("--interrupt" in argv, interrupt)
            self.assertEqual("--delivery" in argv, not interrupt)
            if not interrupt:
                self.assertEqual(argv[argv.index("--delivery") + 1], "queue")
        self.probe.assert_not_called()

    def test_fallback_and_explicit_transports(self):
        def refuse(argv, timeout=30):
            if argv[1] == "terminal":
                return 0, "", ""
            self.temp = Path(argv[argv.index("--body-file") + 1])
            return 1, '{"ok":false,"error":{"message":"unsupported","data":{"orchestrationRequestId":"r"}}}', ""
        self.cmd.side_effect = refuse
        pty = ["orca", "terminal", "send", "--terminal", "term_a", "--text", "go", "--enter"]
        result = seats.send_to_seat("w", "go", project_id="demo-proj")
        self.assertTrue(result["sent"])
        self.assertEqual((result["transport"], result["fallback_reason"]), ("pty", "unsupported"))
        self.assertEqual(self.cmd.call_args_list[1].args[0], pty)
        self.assertFalse(self.temp.exists())
        result = seats.send_to_seat("w", "go", project_id="demo-proj", transport="orchestration")
        self.assertFalse(result["sent"])
        self.assertEqual((result["error"], result["retry_request"]), ("unsupported", "r"))
        self.assertEqual(self.cmd.call_count, 3)
        self.assertTrue(seats.send_to_seat("w", "go", project_id="demo-proj", transport="pty")["sent"])
        self.assertEqual(self.cmd.call_count, 4)
        self.assertEqual(self.cmd.call_args.args[0], pty)

    def test_draft_arriving_during_send_blocks_fallback(self):
        self.probe.side_effect = [{"state": seats.READY_FOR_INPUT},
                                  {"state": seats.READY_FOR_INPUT, "pending_input": True}]
        self.cmd.side_effect = [(124, "", "timeout")]
        result = seats.send_to_seat("w", "go", project_id="demo-proj")
        self.assertFalse(result["sent"])
        self.assertIn("pending input", result["reason"])
        self.assertEqual(result["fallback_reason"], "timeout")
        self.assertEqual(self.cmd.call_count, 1)

    def test_missing_receipt_and_body_cleanup_on_error(self):
        def fail(argv, timeout):
            self.temp = Path(argv[argv.index("--body-file") + 1])
            raise OSError("cannot execute")
        self.cmd.side_effect = fail
        self.assertFalse(seats.reply_seat_mail("q", "reply")["ok"])
        self.assertFalse(self.temp.exists())
        self.cmd.side_effect = [(0, '{"ok":true,"result":{}}', "")]
        result = seats.send_to_seat("w", "go", project_id="demo-proj", transport="orchestration")
        self.assertFalse(result["sent"])

    def test_check_is_read_only_and_limited(self):
        self.cmd.side_effect = None
        self.cmd.return_value = (0, '{"ok":true,"result":{"messages":[{"id":"a"},{"id":"b"}]}}', "")
        self.assertEqual(self.cli("check", "--limit", "1")["messages"], [{"id": "a"}])
        self.cmd.assert_called_once_with(["orca", "orchestration", "check", "--peek", "--json"], timeout=10)
        for bad in ((0, "bad", ""), (0, '{"ok":false}', ""), (1, "", "unsupported")):
            self.cmd.return_value = bad
            self.assertFalse(seats.check_seat_mail()["ok"])

    def test_reply_and_cleanup(self):
        result = self.cli("reply", "--id", "q", "--body-file", str(self.file))
        self.assertEqual(result["message_id"], "m1")
        self.assertEqual(self.cmd.call_args.args[0][:5], ["orca", "orchestration", "reply", "--id", "q"])
        self.assertFalse(self.temp.exists())
        self.assertTrue(self.file.exists())
        self.assertTrue(self.cli("reply", "--id", "q", "--text", self.body)["ok"])
        self.assertFalse(self.temp.exists())

    def test_bad_input_and_guards_send_nothing(self):
        self.assertFalse(seats.send_to_seat("w", "", project_id="demo-proj", body_file=str(self.file)+"x")["sent"])
        self.assertFalse(seats.send_to_seat("w", "go", project_id="demo-proj", expected_handle="term_z")["sent"])
        self.probe.return_value = {"state": seats.READY_FOR_INPUT, "pending_input": True}
        self.assertFalse(seats.send_to_seat("w", "go", project_id="demo-proj", interrupt=True)["sent"])
        self.cmd.assert_not_called()


class TestOrcaSeatWrappers(unittest.TestCase):
    def test_wait_seat_idle_uses_orca_terminal_wait_tui_idle(self) -> None:
        fake_seat = {"seat_id": "w1", "mode": "orca", "handle": "term_abc123"}
        with mock.patch.object(seats, "resolve_seat", return_value=fake_seat), \
             mock.patch.object(seats, "_run_cmd", return_value=(0, json.dumps({"ok": True, "result": {"matched": True}}), "")) as run_m:
            res = seats.wait_seat_idle("w1", project_id="demo-proj", wait_for="tui-idle", timeout_sec=45)
        self.assertTrue(res["ok"])
        argv = run_m.call_args[0][0]
        self.assertEqual(argv[:6], ["orca", "terminal", "wait", "--terminal", "term_abc123", "--for"])
        self.assertIn("tui-idle", argv)
        self.assertIn("45000", argv)

    def test_attach_worktree_reference_falls_back_to_worktree_set_for_folder_workspace(self) -> None:
        ref_fail = (0, json.dumps({"ok": False, "error": {"code": "selector_not_found"}}), "")
        set_ok = (0, json.dumps({"ok": True, "result": {"worktree": {"linkedPR": {"number": 868}}}}), "")
        with mock.patch.object(seats, "_run_cmd", side_effect=[ref_fail, set_ok]) as run_m:
            res = seats.attach_worktree_reference(
                "id:fc44::/tmp/demo-ws::workspace:188",
                ["https://github.com/example-org/demo-app/pull/868"],
                workspace_status="in-review",
            )
        self.assertTrue(res["ok"])
        self.assertEqual(res["method"], "worktree_set")
        self.assertEqual(res["pr"], 868)
        set_argv = run_m.call_args_list[1][0][0]
        self.assertIn("--pr", set_argv)
        self.assertIn("868", set_argv)
        self.assertIn("--workspace-status", set_argv)
        self.assertIn("in-review", set_argv)

    def test_orca_worktree_ps_and_search_sessions(self) -> None:
        ps_out = json.dumps({"ok": True, "result": {"worktrees": [{"displayName": "PR #868"}]}})
        with mock.patch.object(seats, "_run_cmd", return_value=(0, ps_out, "")) as run_m:
            res = seats.orca_worktree_ps(limit=15, since="24h", agent_wait=True)
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["worktrees"]), 1)
        self.assertIn("--agent-wait", run_m.call_args[0][0])

        sr_out = json.dumps({"ok": True, "result": {"results": [{"sessionId": "s1"}]}})
        with mock.patch.object(seats, "_run_cmd", return_value=(0, sr_out, "")) as run_m2:
            sr = seats.search_orca_sessions("841-G12-A", agent="antigravity", limit=5)
        self.assertTrue(sr["ok"])
        self.assertEqual(len(sr["hits"]), 1)
        self.assertIn("--agent", run_m2.call_args[0][0])


class TestOrcaWatchPrAndScout(unittest.TestCase):
    def test_watch_pr_orca_dry_run_enforces_readonly_prompt(self) -> None:
        res = pr_watch.watch_pr_orca(
            repo="example-org/demo-app",
            pr_number=868,
            bot="pr-scout",
            duration="2h",
            dry_run=True,
        )
        self.assertTrue(res["ok"])
        self.assertTrue(res["dry_run"])
        argv = res["argv"]
        self.assertEqual(argv[:4], ["orca", "automations", "watch-pr", "example-org/demo-app#868"])
        self.assertIn("--bot", argv)
        self.assertIn("pr-scout", argv)
        self.assertIn("--results-to", argv)
        self.assertEqual(argv[argv.index("--results-to") + 1], "chat")
        prompt_text = argv[argv.index("--prompt") + 1]
        self.assertIn("严禁改代码", prompt_text)

        cli = subprocess.run(
            [
                sys.executable, str(ROOT / "ops.py"), "pr", "watch-orca",
                "--repo", "example-org/demo-app", "--pr", "868",
                "--bot", "pr-scout", "--dry-run",
            ],
            capture_output=True, text=True,
        )
        self.assertEqual(cli.returncode, 0, cli.stderr)
        self.assertEqual(json.loads(cli.stdout)["bot"], "pr-scout")

    def test_scout_local_precheck_delta_and_anti_false_positive(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sd = Path(td)
            pr_watch.scout_watchlist_add(
                "demo-proj", "example-org/demo-app", 868,
                label="B1首页批1", task_id="ds-b1-home-2026-10-25", state_dir=sd,
            )
            snap_base = {
                "state": "OPEN", "head_sha": "34688d661", "mergeable": "MERGEABLE",
                "merge_state": "BLOCKED", "baseline_behind": False,
                "review_decision": "CHANGES_REQUESTED",
                "checks": {"all_settled": True, "all_green": True, "failed": []},
                "coderabbit_review": {"state": "CHANGES_REQUESTED"},
                "latest_human_review": {"id": 100, "user": "reviewer-a", "state": "APPROVED"},
            }
            # 1) Seed baseline -> no delta
            with mock.patch.object(pr_watch, "probe_pr", return_value=snap_base):
                r_seed = pr_watch.scout_check("demo-proj", seed=True, auto_discover=False, state_dir=sd, emit_events=False)
            self.assertFalse(r_seed["changed"])
            self.assertTrue(r_seed["seeded"])
            self.assertEqual(r_seed["checked"], 1)

            # 2) Same state -> unchanged (precheck skips)
            with mock.patch.object(pr_watch, "probe_pr", return_value=snap_base):
                r_idle = pr_watch.scout_check("demo-proj", auto_discover=False, state_dir=sd, emit_events=False)
            self.assertFalse(r_idle["changed"])

            # 3) Transient UNKNOWN mergeable / merge_state -> must NOT false-fire
            snap_unknown = {**snap_base, "mergeable": "UNKNOWN", "merge_state": "UNKNOWN", "baseline_behind": False}
            with mock.patch.object(pr_watch, "probe_pr", return_value=snap_unknown):
                r_unk = pr_watch.scout_check("demo-proj", auto_discover=False, state_dir=sd, emit_events=False)
            self.assertFalse(r_unk["changed"])

            # 4) Transient gh failure -> must NOT false-fire or wipe state
            with mock.patch.object(pr_watch, "probe_pr", return_value=None):
                r_err = pr_watch.scout_check("demo-proj", auto_discover=False, state_dir=sd, emit_events=False)
            self.assertFalse(r_err["changed"])
            self.assertEqual(len(r_err["errors"]), 1)

            # 5) Real change: CodeRabbit approves & PR merges -> fires delta!
            snap_merged = {
                **snap_base,
                "state": "MERGED",
                "review_decision": "APPROVED",
                "coderabbit_review": {"state": "APPROVED"},
            }
            with mock.patch.object(pr_watch, "probe_pr", return_value=snap_merged):
                r_chg = pr_watch.scout_check("demo-proj", auto_discover=False, state_dir=sd, emit_events=False)
            self.assertTrue(r_chg["changed"])
            self.assertEqual(len(r_chg["changes"]), 1)
            self.assertIn("state", r_chg["changes"][0]["changed_fields"])
            self.assertIn("coderabbit_state", r_chg["changes"][0]["changed_fields"])
            delta_file = Path(r_chg["delta_path"])
            self.assertTrue(delta_file.exists())

            # 6) Next tick still merged -> unchanged and auto-pruned cleanly!
            with mock.patch.object(pr_watch, "probe_pr", return_value=snap_merged):
                r_after = pr_watch.scout_check("demo-proj", auto_discover=False, state_dir=sd, emit_events=False)
            self.assertFalse(r_after["changed"])
            self.assertIn("example-org/demo-app#868", r_after["pruned"])
            self.assertEqual(len(pr_watch.scout_watchlist_get("demo-proj", state_dir=sd)), 0)

    def test_scout_auto_discovers_future_prs_across_repos(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sd = Path(td)
            discovered = [{"repo": "example-org/backend", "pr": 1400, "title": "fix: future pr"}]
            snap_open = {
                "state": "OPEN", "head_sha": "abc123456", "mergeable": "MERGEABLE",
                "merge_state": "CLEAN", "baseline_behind": False,
                "review_decision": "",
                "checks": {"all_settled": False, "all_green": False, "failed": []},
                "coderabbit_review": None,
                "latest_human_review": None,
            }
            snap_green = {
                **snap_open,
                "checks": {"all_settled": True, "all_green": True, "failed": []},
            }
            with mock.patch.object(pr_watch, "_project_repos", return_value=["example-org/backend"]), \
                 mock.patch.object(pr_watch, "_discover_open_prs", return_value=discovered), \
                 mock.patch.object(pr_watch, "probe_pr", return_value=snap_open):
                r1 = pr_watch.scout_check("demo-proj", auto_discover=True, state_dir=sd, emit_events=False)
            self.assertEqual(r1["auto_added"], ["example-org/backend#1400"])
            self.assertFalse(r1["changed"])  # baseline recorded without noisy alert

            with mock.patch.object(pr_watch, "_project_repos", return_value=["example-org/backend"]), \
                 mock.patch.object(pr_watch, "_discover_open_prs", return_value=discovered), \
                 mock.patch.object(pr_watch, "probe_pr", return_value=snap_green):
                r2 = pr_watch.scout_check("demo-proj", auto_discover=True, state_dir=sd, emit_events=False)
            self.assertTrue(r2["changed"])
            self.assertEqual(r2["changes"][0]["pr_ref"], "example-org/backend#1400")
            self.assertIn("checks_all_green", r2["changes"][0]["changed_fields"])

    def test_notify_bot_orca_targets_bot_orchestration_mail(self) -> None:
        calls = []

        def fake_runner(argv):
            calls.append(argv)
            return 0, json.dumps({"ok": True, "result": {"id": "m1"}}), ""

        res = pr_watch.notify_bot_orca("pr-scout", "PR #868 SETTLED", "body", runner=fake_runner)
        self.assertTrue(res["ok"])
        self.assertEqual(calls[0][:5], ["orca", "orchestration", "send", "--to", "bot:pr-scout"])

    def test_classify_checks_dedupes_superseded_runs_and_extracts_tech_green(self) -> None:
        rollup = [
            {"__typename": "CheckRun", "workflowName": "Team Flow", "name": "Team Flow",
             "startedAt": "2026-11-30T08:56:38Z", "completedAt": "2026-11-30T08:56:50Z",
             "status": "COMPLETED", "conclusion": "FAILURE"},
            {"__typename": "CheckRun", "workflowName": "Team Flow", "name": "Team Flow",
             "startedAt": "2026-11-30T09:30:00Z", "completedAt": "2026-11-30T09:30:29Z",
             "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"__typename": "CheckRun", "workflowName": "Flutter CI", "name": "Tests (shard 0)",
             "startedAt": "2026-11-30T09:00:00Z", "completedAt": "2026-11-30T09:20:00Z",
             "status": "COMPLETED", "conclusion": "SUCCESS"},
        ]
        res = pr_watch.classify_checks(rollup)
        self.assertEqual(res["total"], 2)
        self.assertEqual(res["failed"], [])
        self.assertTrue(res["all_green"])
        self.assertTrue(res["tech_all_green"])

    def test_extract_reviews_ignores_pr_author_self_comments(self) -> None:
        reviews = [
            {"id": 100, "user": {"login": "reviewer-a"}, "state": "CHANGES_REQUESTED", "commit_id": "aaa"},
            {"id": 101, "user": {"login": "dev-user"}, "state": "COMMENTED", "commit_id": "aaa"},
        ]
        info = pr_watch.extract_reviews_for_head(reviews, [], "aaa", pr_author="dev-user")
        self.assertEqual(info["latest_human_review"]["user"], "reviewer-a")
        self.assertEqual(info["latest_human_review"]["id"], 100)

    def test_scout_denoising_silences_push_behind_and_preapproval_flow_noise(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.object(pr_watch, "GOVERNANCE_CHECK_NAMES", frozenset({"team flow"})):
            sd = Path(td)
            pr_watch.scout_watchlist_add(
                "demo-proj", "example-org/demo-app", 848, label="B6", state_dir=sd,
            )
            base = {
                "state": "OPEN", "head_sha": "aaa111", "mergeable": "MERGEABLE",
                "merge_state": "BLOCKED", "baseline_behind": False,
                "review_decision": "CHANGES_REQUESTED",
                "checks": {
                    "all_settled": True, "all_green": False, "tech_all_green": True,
                    "failed": [{"name": "Team Flow"}], "tech_failed": [],
                },
                "coderabbit_review": {"state": "CHANGES_REQUESTED"},
                "latest_human_review": {"id": 50, "user": "reviewer-a", "state": "CHANGES_REQUESTED"},
            }
            with mock.patch.object(pr_watch, "probe_pr", return_value=base):
                pr_watch.scout_check("demo-proj", seed=True, auto_discover=False, state_dir=sd, emit_events=False)

            behind = {**base, "baseline_behind": True, "merge_state": "BEHIND"}
            with mock.patch.object(pr_watch, "probe_pr", return_value=behind):
                r_behind = pr_watch.scout_check("demo-proj", auto_discover=False, state_dir=sd, emit_events=False)
            self.assertFalse(r_behind["changed"])

            pushed = {
                **behind,
                "head_sha": "bbb222",
                "checks": {
                    "all_settled": False, "all_green": False, "tech_all_green": False,
                    "failed": [{"name": "Team Flow"}], "tech_failed": [],
                },
                "coderabbit_review": None,
            }
            with mock.patch.object(pr_watch, "probe_pr", return_value=pushed):
                r_push = pr_watch.scout_check("demo-proj", auto_discover=False, state_dir=sd, emit_events=False)
            self.assertFalse(r_push["changed"])

            tech_fail = {
                **pushed,
                "checks": {
                    "all_settled": False, "all_green": False, "tech_all_green": False,
                    "failed": [{"name": "Team Flow"}, {"name": "Tests (shard 4)"}],
                    "tech_failed": [{"name": "Tests (shard 4)"}],
                },
            }
            with mock.patch.object(pr_watch, "probe_pr", return_value=tech_fail):
                r_fail = pr_watch.scout_check("demo-proj", auto_discover=False, state_dir=sd, emit_events=False)
            self.assertTrue(r_fail["changed"])
            self.assertIn("tech_failed_checks", r_fail["changes"][0]["changed_fields"])

            approved = {
                **tech_fail,
                "review_decision": "APPROVED",
                "checks": {
                    "all_settled": True, "all_green": False, "tech_all_green": True,
                    "failed": [{"name": "Team Flow"}], "tech_failed": [],
                },
                "latest_human_review": {"id": 99, "user": "reviewer-a", "state": "APPROVED"},
            }
            with mock.patch.object(pr_watch, "probe_pr", return_value=approved):
                r_app = pr_watch.scout_check("demo-proj", auto_discover=False, state_dir=sd, emit_events=False)
            self.assertTrue(r_app["changed"])
            fields = r_app["changes"][0]["changed_fields"]
            self.assertIn("review_decision", fields)
            self.assertIn("latest_human_review_id", fields)
            self.assertIn("governance_flow_failed", fields)

            conflict = {**approved, "mergeable": "CONFLICTING"}
            with mock.patch.object(pr_watch, "probe_pr", return_value=conflict):
                r_conf = pr_watch.scout_check("demo-proj", auto_discover=False, state_dir=sd, emit_events=False)
            self.assertTrue(r_conf["changed"])
            self.assertEqual(r_conf["changes"][0]["changed_fields"], ["mergeable"])

    def test_scout_notify_controller_queues_on_busy_and_flushes_next_tick(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sd = Path(td)
            pr_watch.scout_watchlist_add(
                "demo-proj", "example-org/demo-app", 891, label="4455", state_dir=sd,
            )
            base = {
                "state": "OPEN", "head_sha": "aaa", "mergeable": "MERGEABLE",
                "merge_state": "BLOCKED", "baseline_behind": False,
                "review_decision": "CHANGES_REQUESTED",
                "checks": {"all_settled": True, "all_green": True, "tech_all_green": True, "failed": [], "tech_failed": []},
                "coderabbit_review": None,
                "latest_human_review": {"id": 10, "user": "reviewer-a", "state": "CHANGES_REQUESTED"},
            }
            with mock.patch.object(pr_watch, "probe_pr", return_value=base):
                pr_watch.scout_check("demo-proj", seed=True, auto_discover=False, state_dir=sd, emit_events=False)

            new_rev = {**base, "latest_human_review": {"id": 20, "user": "reviewer-a", "state": "CHANGES_REQUESTED"}}
            delivered = []
            # Controller busy on first tick -> queued!
            with mock.patch.object(pr_watch, "probe_pr", return_value=new_rev):
                r1 = pr_watch.scout_check(
                    "demo-proj", auto_discover=False, state_dir=sd, emit_events=False,
                    notify_controller=True, notify_fn=lambda _p, _m: False,
                )
            self.assertTrue(r1["changed"])
            self.assertFalse(r1["controller_notified"])
            self.assertTrue((sd / "scout-pending-controller.json").exists())

            # Next tick no new delta, controller now ready -> flushed deterministically!
            with mock.patch.object(pr_watch, "probe_pr", return_value=new_rev):
                r2 = pr_watch.scout_check(
                    "demo-proj", auto_discover=False, state_dir=sd, emit_events=False,
                    notify_controller=True, notify_fn=lambda _p, m: (delivered.append(m) or True),
                )
            self.assertFalse(r2["changed"])
            self.assertTrue(r2["flushed_pending_controller_notice"])
            self.assertEqual(len(delivered), 1)
            self.assertIn("#891", delivered[0])
            self.assertIn("id=20", delivered[0])
            self.assertFalse((sd / "scout-pending-controller.json").exists())

    def test_worker_done_emit_wakes_controller_via_list_seats(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sd = Path(td)
            args = argparse.Namespace(
                action="emit",
                project="demo-proj",
                type="worker.done",
                payload=json.dumps({"scope_sha": "abcdef1234567890", "report": "/tmp/r.md"}),
                task_id="task-x",
                seat_id="writer-1",
                dedupe_id="d1",
            )
            queued = []
            flushed = []
            with mock.patch.object(ops.events, "emit_event", return_value={"id": "e1", "iso_time": "2026-11-30T22:00:00+08:00"}), \
                 mock.patch.object(ops.config, "STATE_ROOT", sd), \
                 mock.patch.object(ops.seats, "list_seats", return_value=[{"seat_id": "controller", "mode": "orca"}]) as ls_m, \
                 mock.patch.object(ops.pr_watch, "_queue_controller_notice", side_effect=lambda d, ts, m: queued.append((d, ts, m))), \
                 mock.patch.object(ops.pr_watch, "_flush_pending_controller_notices", side_effect=lambda p, d: flushed.append((p, d)) or True), \
                 contextlib.redirect_stdout(io.StringIO()):
                rc = ops.cmd_event(args)
            self.assertEqual(rc, ops.RC_OK)
            ls_m.assert_called_once_with("demo-proj")
            self.assertEqual(len(queued), 1)
            self.assertIn("[worker.done] seat=writer-1 task=task-x", queued[0][2])
            self.assertEqual(flushed, [("demo-proj", sd / "demo-proj")])

    def test_scout_skips_coderabbit_noise_and_supersedes_stale_pr_alerts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sd = Path(td)
            pr_watch.scout_watchlist_add(
                "demo-proj", "example-org/demo-app", 834, label="B2", state_dir=sd,
            )
            base = {
                "state": "OPEN", "head_sha": "aaa", "mergeable": "MERGEABLE",
                "merge_state": "BLOCKED", "baseline_behind": False,
                "review_decision": "CHANGES_REQUESTED",
                "checks": {"all_settled": True, "all_green": False, "tech_all_green": False, "failed": [], "tech_failed": []},
                "coderabbit_review": None,
                "latest_human_review": {"id": 10, "user": "reviewer-a", "state": "CHANGES_REQUESTED"},
            }
            with mock.patch.object(pr_watch, "probe_pr", return_value=base):
                pr_watch.scout_check("demo-proj", seed=True, auto_discover=False, state_dir=sd, emit_events=False)

            # 1. Pure CodeRabbit review change -> updates delta for scout chat, NEVER wakes controller
            cr_only = {**base, "coderabbit_review": {"id": 99, "state": "CHANGES_REQUESTED"}}
            sent = []
            with mock.patch.object(pr_watch, "probe_pr", return_value=cr_only):
                r_cr = pr_watch.scout_check(
                    "demo-proj", auto_discover=False, state_dir=sd, emit_events=False,
                    notify_controller=True, notify_fn=lambda _p, m: (sent.append(m) or True),
                )
            self.assertTrue(r_cr["changed"])
            self.assertEqual(sent, [])
            self.assertIn("example-org/demo-app#834", r_cr["controller_skipped_noise"])

            # 2. Stale CI-failed queued while controller busy is superseded by later CI-green for same PR #834
            ci_red = {
                **cr_only,
                "checks": {"all_settled": True, "all_green": False, "tech_all_green": False,
                           "failed": [{"name": "Tests (shard 4)"}], "tech_failed": [{"name": "Tests (shard 4)"}]},
            }
            with mock.patch.object(pr_watch, "probe_pr", return_value=ci_red):
                pr_watch.scout_check(
                    "demo-proj", auto_discover=False, state_dir=sd, emit_events=False,
                    notify_controller=True, notify_fn=lambda _p, _m: False,
                )
            ci_green = {
                **cr_only,
                "checks": {"all_settled": True, "all_green": False, "tech_all_green": True,
                           "failed": [{"name": "Team Flow"}], "tech_failed": []},
            }
            with mock.patch.object(pr_watch, "probe_pr", return_value=ci_green):
                pr_watch.scout_check(
                    "demo-proj", auto_discover=False, state_dir=sd, emit_events=False,
                    notify_controller=True, notify_fn=lambda _p, m: (sent.append(m) or True),
                )
            self.assertEqual(len(sent), 1)
            self.assertIn("技术CI全绿", sent[0])
            self.assertNotIn("shard 4", sent[0])


if __name__ == "__main__":
    unittest.main()
