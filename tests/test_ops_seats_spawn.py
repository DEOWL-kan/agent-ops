"""Unit tests for Orca seat spawn launch_dir anchoring (prevents repeated workspace trust overlays)."""
from __future__ import annotations

import json
import os
import shlex
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import seats


class TestNativeLaunch(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(seats.config, "STATE_ROOT", root))
        self.cmd = self.enterContext(mock.patch.object(seats, "_run_cmd"))

    def spawn(self, **opts):
        return seats.spawn_orca_seat("w", "demo-proj", driver="launch", prompt="任务\n$HOME",
                                     **{"preset": "writer", "worktree_id": "wt", **opts})

    def test_model_and_effort(self):
        agy = "antigravity"
        for model, agent, effort, base in (
            ("gemini-4-neon-xhigh", agy, "xhigh", None),
            ("gemini-4-hydrogen-xhigh", agy, "xhigh", None),
            ("gemini-pro-orchestrator", agy, "high", None),
            ("gemini-pro-orchestrator-neon", agy, "high", None),
            ("gemini-pro-orchestrator-argon", agy, "high", None),
            ("gemini-4-neon-low", agy, "low", "gemini-4-neon"),
            ("gemini-4-carbon-high", agy, "high", "gemini-4-carbon"),
            ("gemini-4-hydrogen-high", agy, "high", "gemini-4-hydrogen"),
            ("claude-opus-5-5-medium", agy, "medium", "claude-opus-5-5"),
            ("claude-opus-5-5", "claude", "high", "claude-opus-5-5"),
            ("gpt-6.3-astra", "codex", "high", "gpt-6.3-astra"),
        ):
            with self.subTest(model=model):
                plan = self.spawn(model=model, dry_run=True, focus=True, retry_launch="op")
                self.assertEqual((plan["model"], plan["effort"]), (model, effort))
                flags = [base, "--effort", effort] if base else [model]
                self.assertEqual(plan["launch_argv"], [
                    "orca", "agent", "launch", "--agent", agent, "--surface", "terminal", "--worktree",
                    "id:wt", "--model", *flags, "--prompt", "任务\n$HOME",
                    "--focus", "--retry-launch", "op", "--json"])
        self.cmd.assert_not_called()

    def test_shell_locks(self):
        plan = seats.spawn_orca_seat("w", "demo-proj", dry_run=True)
        self.assertEqual((plan["driver"], plan["effective_driver"], plan["launch_argv"]), ("shell", "shell", []))
        for opts in (dict(preset="codex-research"), dict(skip_permissions=False), dict(replacing={"handle": "old"})):
            with self.subTest(opts=opts):
                plan = self.spawn(dry_run=True, **opts)
                self.assertEqual((plan["driver"], plan["effective_driver"], plan["launch_argv"]), ("launch", "shell", []))
                self.assertTrue(plan["driver_fallback_reason"])
                self.assertIn("AGENT_OPS_SEAT=", plan["command"])
                refused = self.spawn(retry_launch="op", **opts)
                self.assertEqual(refused["error"], "cannot replay a launch via shell")
                self.assertEqual(self.spawn(dry_run=True, retry_launch="op", **opts), refused)
        self.cmd.assert_not_called()

    def test_readonly_shell_execution(self):
        self.cmd.return_value = (0, '{"result":{"terminal":{"handle":"term_ro"}}}', "")
        self.assertTrue(self.spawn(preset="codex-research")["spawned"])
        argv = self.cmd.call_args.args[0]
        self.assertEqual(argv[:3], ["orca", "terminal", "create"])
        self.assertIn("-s read-only -a never", argv[argv.index("--command")+1])

    def test_native_limits_and_readonly_alias(self):
        base, full = "gemini-4-neon", "gemini-4-neon-xhigh"
        for model, ban in ((full, base), (base, full)):
            self.assertRaises(ValueError, self.spawn, model=model, effort="xhigh", limits={"exclude_models": [ban]})
        self.assertRaises(ValueError, self.spawn, model="gemini-4-carbon-high", effort="xhigh")
        spec = seats.get_seat_preset("codex-research")
        with mock.patch.object(seats, "get_seat_preset", return_value=spec):
            self.assertEqual(self.spawn(preset="custom", dry_run=True)["effective_driver"], "shell")
        self.cmd.assert_not_called()

    def test_native_terminal_receipt(self):
        self.cmd.return_value = (0, '{"ok":true,"result":{"terminal":{"handle":"term_ok","orcaSessionId":"sid"}}}', "")
        result = self.spawn()
        self.assertEqual((result["spawned"], result["handle"], result["orca_session_id"]), (True, "term_ok", "sid"))

    def test_registration_error_keeps_replay_id(self):
        self.cmd.return_value = (0, '{"ok":true,"result":{"handle":"term_ok","operationId":"op"}}', "")
        with mock.patch.object(seats, "_save_registry", side_effect=OSError("disk full")):
            result = self.spawn()
        self.assertEqual((result["spawned"], result["retry_launch"], result["handle"]), (False, "op", "term_ok"))
        self.assertIn("disk full", result["error"])
        self.cmd.assert_called_once()

    def test_claude_optional_effort(self):
        spec = dict(provider="claude", model="opus", title="design")
        with mock.patch.object(seats, "get_seat_preset", return_value=spec):
            argv = self.spawn(dry_run=True)["launch_argv"]
            self.assertEqual(argv[3:5], ["--agent", "claude"])
            self.assertNotIn("--effort", argv)
            for limits in ({"provider": "AGY"}, {"exclude_providers": ["claude"]}):
                self.assertRaises(ValueError, self.spawn, limits=limits, dry_run=True)
        with self.assertRaises(ValueError):
            self.spawn(model="claude-opus-5-5", limits={"exclude_models": ["claude-opus-5-5-high"]})

    def test_native_replay_and_registration(self):
        self.cmd.side_effect = [
            (1, '{"ok":false,"error":{"message":"unknown","data":{"operationId":"op"}}}', ""),
            (0, json.dumps({"ok": True, "result": {"outcome": {"kind": "terminal", "handle": "term_a"},
                           "worktreeId": "wt", "orcaSessionId": "orca_session_id:abc"}}), "")]
        first = self.spawn()
        self.assertEqual((first["spawned"], first["retry_launch"]), (False, "op"))
        self.assertEqual(seats._load_registry("demo-proj"), {})
        self.assertTrue(self.spawn(retry_launch=first["retry_launch"])["spawned"])
        original, replay = [call.args[0] for call in self.cmd.call_args_list]
        self.assertEqual(original, first["launch_argv"])
        self.assertEqual(replay, original[:-1] + ["--retry-launch", "op", "--json"])
        row = seats.resolve_seat("w", "demo-proj")
        self.assertEqual((row["handle"], row["driver"], row["orca_session_id"]), ("term_a", "launch", "abc"))

    def test_no_blind_retry(self):
        for rc, out in ((124, ""), (0, "bad"), (0, '{"ok":false,"result":{"handle":"term_bad"}}'),
                        (0, '{"ok":true,"result":{"outcome":{"kind":"structured","handle":"chat"}}}')):
            self.cmd.return_value = (rc, out, "")
            result = self.spawn(retry_launch="op", worktree_id="")
            self.assertEqual((result["spawned"], result["retry_launch"]), (False, "op"))
            self.assertTrue(result["error"])
            self.cmd.assert_called_once_with(result["launch_argv"], timeout=mock.ANY)
            self.cmd.reset_mock()
        self.assertEqual(seats._load_registry("demo-proj"), {})


class TestSeatSpawnLaunchDir(unittest.TestCase):
    def test_codex_double_chevron_rotation_only_accepts_an_idle_composer(self):
        idle = "» Ask Codex to do anything\n  GPT-6.3-Astra ultra · ~/demo-proj · Context 54% used\n  ← for agents · ? for shortcuts"
        seat = {"handle": "term_codex_test"}
        with mock.patch.object(seats, "read_screen", return_value=(idle, "")):
            self.assertIsNotNone(seats._rotation_frame(seat, 0))
        for txt in ("» 未发出的输入", "» 刚刚发出\n" + idle, "1 queued message\n" + idle,
                    "Working (esc to interrupt)\n" + idle, "» ordinary prose"):
            with self.subTest(txt=txt), mock.patch.object(seats, "read_screen", return_value=(txt, "")):
                self.assertIsNone(seats._rotation_frame(seat, 0))
        self.assertTrue(seats._pending_input("» 未发出的输入"))

    def test_workspace_network_is_scoped_to_project_codex_presets(self):
        flag = "sandbox_workspace_write.network_access=true"
        root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "app"
        cfg = {"root": str(root), "codex_delegation": {
            "workspace_write_network_presets": ["design", "writer", "codex-backend", "codex-state", "codex-research"]}}
        self.enterContext(mock.patch.object(seats.config, "load_project_config", return_value=cfg))

        def command(preset="design", **opts):
            plan = seats.spawn_orca_seat("sample", "demo-proj", preset=preset, dry_run=True,
                                         **{"workdir": str(root / "sub dir"), "skip_permissions": False, **opts})
            return shlex.split(plan["command"])

        for preset in ("design", "writer", "codex-backend", "codex-state"):
            with self.subTest(preset=preset):
                argv = command(preset, model="gpt-6.3-astra", driver="launch")
                self.assertEqual(argv[argv.index("-s"):argv.index("-s")+4], ["-s", "workspace-write", "-a", "never"])
                self.assertEqual(argv.count(flag), 1)
                self.assertEqual(argv[argv.index(flag)-1], "-c")
                self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", argv)
        self.assertNotIn(flag, command("codex-research"))
        self.assertNotIn(flag, command("codex-test"))
        self.assertNotIn(flag, command("writer"))  # AGY
        self.assertNotIn(flag, command(skip_permissions=True))
        self.assertNotIn(flag, command(workdir=str(root.parent / "app-other")))
        cfg["codex_delegation"]["workspace_write_network_presets"] = "design"
        self.assertNotIn(flag, command())
        del cfg["codex_delegation"]
        self.assertNotIn(flag, command())

    def test_network_enabled_rotation_preserves_restricted_codex_seat(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        cfg = {"root": root, "codex_delegation": {"workspace_write_network_presets": ["design"]}}
        old = dict(seat_id="design-3", handle="term_old", preset="design", provider="codex",
                   sandbox="workspace-write", skip_permissions=False, workdir=root, model="gpt-6.3-astra")
        with mock.patch.object(seats, "resolve_seat", return_value=old), \
             mock.patch.object(seats.config, "load_project_config", return_value=cfg):
            cmd = seats.rotate_orca_seat("design-3", "demo-proj", dry_run=True)["command"]
            self.assertIn("-s workspace-write -a never", cmd)
            self.assertIn("-c sandbox_workspace_write.network_access=true", cmd)
            self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", cmd)
            old["skip_permissions"] = True
            self.assertIn("--dangerously-bypass-approvals-and-sandbox",
                          seats.rotate_orca_seat("design-3", "demo-proj", dry_run=True)["command"])

    def test_controller_override_preserves_orchestrator_ids(self):
        old = dict(seat_id="controller", handle="term_old", model="gemini-4-neon-xhigh", effort="xhigh")
        with mock.patch.object(seats, "resolve_seat", return_value=old):
            for suffix in ("", "-neon", "-argon"):
                model = "gemini-pro-orchestrator" + suffix
                for effort in ("", "high"):
                    with self.subTest(model=model, effort=effort):
                        result = seats.rotate_orca_seat("controller", dry_run=True, model=model, effort=effort)
                        self.assertEqual((result["model"], result["effort"]), (model, "high"))

    def test_controller_rotation_restores_routed_model_and_tier(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(seats.config, "STATE_ROOT", Path(tmp)), \
             mock.patch.dict(os.environ, {"AGENT_OPS_STATE_DIR": tmp}), mock.patch("events.emit_event"), \
             mock.patch.object(seats, "read_screen", return_value=("❯ ", "")), \
             mock.patch.object(seats, "_run_cmd", side_effect=[
                 (0, '{"result":{"terminal":{"handle":"term_new"}}}', ""), (0, "", "")]):
            seats.register_seat("controller", "orca", "term_old", project_id="demo-proj", workdir=tmp,
                                worktree_id="wt", model="gemini-4-neon-high", effort="high", tier="M")
            self.assertTrue(seats.rotate_orca_seat("controller", "demo-proj")["spawned"])
            result = seats.resolve_seat("controller", "demo-proj")
            self.assertEqual((result["model"], result["effort"], result["tier"]), ("gemini-4-neon-xhigh", "xhigh", "L"))

    def test_rotation_respects_bans_overrides_and_ordinary_seats(self):
        old = dict(seat_id="controller", handle="term_old", model="gemini-4-neon-high", effort="high")
        with mock.patch.object(seats, "resolve_seat", return_value=old):
            rotate = seats.rotate_orca_seat
            limits = {"exclude_models": ["gemini-4-neon-xhigh"]}
            self.assertEqual(rotate("controller", dry_run=True, limits=limits)["model"], old["model"])
            with self.assertRaises(ValueError):
                rotate("controller", dry_run=True, effort="xhigh", limits=limits)
            explicit = rotate("controller", dry_run=True, model="gemini-4-carbon-high", effort="high")
            self.assertEqual((explicit["model"], explicit["effort"]), ("gemini-4-carbon-high", "high"))
            old["seat_id"] = "writer"
            self.assertEqual(rotate("writer", dry_run=True)["model"], old["model"])

    def test_subworktree_launches_from_trusted_project_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "demo-proj")
            wt = os.path.join(root, "tasks", "task-a", "flutter-wt")
            os.makedirs(wt)
            with mock.patch.object(seats.config, "load_project_config", return_value={"root": root}):
                plan = seats.spawn_orca_seat(
                    seat_id="w-sub",
                    project_id="demo-proj",
                    preset="writer",
                    workdir=wt,
                    prompt="请执行任务",
                    dry_run=True,
                )
            self.assertEqual(plan["workdir"], wt)
            self.assertEqual(plan["launch_dir"], os.path.realpath(root))
            self.assertIn(f"cd {os.path.realpath(root)} && ", plan["command"])
            self.assertIn(f"AGENT_OPS_WORKDIR={wt}", plan["command"])
            self.assertIn("【目标工作区】", plan["command"])
            self.assertIn(wt, plan["command"])

    def test_prefix_sibling_not_anchored_to_project_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "demo-proj")
            sibling = os.path.join(tmp, "demo-proj-other", "wt")
            os.makedirs(root)
            os.makedirs(sibling)
            with mock.patch.object(seats.config, "load_project_config", return_value={"root": root}):
                plan = seats.spawn_orca_seat(
                    seat_id="w-sib",
                    project_id="demo-proj",
                    preset="writer",
                    workdir=sibling,
                    prompt="请执行任务",
                    dry_run=True,
                )
            self.assertEqual(plan["launch_dir"], sibling)
            self.assertIn(f"cd {sibling} && ", plan["command"])
            self.assertNotIn("【目标工作区】", plan["command"])

    def test_project_root_workdir_does_not_inject_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "demo-proj")
            os.makedirs(root)
            with mock.patch.object(seats.config, "load_project_config", return_value={"root": root}):
                plan = seats.spawn_orca_seat(
                    seat_id="w-root",
                    project_id="demo-proj",
                    preset="writer",
                    workdir=root,
                    prompt="请执行任务",
                    dry_run=True,
                )
            self.assertEqual(plan["launch_dir"], os.path.realpath(root))
            self.assertNotIn("【目标工作区】", plan["command"])


class TestAutoRotateProjectDiscovery(unittest.TestCase):
    def test_all_project_ids_reads_configured_projects(self) -> None:
        with mock.patch.object(seats.config, "list_projects", return_value=[{"id": "proj-a"}, {"id": "proj-b"}]):
            ids = seats._all_project_ids()
        self.assertIn("proj-a", ids)
        self.assertIn("proj-b", ids)

    def test_auto_rotate_patrol_discovers_non_default_project_by_handle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            telem_dir = os.path.join(tmp, "telemetry")
            os.makedirs(telem_dir)
            handle = "term_gh_12345678"
            with open(os.path.join(telem_dir, f".auto-rotate-{handle}.json"), "w", encoding="utf-8") as f:
                import json
                json.dump({"phase": "flushed_ready_to_rotate", "ts": 1000.0, "handle": handle}, f)

            fake_seat = {
                "seat_id": "controller-side",
                "mode": "orca",
                "handle": handle,
                "title": "Side Project 总控席",
                "workdir": "/tmp/side-proj",
            }
            with mock.patch.dict(os.environ, {"AGENT_OPS_STATE_DIR": tmp}), \
                 mock.patch.object(seats, "_all_project_ids", return_value=["demo-proj", "side-proj", "github-project"]), \
                 mock.patch.object(seats, "list_seats", side_effect=lambda p: [fake_seat] if p == "github-project" else []), \
                 mock.patch.object(seats, "probe_seat", return_value={"state": seats.READY_FOR_INPUT, "has_background_task": False, "needs_rotation_on_screen": True}), \
                 mock.patch.object(seats, "rotate_orca_seat", return_value={"spawned": False, "dry_run": True}) as rot_mock:
                acts = seats.auto_rotate_patrol(project_id=None, handle_filter=handle, dry_run=True)

            self.assertEqual(len(acts), 1)
            self.assertEqual(acts[0]["project_id"], "github-project")
            self.assertEqual(acts[0]["action"], "auto_rotated")
            rot_mock.assert_called_once()

    def test_auto_rotate_patrol_adopts_unregistered_manual_handle_in_same_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            telem_dir = os.path.join(tmp, "telemetry")
            os.makedirs(telem_dir)
            old_h = "term_old_00000001"
            new_h = "term_new_00000002"
            wt_id = "wt::github-project::ws-1"
            with open(os.path.join(telem_dir, f".auto-rotate-{new_h}.json"), "w", encoding="utf-8") as f:
                import json
                json.dump({"phase": "flushed_ready_to_rotate", "ts": 1000.0, "handle": new_h}, f)

            stale_seat = {
                "seat_id": "controller-side",
                "mode": "orca",
                "handle": old_h,
                "title": "Side Project 总控席",
                "preset": "writer",
                "model": "gemini-4-neon-xhigh",
                "effort": "xhigh",
                "worktree_id": wt_id,
                "workdir": "/tmp/side-proj",
            }
            with mock.patch.dict(os.environ, {"AGENT_OPS_STATE_DIR": tmp}), \
                 mock.patch.object(seats, "_all_project_ids", return_value=["demo-proj", "side-proj", "github-project"]), \
                 mock.patch.object(seats.config, "list_projects", return_value=[{"id": "github-project", "root": "/tmp/side-proj"}]), \
                 mock.patch.object(seats, "list_seats", side_effect=lambda p: [stale_seat] if p == "github-project" else []), \
                 mock.patch.object(seats, "_lookup_orca_terminal_meta", return_value={"worktree_id": wt_id, "workdir": "/tmp/side-proj"}), \
                 mock.patch.object(seats, "probe_seat", return_value={"state": seats.READY_FOR_INPUT, "has_background_task": False, "needs_rotation_on_screen": True}), \
                 mock.patch.object(seats, "rotate_orca_seat", return_value={"spawned": False, "dry_run": True}) as rot_mock:
                acts = seats.auto_rotate_patrol(project_id=None, handle_filter=new_h, dry_run=True)

            self.assertEqual(len(acts), 1)
            self.assertEqual(acts[0]["project_id"], "github-project")
            self.assertEqual(acts[0]["seat_id"], "controller-side")
            self.assertEqual(acts[0]["old_handle"], new_h)
            self.assertEqual(acts[0]["action"], "auto_rotated")
            rot_mock.assert_called_once()


class TestAutoRotateConcurrencyLock(unittest.TestCase):
    def test_concurrent_auto_rotate_patrol_rotates_same_handle_only_once(self) -> None:
        import json
        import threading
        import time

        with tempfile.TemporaryDirectory() as tmp:
            telem_dir = os.path.join(tmp, "telemetry")
            os.makedirs(telem_dir)
            handle = "term_ctrl_race_001"
            ar_file = os.path.join(telem_dir, f".auto-rotate-{handle}.json")
            with open(ar_file, "w", encoding="utf-8") as f:
                json.dump({"phase": "flushed_ready_to_rotate", "ts": 1000.0, "handle": handle}, f)

            fake_seat = {
                "seat_id": "controller",
                "mode": "orca",
                "handle": handle,
                "title": "总控 · demo-proj",
                "workdir": "/tmp/demo-ws",
            }
            barrier = threading.Barrier(4)
            results = []
            res_lock = threading.Lock()
            rotate_calls = []

            def fake_rotate(**kwargs):
                time.sleep(0.08)
                with res_lock:
                    rotate_calls.append(kwargs)
                return {"spawned": True, "handle": f"term_new_{len(rotate_calls)}"}

            def worker():
                barrier.wait()
                acts = seats.auto_rotate_patrol(
                    project_id="demo-proj",
                    seat_filter="controller",
                    include_controller=True,
                    dry_run=False,
                )
                with res_lock:
                    results.append(acts)

            real_sleep = time.sleep
            with mock.patch.dict(os.environ, {"AGENT_OPS_STATE_DIR": tmp}), \
                 mock.patch.object(seats, "list_seats", return_value=[fake_seat]), \
                 mock.patch.object(seats, "probe_seat", return_value={"state": seats.READY_FOR_INPUT, "has_background_task": False, "needs_rotation_on_screen": True}), \
                 mock.patch.object(seats.time, "sleep", side_effect=lambda _: real_sleep(0.03)), \
                 mock.patch.object(seats, "rotate_orca_seat", side_effect=fake_rotate):
                threads = [threading.Thread(target=worker) for _ in range(4)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=10)

            self.assertEqual(len(rotate_calls), 1, f"并发换窗必须严格只触发 1 次，实际 {len(rotate_calls)} 次：{results}")
            flat_actions = [a.get("action") for group in results for a in group]
            self.assertEqual(flat_actions.count("auto_rotated"), 1)
            with open(ar_file, "r", encoding="utf-8") as f:
                self.assertEqual(json.load(f).get("phase"), "rotated")

    def test_failed_spawn_reverts_phase_for_retry(self) -> None:
        import json

        with tempfile.TemporaryDirectory() as tmp:
            telem_dir = os.path.join(tmp, "telemetry")
            os.makedirs(telem_dir)
            handle = "term_ctrl_retry_001"
            ar_file = os.path.join(telem_dir, f".auto-rotate-{handle}.json")
            with open(ar_file, "w", encoding="utf-8") as f:
                json.dump({"phase": "flushed_ready_to_rotate", "ts": 1000.0, "handle": handle}, f)

            fake_seat = {
                "seat_id": "controller",
                "mode": "orca",
                "handle": handle,
                "title": "总控 · demo-proj",
                "workdir": "/tmp/demo-ws",
            }
            with mock.patch.dict(os.environ, {"AGENT_OPS_STATE_DIR": tmp}), \
                 mock.patch.object(seats, "list_seats", return_value=[fake_seat]), \
                 mock.patch.object(seats, "probe_seat", return_value={"state": seats.READY_FOR_INPUT, "has_background_task": False, "needs_rotation_on_screen": True}), \
                 mock.patch.object(seats.time, "sleep", return_value=None), \
                 mock.patch.object(seats, "rotate_orca_seat", return_value={"spawned": False, "error": "orca_busy"}):
                acts = seats.auto_rotate_patrol(
                    project_id="demo-proj",
                    seat_filter="controller",
                    include_controller=True,
                    dry_run=False,
                )

            self.assertEqual(len(acts), 1)
            self.assertEqual(acts[0]["action"], "rotate_failed")
            with open(ar_file, "r", encoding="utf-8") as f:
                self.assertEqual(json.load(f).get("phase"), "flushed_ready_to_rotate")


class TestAutoRotateStaleTelemetryIsolation(unittest.TestCase):
    def test_stale_telemetry_with_old_handle_does_not_trigger_rotation_for_new_handle(self) -> None:
        import json
        import time

        with tempfile.TemporaryDirectory() as tmp:
            telem_dir = os.path.join(tmp, "telemetry")
            os.makedirs(telem_dir)
            stale_fp = os.path.join(telem_dir, "agy-old-session-001.json")
            with open(stale_fp, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "session_id": "old-session-001",
                        "seat_id": "b2typo-discuss",
                        "orca_terminal_handle": "term_old_closed_111",
                        "needs_rotation": True,
                        "updated_epoch": time.time(),
                    },
                    f,
                )
            current_seat = {
                "seat_id": "b2typo-discuss",
                "mode": "orca",
                "handle": "term_new_fresh_222",
                "registered_at": time.time(),
            }
            self.assertFalse(seats._seat_needs_rotation_from_telem(current_seat, telem_dir))

    def test_live_telemetry_with_matching_handle_still_triggers_rotation(self) -> None:
        import json
        import time

        with tempfile.TemporaryDirectory() as tmp:
            telem_dir = os.path.join(tmp, "telemetry")
            os.makedirs(telem_dir)
            live_fp = os.path.join(telem_dir, "agy-live-session-002.json")
            with open(live_fp, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "session_id": "live-session-002",
                        "seat_id": "b2typo-discuss",
                        "orca_terminal_handle": "term_live_333",
                        "needs_rotation": True,
                        "updated_epoch": time.time(),
                    },
                    f,
                )
            current_seat = {
                "seat_id": "b2typo-discuss",
                "mode": "orca",
                "handle": "term_live_333",
                "registered_at": time.time() + 10.0,  # even if re-registered later
            }
            self.assertTrue(seats._seat_needs_rotation_from_telem(current_seat, telem_dir))

    def test_legacy_telemetry_without_handle_respects_registered_at_and_freshness(self) -> None:
        import json
        import time

        now = time.time()
        with tempfile.TemporaryDirectory() as tmp:
            telem_dir = os.path.join(tmp, "telemetry")
            os.makedirs(telem_dir)
            old_fp = os.path.join(telem_dir, "agy-legacy-old.json")
            with open(old_fp, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "session_id": "legacy-old",
                        "seat_id": "b2typo-discuss",
                        "orca_terminal_handle": "",
                        "needs_rotation": True,
                        "updated_epoch": now - 120.0,
                    },
                    f,
                )
            seat = {
                "seat_id": "b2typo-discuss",
                "mode": "orca",
                "handle": "term_new_444",
                "registered_at": now - 30.0,
            }
            self.assertFalse(seats._seat_needs_rotation_from_telem(seat, telem_dir))

            fresh_fp = os.path.join(telem_dir, "agy-legacy-fresh.json")
            with open(fresh_fp, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "session_id": "legacy-fresh",
                        "seat_id": "b2typo-discuss",
                        "orca_terminal_handle": "",
                        "needs_rotation": True,
                        "updated_epoch": now - 5.0,
                    },
                    f,
                )
            self.assertTrue(seats._seat_needs_rotation_from_telem(seat, telem_dir))

    @mock.patch.object(seats, "list_orca_agents", return_value=[])
    def test_needs_rotation_on_screen_ignores_flush_prompt_and_matches_statusline(self, _agents) -> None:
        fake_seat = {"seat_id": "b2typo-discuss", "mode": "orca", "handle": "term_scr_1"}
        prompt_echo_screen = "\n".join(
            [
                "> ⚠️ [总控自动换窗落盘] 当前窗口上下文已达换窗线（⛔建议换新窗）。",
                "已落盘完毕。",
                "> ",
                "? for shortcuts   auto · Gemini 4 Neon · high",
                "ctx 83K/1048K (9%) | ⚡ 77.0 tok/s | 四池路由(G4/Opus5.5/GPT/6.2sol)",
            ]
        )
        with mock.patch.object(seats, "resolve_seat", return_value=fake_seat), \
             mock.patch.object(seats, "read_screen", return_value=(prompt_echo_screen, "")):
            res = seats.probe_seat("b2typo-discuss", "demo-proj")
        self.assertFalse(res["needs_rotation_on_screen"])

        real_alert_screen = "\n".join(
            [
                "Done.",
                "> ",
                "? for shortcuts   auto · Gemini 4 Neon · high",
                "ctx 468K/1048K (45%) ⛔建议换新窗 | ⚡ 65.0 tok/s | 四池路由(G4/Opus5.5/GPT/6.2sol)",
            ]
        )
        with mock.patch.object(seats, "resolve_seat", return_value=fake_seat), \
             mock.patch.object(seats, "read_screen", return_value=(real_alert_screen, "")):
            res2 = seats.probe_seat("b2typo-discuss", "demo-proj")
        self.assertTrue(res2["needs_rotation_on_screen"])

    def test_rotate_orca_seat_marks_old_handle_telemetry_rotated_out(self) -> None:
        import json
        import time

        with tempfile.TemporaryDirectory() as tmp:
            telem_dir = os.path.join(tmp, "telemetry")
            os.makedirs(telem_dir)
            old_fp = os.path.join(telem_dir, "agy-old-rot-1.json")
            with open(old_fp, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "session_id": "old-rot-1",
                        "seat_id": "b2typo-discuss",
                        "orca_terminal_handle": "term_old_901",
                        "needs_rotation": True,
                        "updated_epoch": time.time(),
                    },
                    f,
                )
            old_seat = {
                "seat_id": "b2typo-discuss",
                "mode": "orca",
                "handle": "term_old_901",
                "title": "B2 · 摘要排版讨论 (Neon)",
                "preset": "design",
                "model": "gemini-4-neon-high",
                "effort": "high",
                "workdir": "/tmp/demo-ws",
                "worktree_id": "wt_1",
            }
            import events as _events_mod

            with mock.patch.dict(os.environ, {"AGENT_OPS_STATE_DIR": tmp}), \
                 mock.patch.object(seats, "resolve_seat", return_value=old_seat), \
                 mock.patch.object(seats, "spawn_orca_seat", return_value={"spawned": True, "handle": "term_new_902"}), \
                 mock.patch.object(seats, "read_screen", return_value=("❯ ", "")), \
                 mock.patch.object(_events_mod, "emit_event"):
                res = seats.rotate_orca_seat("b2typo-discuss", project_id="demo-proj", close_old=True, dry_run=False)
            self.assertTrue(res.get("spawned"))
            with open(old_fp, "r", encoding="utf-8") as f:
                td = json.load(f)
            self.assertFalse(td.get("needs_rotation"))
            self.assertTrue(td.get("rotated_out"))


class TestCodexOrcaSeatPresets(unittest.TestCase):
    def test_spawn_codex_research_enforces_readonly_sandbox_and_rotates_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "demo-proj")
            os.makedirs(root)
            with mock.patch.object(seats.config, "load_project_config", return_value={"root": root}):
                plan_ro = seats.spawn_orca_seat(
                    seat_id="codex-triage-1",
                    project_id="demo-proj",
                    preset="codex-research",
                    workdir=root,
                    dry_run=True,
                    skip_permissions=True,
                )
                plan_be = seats.spawn_orca_seat(
                    seat_id="codex-be-1",
                    project_id="demo-proj",
                    preset="codex-backend",
                    workdir=root,
                    dry_run=True,
                    skip_permissions=True,
                )
            self.assertEqual((plan_ro["provider"], plan_ro["model"]), ("codex", "gpt-6.3-astra"))
            self.assertIn("codex --no-daemon -s read-only -a never -m gpt-6.3-astra", plan_ro["command"])
            self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", plan_ro["command"])

            self.assertEqual((plan_be["provider"], plan_be["model"]), ("codex", "gpt-6.3-astra"))
            self.assertIn("codex --no-daemon --dangerously-bypass-approvals-and-sandbox -m gpt-6.3-astra", plan_be["command"])

            fake_codex_seat = {
                "seat_id": "codex-be-1",
                "mode": "orca",
                "handle": "term_cx_1",
                "title": "开发席 · Codex 后端与逻辑",
                "preset": "codex-backend",
                "provider": "codex",
                "model": "gpt-6.2-sol",
                "effort": "high",
                "workdir": root,
                "worktree_id": "wt_cx",
            }
            with mock.patch.object(seats, "resolve_seat", return_value=fake_codex_seat), \
                 mock.patch.object(seats.config, "load_project_config", return_value={"root": root}):
                rot = seats.rotate_orca_seat("codex-be-1", project_id="demo-proj", dry_run=True)
            self.assertEqual((rot["provider"], rot["model"], rot["effort"]), ("codex", "gpt-6.2-sol", "high"))
            self.assertIn("codex --no-daemon", rot["command"])
            # Lean writer cold-start prompt: only tail 60 lines of progress.md, no full doc / agent-ops dump
            self.assertIn("末尾 60 行", rot["command"])
            self.assertIn("严禁通读历史全量", rot["command"])

    def test_rotate_design_seat_upgrades_sandbox_for_self_rotation_while_keeping_readonly_locked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "demo-proj")
            os.makedirs(root)
            for stored_skip in (False, None):
                design_seat = {
                    "seat_id": "design-web-redesign-2",
                    "mode": "orca",
                    "handle": "term_design_1",
                    "title": "Web 定稿 · 新窗口",
                    "preset": "design",
                    "provider": "codex",
                    "sandbox": "workspace-write",
                    "skip_permissions": stored_skip,
                    "model": "gpt-6.3-astra",
                    "effort": "high",
                    "workdir": root,
                    "worktree_id": "wt_design",
                }
                with mock.patch.object(seats, "resolve_seat", return_value=design_seat), \
                     mock.patch.object(seats.config, "load_project_config", return_value={"root": root}):
                    rot = seats.rotate_orca_seat("design-web-redesign-2", project_id="demo-proj", dry_run=True)
                self.assertIn("--dangerously-bypass-approvals-and-sandbox", rot["command"])
                self.assertNotIn("-s workspace-write", rot["command"])

            ro_seat = {
                "seat_id": "ro-research-1",
                "mode": "orca",
                "handle": "term_ro_1",
                "title": "调研席",
                "preset": "codex-research",
                "provider": "codex",
                "sandbox": "read-only",
                "skip_permissions": False,
                "model": "gpt-6.3-astra",
                "effort": "xhigh",
                "workdir": root,
                "worktree_id": "wt_ro",
            }
            with mock.patch.object(seats, "resolve_seat", return_value=ro_seat), \
                 mock.patch.object(seats.config, "load_project_config", return_value={"root": root}):
                rot_ro = seats.rotate_orca_seat("ro-research-1", project_id="demo-proj", dry_run=True)
            self.assertIn("-s read-only -a never", rot_ro["command"])
            self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", rot_ro["command"])

    def test_auto_rotate_cooldown_circuit_breaker_blocks_rapid_repeat(self) -> None:
        import json as _json
        import time as _time
        with tempfile.TemporaryDirectory() as td:
            telem_dir = os.path.join(td, "telemetry")
            os.makedirs(telem_dir, exist_ok=True)
            handle = "term_rapid_2"
            cd_file = seats._seat_cooldown_path(telem_dir, "demo-proj", "w1")
            with open(cd_file, "w", encoding="utf-8") as f:
                _json.dump({"seat_id": "w1", "project_id": "demo-proj", "last_rotated_at": _time.time() - 30.0, "new_handle": handle}, f)
            fake_seat = {"seat_id": "w1", "mode": "orca", "handle": handle, "title": "写席1", "workdir": td}
            probe_ok = {"state": seats.READY_FOR_INPUT, "has_background_task": False, "needs_rotation_on_screen": True}
            with mock.patch.dict(os.environ, {"AGENT_OPS_STATE_DIR": td}), \
                 mock.patch.object(seats, "list_seats", return_value=[fake_seat]), \
                 mock.patch.object(seats, "probe_seat", return_value=probe_ok), \
                 mock.patch.object(seats, "rotate_orca_seat") as rot_m, \
                 mock.patch.object(seats, "send_to_seat") as send_m:
                acts = seats.auto_rotate_patrol(project_id="demo-proj", handle_filter=handle, dry_run=True, cooldown_sec=300.0)
            self.assertEqual(len(acts), 1)
            self.assertEqual(acts[0]["action"], "cooldown_circuit_breaker")
            rot_m.assert_not_called()
            send_m.assert_not_called()

    def test_untargeted_patrol_leaves_flushed_controller_alone(self) -> None:
        import json as _json
        with tempfile.TemporaryDirectory() as td:
            telem_dir = os.path.join(td, "telemetry")
            os.makedirs(telem_dir, exist_ok=True)
            handle = "term_ctrl_flushed"
            ar_file = os.path.join(telem_dir, f".auto-rotate-{handle}.json")
            with open(ar_file, "w", encoding="utf-8") as f:
                _json.dump({"phase": "flushed_ready_to_rotate", "ts": 1000.0, "handle": handle}, f)
            ctrl_seat = {"seat_id": "controller", "mode": "orca", "handle": handle, "title": "总控", "workdir": td}
            probe_ok = {"state": seats.READY_FOR_INPUT, "has_background_task": False, "needs_rotation_on_screen": True}
            with mock.patch.dict(os.environ, {"AGENT_OPS_STATE_DIR": td}), \
                 mock.patch.object(seats, "list_seats", return_value=[ctrl_seat]), \
                 mock.patch.object(seats, "probe_seat", return_value=probe_ok), \
                 mock.patch.object(seats, "rotate_orca_seat", return_value={"spawned": True, "handle": "term_new"}) as rot_m:
                acts = seats.auto_rotate_patrol(project_id="demo-proj", include_controller=False, dry_run=True)
            self.assertEqual(acts, [])
            rot_m.assert_not_called()

    def test_auto_rotate_patrol_controller_stage1_flush_uses_seat_workdir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            telem_dir = os.path.join(td, "telemetry")
            os.makedirs(telem_dir, exist_ok=True)
            handle = "term_ctrl_unflushed"
            ctrl_seat = {"seat_id": "controller", "mode": "orca", "handle": handle, "title": "总控", "workdir": td}
            probe_ok = {"state": seats.READY_FOR_INPUT, "has_background_task": False, "needs_rotation_on_screen": True}
            with mock.patch.dict(os.environ, {"AGENT_OPS_STATE_DIR": td}), \
                 mock.patch.object(seats, "list_seats", return_value=[ctrl_seat]), \
                 mock.patch.object(seats, "probe_seat", return_value=probe_ok):
                # Without flushed state and include_controller=False, controller is still skipped
                acts_skip = seats.auto_rotate_patrol(project_id="demo-proj", include_controller=False, dry_run=True)
                self.assertEqual(acts_skip, [])
                # With include_controller=True, stage 1 flush runs cleanly without NameError
                acts_flush = seats.auto_rotate_patrol(project_id="demo-proj", include_controller=True, dry_run=True)
            self.assertEqual(len(acts_flush), 1)
            self.assertEqual(acts_flush[0]["action"], "sent_flush_prompt")


if __name__ == "__main__":
    unittest.main()
