"""单元测试：guards.py（三宿主硬门禁）+ review.py（独立评审三态）。

全部经 subprocess 实测脚本本体；状态 / 布局都落在临时目录。
"""
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
GUARDS = os.path.join(ROOT, "guards.py")
REVIEW = os.path.join(ROOT, "review.py")
SCOPE_HELPER = os.path.join(ROOT, "scripts", "review-scope.sh")


def run_guard(mode, payload, env=None, cwd=None):
    e = dict(os.environ)
    e.pop("AGENT_OPS_SEAT", None)
    e.pop("AGENT_OPS_TEST_GATE2_WORKTREE", None)
    e.pop("AGENT_OPS_DISPOSABLE_DEVICES", None)
    e.update(env or {})
    return subprocess.run([sys.executable, GUARDS, mode], input=json.dumps(payload),
                          capture_output=True, text=True, env=e, cwd=cwd or tempfile.gettempdir(), timeout=60)


def write_text(path, text):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def bash(cmd, cwd=None):
    return {"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": cwd or tempfile.gettempdir()}


def load_guards():
    spec = importlib.util.spec_from_file_location("agent_ops_guards", GUARDS)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class PreToolCommandTests(unittest.TestCase):
    DISP_ENV = {"AGENT_OPS_DISPOSABLE_DEVICES": "TESTDEV001"}

    def setUp(self):
        self._empty_state = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self._empty_state, ignore_errors=True)

    def _env(self, extra=None):
        e = {"AGENT_OPS_STATE_DIR": self._empty_state}
        if extra:
            e.update(extra)
        return e

    def assertDenied(self, cmd, rule=None, env=None):
        r = run_guard("pre-tool", bash(cmd), env=self._env(env))
        self.assertEqual(r.returncode, 2, f"{cmd!r} 应被拦：{r.stdout}{r.stderr}")
        out = json.loads(r.stdout)["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertEqual(out["hookEventName"], "PreToolUse")
        if rule:
            self.assertIn(rule, out["permissionDecisionReason"])
        self.assertTrue(r.stderr.strip())

    def assertAllowed(self, cmd, env=None):
        r = run_guard("pre-tool", bash(cmd), env=self._env(env))
        self.assertEqual(r.returncode, 0, f"{cmd!r} 应放行：{r.stdout}{r.stderr}")
        self.assertNotIn("deny", r.stdout)

    def test_adb_uninstall_denied(self):
        self.assertDenied("adb uninstall com.example.app", "real-device-uninstall-data-loss", env=self.DISP_ENV)
        self.assertDenied("adb -s OTHERDEV99 uninstall com.example.app", env=self.DISP_ENV)
        self.assertDenied("adb shell pm clear com.example.app", env=self.DISP_ENV)
        self.assertDenied("adb uninstall -s TESTDEV001 com.example.app", "real-device-uninstall-data-loss", env=self.DISP_ENV)
        self.assertDenied("adb -s TESTDEV001 -s OTHERDEV99 uninstall com.example.app", "real-device-uninstall-data-loss", env=self.DISP_ENV)
        self.assertAllowed("adb -s TESTDEV001 uninstall com.example.app", env=self.DISP_ENV)
        self.assertAllowed("adb -s TESTDEV001 shell pm clear com.example.app", env=self.DISP_ENV)
        # 单次字面常量变量（如脚本中 S="TESTDEV001"\nadb -s "$S" uninstall ...）安全放行
        self.assertAllowed('set -euo pipefail\nS="TESTDEV001"\nadb -s "$S" uninstall com.example.app', env=self.DISP_ENV)
        self.assertAllowed('export S=TESTDEV001; adb -s "${S}" shell pm clear com.example.app', env=self.DISP_ENV)
        # 非白名单变量、重赋值、动态命令替换、未定义变量仍严格拦截
        self.assertDenied('S="OTHERDEV99"\nadb -s "$S" uninstall com.example.app', "real-device-uninstall-data-loss", env=self.DISP_ENV)
        self.assertDenied('S="TESTDEV001"\nS="OTHERDEV99"\nadb -s "$S" uninstall com.example.app', "real-device-uninstall-data-loss", env=self.DISP_ENV)
        self.assertDenied('S=$(adb get-serialno)\nadb -s "$S" uninstall com.example.app', "real-device-uninstall-data-loss", env=self.DISP_ENV)
        self.assertDenied('adb -s "$UNKNOWN_SER" uninstall com.example.app', "real-device-uninstall-data-loss", env=self.DISP_ENV)
        r_hint = run_guard("pre-tool", bash("adb uninstall com.example.app"), env=self.DISP_ENV)
        self.assertIn("TESTDEV001", r_hint.stdout)

    def test_integration_test_on_device_denied(self):
        self.assertDenied("flutter test integration_test -d OTHERDEV99", "real-device-uninstall-data-loss", env=self.DISP_ENV)
        self.assertDenied("flutter test integration_test", "real-device-uninstall-data-loss", env=self.DISP_ENV)
        self.assertDenied("cd /tmp && flutter test integration_test/app_test.dart -d OTHERDEV99", env=self.DISP_ENV)
        self.assertAllowed("flutter test -j 2 integration_test/app_test.dart -d TESTDEV001", env=self.DISP_ENV)

    def test_flutter_drive(self):
        self.assertDenied("flutter drive --target=integration_test/app_test.dart -d OTHERDEV99", env=self.DISP_ENV)
        self.assertAllowed("flutter drive --target=integration_test/app_test.dart "
                           "--use-existing-app=http://127.0.0.1:5555/abc=/ -d OTHERDEV99", env=self.DISP_ENV)
        self.assertAllowed("flutter drive --target=integration_test/app_test.dart -d TESTDEV001", env=self.DISP_ENV)

    def test_flutter_test_concurrency(self):
        self.assertDenied("flutter test", "flutter-test-concurrency-oom")
        self.assertDenied("flutter test test/unit/a_test.dart", "flutter-test-concurrency-oom")
        self.assertDenied("flutter test -j 8", "flutter-test-concurrency-oom")
        self.assertDenied("flutter test --concurrency=8 test/unit")
        self.assertDenied("flutter test -j12")
        self.assertAllowed("flutter test -j 2")
        self.assertAllowed("flutter test -j 1 test/unit")
        self.assertAllowed("flutter test --concurrency 2 test/unit")

    def test_text_commands_not_denied(self):
        self.assertAllowed('rg "adb uninstall" docs/')
        self.assertAllowed("git commit -m 'block flutter drive without --use-existing-app'")
        self.assertAllowed('codex exec -m gpt-6.2-sol "verify flutter test -j 8 guard"')

    def test_git_init_workspace_root_denied(self):
        ws = tempfile.mkdtemp()
        other = tempfile.mkdtemp()
        try:
            env = {"AGENT_OPS_WORKSPACE": ws}
            self.assertDenied(f"cd {ws} && git init", "no-git-init-workspace-root", env=env)
            self.assertDenied(f"git -C {ws} init", env=env)
            r = run_guard("pre-tool", bash("git init", cwd=ws), env=env)
            self.assertEqual(r.returncode, 2)
            self.assertAllowed(f"cd {other} && git init", env=env)
        finally:
            shutil.rmtree(ws)
            shutil.rmtree(other)

    def test_agy_payload_contract(self):
        payload = {"toolCall": {"name": "run_command", "args": {"CommandLine": "flutter test -j 8"}},
                   "hookEventName": "PreToolUse", "cwd": tempfile.gettempdir()}
        r = run_guard("pre-tool", payload)
        self.assertEqual(r.returncode, 0)
        out = json.loads(r.stdout)
        self.assertEqual(out["decision"], "deny")
        self.assertNotIn("hookSpecificOutput", out)
        self.assertIn("-j 2", out["reason"])
        ok = run_guard("pre-tool", {"toolCall": {"name": "run_command", "args": {"CommandLine": "ls"}},
                                    "hookEventName": "PreToolUse"})
        self.assertEqual((ok.returncode, ok.stdout.strip()), (0, ""))

    def test_garbage_stdin_fails_open(self):
        r = subprocess.run([sys.executable, GUARDS, "pre-tool"], input="not json", capture_output=True, text=True)
        self.assertEqual(r.returncode, 0)


class FileLockTests(unittest.TestCase):
    def setUp(self):
        self.state = tempfile.mkdtemp()
        self.work = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.state, "demo-proj"))
        self.locked = os.path.join(self.work, "locked.dart")
        open(self.locked, "w").close()
        conn = sqlite3.connect(os.path.join(self.state, "demo-proj", "ops.db"))
        conn.execute("CREATE TABLE file_locks(file_path TEXT PRIMARY KEY, holder_task_id TEXT, holder_seat TEXT,"
                     " acquired_at REAL)")
        conn.execute("INSERT INTO file_locks VALUES (?,?,?,0)", (os.path.realpath(self.locked), "t1", "seat-a"))
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.state)
        shutil.rmtree(self.work)

    def write(self, path, seat, tool="Write", key="file_path"):
        env = {"AGENT_OPS_STATE_DIR": self.state}
        if seat is not None:
            env["AGENT_OPS_SEAT"] = seat
        return run_guard("pre-tool", {"tool_name": tool, "tool_input": {key: path}}, env=env)

    def test_other_seat_denied(self):
        r = self.write(self.locked, "seat-b")
        self.assertEqual(r.returncode, 2)
        self.assertIn("file-lock-conflict", r.stdout)
        self.assertIn("seat-a", r.stdout)
        # Codex apply_patch on locked file (and parent directory) is also denied, while patch text with shell commands on free file is allowed
        patch_cmd = f"apply_patch <<'EOF'\n*** Begin Patch\n*** Update File: {os.path.basename(self.locked)}\n@@\n-x\n+y\n*** End Patch\nEOF"
        r_patch = run_guard("pre-tool", bash(patch_cmd, cwd=self.work),
                            env={"AGENT_OPS_STATE_DIR": self.state, "AGENT_OPS_SEAT": "seat-b"})
        self.assertEqual(r_patch.returncode, 2)
        self.assertIn("file-lock-conflict", r_patch.stdout)
        free_patch = "apply_patch <<'EOF'\n*** Begin Patch\n*** Update File: free.md\n@@\n+flutter test integration_test\n+git push origin develop\n*** End Patch\nEOF"
        r_free = run_guard("pre-tool", bash(free_patch, cwd=self.work),
                           env={"AGENT_OPS_STATE_DIR": self.state, "AGENT_OPS_SEAT": "seat-b"})
        self.assertEqual(r_free.returncode, 0)
        # N2 regression: trailing shell command after heredoc patch MUST still be checked and denied
        smuggled = free_patch + "\nflutter test integration_test"
        r_smug = run_guard("pre-tool", bash(smuggled, cwd=self.work),
                           env={"AGENT_OPS_STATE_DIR": self.state, "AGENT_OPS_SEAT": "seat-b"})
        self.assertEqual(r_smug.returncode, 2)
        self.assertIn("real-device-uninstall-data-loss", r_smug.stdout)

    def test_agy_write_file_other_seat_denied(self):
        r = run_guard("pre-tool", {"toolCall": {"name": "write_file", "args": {"Path": self.locked}},
                                   "hookEventName": "PreToolUse"},
                      env={"AGENT_OPS_STATE_DIR": self.state, "AGENT_OPS_SEAT": "seat-b"})
        self.assertEqual(json.loads(r.stdout)["decision"], "deny")

    def test_holder_unset_seat_and_unlocked_allowed(self):
        self.assertEqual(self.write(self.locked, "seat-a").returncode, 0)
        self.assertEqual(self.write(self.locked, None).returncode, 0)
        self.assertEqual(self.write(os.path.join(self.work, "free.dart"), "seat-b").returncode, 0)

    def test_missing_db_or_table_allowed(self):
        empty = tempfile.mkdtemp()
        try:
            os.makedirs(os.path.join(empty, "x"))
            sqlite3.connect(os.path.join(empty, "x", "ops.db")).close()
            r = run_guard("pre-tool", {"tool_name": "Edit", "tool_input": {"file_path": self.locked}},
                          env={"AGENT_OPS_STATE_DIR": empty, "AGENT_OPS_SEAT": "seat-b"})
            self.assertEqual(r.returncode, 0)
        finally:
            shutil.rmtree(empty)


class StopTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.dir)

    def test_mutation_bak_blocks_then_clears(self):
        bak = os.path.join(self.dir, "lib", "foo.dart.mutation.bak")
        os.makedirs(os.path.dirname(bak))
        open(bak, "w").close()
        r = run_guard("stop", {"cwd": self.dir})
        self.assertEqual(r.returncode, 2)
        self.assertEqual(json.loads(r.stdout)["decision"], "block")
        r2 = run_guard("stop", {}, env={"AGENT_OPS_STOP_CHECK_DIR": self.dir})
        self.assertEqual(r2.returncode, 2)
        agy = run_guard("stop", {"hookEventName": "Stop", "cwd": self.dir})
        self.assertEqual((agy.returncode, json.loads(agy.stdout)["decision"]), (0, "continue"))
        # Continuation loop protection: stop_hook_active / continuationActive must not re-block
        self.assertEqual(run_guard("stop", {"cwd": self.dir, "stop_hook_active": True}).returncode, 0)
        self.assertEqual(run_guard("stop", {"hookEventName": "Stop", "cwd": self.dir, "continuationActive": True}).returncode, 0)
        self.assertEqual(run_guard("stop", {"hookEventName": "Stop", "cwd": self.dir, "terminationReason": "USER_CANCELED"}).returncode, 0)
        os.remove(bak)
        r3 = run_guard("stop", {"cwd": self.dir})
        self.assertEqual((r3.returncode, r3.stdout.strip()), (0, ""))

    def test_mutation_marker_in_git_diff_blocks(self):
        g = lambda *a: subprocess.run(["git", "-C", self.dir, *a], check=True, capture_output=True)
        g("init", "-q")
        g("config", "user.email", "t@t")
        g("config", "user.name", "t")
        f = os.path.join(self.dir, "a.dart")
        with open(f, "w") as fh:
            fh.write("int a() => 1;\n")
        g("add", "a.dart")
        g("commit", "-qm", "init")
        with open(f, "w") as fh:
            fh.write("int a() => 2; // MUTATION_TEST\n")
        self.assertEqual(run_guard("stop", {"cwd": self.dir}).returncode, 2)
        g("checkout", "--", "a.dart")
        self.assertEqual(run_guard("stop", {"cwd": self.dir}).returncode, 0)

    def test_rotation_stop_guard_requests_4_block_handoff_card(self):
        state = tempfile.mkdtemp()
        try:
            telem_dir = os.path.join(state, "telemetry")
            os.makedirs(telem_dir, exist_ok=True)
            conv_id = "conv-rot-01"
            write_text(
                os.path.join(telem_dir, f"agy-{conv_id}.json"),
                json.dumps({"session_id": conv_id, "ctx_pct": 44.5, "compaction_count": 0, "needs_rotation": True}),
            )
            r = run_guard(
                "stop",
                {"hookEventName": "Stop", "conversationId": conv_id, "cwd": self.dir},
                env={"AGENT_OPS_STATE_DIR": state, "AGENT_OPS_AUTO_ROTATE": "0"},
            )
            self.assertEqual(r.returncode, 0)
            out = json.loads(r.stdout)
            self.assertEqual(out["decision"], "continue")
            self.assertIn("4 栏硬事实交接卡", out["reason"])
            self.assertIn("未验证", out["reason"])
        finally:
            shutil.rmtree(state)

    def test_mark_rotation_flushed_and_trigger_deduplicates_concurrent_and_cooldown_spawns(self):
        import threading
        import time
        from unittest import mock

        state = tempfile.mkdtemp()
        try:
            telem_dir = os.path.join(state, "telemetry")
            os.makedirs(telem_dir, exist_ok=True)
            conv_id = "conv-rot-race-01"
            handle = "term_ctrl_race_guard_01"
            write_text(os.path.join(telem_dir, f".rot-reminded-{conv_id}-s1"), "1000")
            write_text(
                os.path.join(telem_dir, f"agy-{conv_id}.json"),
                json.dumps({
                    "session_id": conv_id,
                    "orca_terminal_handle": handle,
                    "seat_id": "controller",
                    "project_id": "demo-proj",
                }),
            )
            g = load_guards()
            g.STATE_ROOT = state
            barrier = threading.Barrier(4)
            popen_calls = []
            lock = threading.Lock()

            def fake_popen(argv, **kwargs):
                time.sleep(0.03)
                with lock:
                    popen_calls.append(argv)
                return mock.MagicMock()

            env = {
                "AGENT_OPS_STATE_DIR": state,
                "AGENT_OPS_AUTO_ROTATE": "1",
                "ORCA_TERMINAL_HANDLE": handle,
                "AGENT_OPS_SEAT": "controller",
                "AGENT_OPS_PROJECT": "demo-proj",
            }
            with mock.patch.dict(os.environ, env), \
                 mock.patch.object(g.subprocess, "Popen", side_effect=fake_popen):
                def run_one():
                    barrier.wait()
                    g._mark_rotation_flushed_and_trigger({"conversationId": conv_id})

                threads = [threading.Thread(target=run_one) for _ in range(4)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=10)
                # 紧接着在冷却窗口内再触发一次仍必须去重
                g._mark_rotation_flushed_and_trigger({"conversationId": conv_id})
                self.assertEqual(len(popen_calls), 1, f"并发 + 冷却期内必须只拉起 1 次 auto-rotate，实际 {len(popen_calls)} 次")

                # 超过冷却窗口（例如前一次失败滞留 35s）允许重新触发恢复
                ar_file = os.path.join(telem_dir, f".auto-rotate-{handle}.json")
                with open(ar_file, "r", encoding="utf-8") as f:
                    ar = json.load(f)
                ar["ts"] = time.time() - 35.0
                write_text(ar_file, json.dumps(ar))
                g._mark_rotation_flushed_and_trigger({"conversationId": conv_id})
                self.assertEqual(len(popen_calls), 2, "超过冷却窗仍未 rotated 时应允许恢复重试")

                # 一旦标记 rotated，绝不再触发
                ar["phase"] = "rotated"
                ar["ts"] = time.time() - 100.0
                write_text(ar_file, json.dumps(ar))
                g._mark_rotation_flushed_and_trigger({"conversationId": conv_id})
                self.assertEqual(len(popen_calls), 2, "已 rotated 后禁止再次触发")
        finally:
            shutil.rmtree(state)


class PreInvocationAdaptiveAndGroundingTests(unittest.TestCase):
    def setUp(self):
        self.state = tempfile.mkdtemp()
        self.telem_dir = os.path.join(self.state, "telemetry")
        os.makedirs(self.telem_dir, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.state)

    def _write_telem(self, conv_id, model_id, ctx_pct, comp_count):
        write_text(
            os.path.join(self.telem_dir, f"agy-{conv_id}.json"),
            json.dumps({
                "session_id": conv_id,
                "model_id": model_id,
                "ctx_pct": ctx_pct,
                "compaction_count": comp_count,
            }),
        )

    def _invoke(self, conv_id, text, model_name="Gemini 4 Neon (High)"):
        return run_guard(
            "pre-invocation",
            {"conversationId": conv_id, "lastUserInput": text, "modelName": model_name},
            env={"AGENT_OPS_STATE_DIR": self.state},
        )

    def test_normal_turn_zero_overhead_and_standalone_never_emits_broken_swarm_switch(self):
        cid = "conv-pi-1"
        self._write_telem(cid, "gemini-4-neon-high", 15.0, 0)
        # Same-model normal turn at low ctx -> empty {} (zero token overhead)
        r0 = self._invoke(cid, "我们来讨论一下下周的开发计划和接口方案")
        self.assertEqual(r0.returncode, 0)
        self.assertEqual(json.loads(r0.stdout), {})
        # Minor routine dispatch on standalone window -> silent {} (never tells standalone seat to call swarm)
        r_minor = self._invoke(cid, "帮我巡检一下各席位进度状态，顺便看下看板")
        self.assertEqual(json.loads(r_minor.stdout), {})
        # Hard cross-repo deadlock on standalone window -> advisory hint only, NO broken swarm(action="model") command!
        r1 = self._invoke(cid, "跨仓全链路全面排查这个并发死锁的疑难根因")
        out1 = json.loads(r1.stdout)
        msg1 = out1["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("Gemini 4 Carbon (High)", msg1)
        self.assertIn("不可调用", msg1)
        self.assertNotIn("立即调用 `swarm(action=\"model\"", msg1)
        # Same input repeated -> deduplicated to {}
        r1_dup = self._invoke(cid, "跨仓全链路全面排查这个并发死锁的疑难根因")
        self.assertEqual(json.loads(r1_dup.stdout), {})
        # Explicit swarm opt-in (AGENT_OPS_ALLOW_SWARM_MODEL_SWITCH=1) still emits swarm(action="model")
        cid_sw = "conv-pi-swarm"
        self._write_telem(cid_sw, "gemini-4-neon-high", 10.0, 0)
        r_sw = run_guard(
            "pre-invocation",
            {"conversationId": cid_sw, "lastUserInput": "跨仓全链路全面排查这个并发死锁的疑难根因", "modelName": "Gemini 4 Neon (High)"},
            env={"AGENT_OPS_STATE_DIR": self.state, "AGENT_OPS_ALLOW_SWARM_MODEL_SWITCH": "1"},
        )
        msg_sw = json.loads(r_sw.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn('swarm(action="model", model="gemini-4-carbon-high")', msg_sw)

    def test_post_compaction_and_high_watermark_grounding_guards(self):
        cid = "conv-pi-2"
        # 1. Under Plan B (85% auto-compact), 45% stays quiet and crossing 60% high-watermark fires once
        self._write_telem(cid, "gemini-4-neon-high", 45.0, 0)
        r_mid = self._invoke(cid, "先看一下当前模块的背景信息")
        self.assertEqual(json.loads(r_mid.stdout), {})
        self._write_telem(cid, "gemini-4-neon-high", 62.0, 0)
        r_hw = self._invoke(cid, "继续分析一下这个模块的计划细节和接口边界")
        msg_hw = json.loads(r_hw.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("高水位防幻觉", msg_hw)
        self.assertIn("research", msg_hw)
        self.assertIn("85%", msg_hw)
        # Next turn still at 63% with 0 compactions -> no duplicate spam
        self._write_telem(cid, "gemini-4-neon-high", 63.0, 0)
        r_hw2 = self._invoke(cid, "再确认一下这个开发计划里的另一个接口细节")
        self.assertEqual(json.loads(r_hw2.stdout), {})
        # 2. Compaction occurs (0 -> 1) -> fires post-compaction re-read grounding once
        self._write_telem(cid, "gemini-4-neon-high", 21.0, 1)
        r_comp = self._invoke(cid, "继续分析一下刚刚那个代码方案的边界条件")
        msg_comp = json.loads(r_comp.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("压后防失忆校验", msg_comp)
        self.assertIn("progress.md", msg_comp)
        # Next turn still compaction_count=1 and low ctx -> no duplicate spam
        r_comp2 = self._invoke(cid, "再核对一下这个接口方案的另一个参数")
        self.assertEqual(json.loads(r_comp2.stdout), {})

    def test_plan_b_85_override_stop_guard_and_legacy_fallback(self):
        state = tempfile.mkdtemp()
        try:
            telem_dir = os.path.join(state, "telemetry")
            os.makedirs(telem_dir, exist_ok=True)
            # 1. Plan B session (85% override): 55% must NOT trigger stop rotation; 78.5% MUST trigger
            cid_new = "conv-planb-new"
            write_text(
                os.path.join(telem_dir, f"agy-{cid_new}.json"),
                json.dumps({
                    "session_id": cid_new,
                    "ctx_pct": 55.0,
                    "compaction_count": 0,
                    "auto_compact_override": "85%",
                    "needs_rotation": False,
                }),
            )
            r55 = run_guard(
                "stop",
                {"hookEventName": "Stop", "conversationId": cid_new, "cwd": state},
                env={"AGENT_OPS_STATE_DIR": state, "AGENT_OPS_AUTO_ROTATE": "0"},
            )
            self.assertEqual(r55.returncode, 0)
            self.assertEqual(r55.stdout.strip(), "")

            write_text(
                os.path.join(telem_dir, f"agy-{cid_new}.json"),
                json.dumps({
                    "session_id": cid_new,
                    "ctx_pct": 78.5,
                    "compaction_count": 0,
                    "auto_compact_override": "85%",
                    "needs_rotation": True,
                }),
            )
            r78 = run_guard(
                "stop",
                {"hookEventName": "Stop", "conversationId": cid_new, "cwd": state},
                env={"AGENT_OPS_STATE_DIR": state, "AGENT_OPS_AUTO_ROTATE": "0"},
            )
            self.assertEqual(r78.returncode, 0)
            out78 = json.loads(r78.stdout)
            self.assertEqual(out78["decision"], "continue")
            self.assertIn("85%", out78["reason"])

            # 2. Legacy session (empty auto_compact_override): 44.5% still triggers safely before 48.8%
            cid_old = "conv-planb-legacy"
            write_text(
                os.path.join(telem_dir, f"agy-{cid_old}.json"),
                json.dumps({
                    "session_id": cid_old,
                    "ctx_pct": 44.5,
                    "compaction_count": 0,
                    "auto_compact_override": "",
                    "needs_rotation": False,
                }),
            )
            r_old = run_guard(
                "stop",
                {"hookEventName": "Stop", "conversationId": cid_old, "cwd": state},
                env={"AGENT_OPS_STATE_DIR": state, "AGENT_OPS_AUTO_ROTATE": "0"},
            )
            self.assertEqual(r_old.returncode, 0)
            out_old = json.loads(r_old.stdout)
            self.assertEqual(out_old["decision"], "continue")
            self.assertIn("48.8%", out_old["reason"])
        finally:
            shutil.rmtree(state)

    def test_pre_invocation_delegates_ui_instead_of_switching_heavy_engineering_seat_to_opus(self):
        cid = "conv-pi-ui-split"
        write_text(
            os.path.join(self.telem_dir, f"agy-{cid}.json"),
            json.dumps({
                "session_id": cid,
                "model_id": "gemini-4-neon-high",
                "seat_id": "side-product",
                "ctx_pct": 28.0,
                "compaction_count": 0,
            }),
        )
        r = self._invoke(cid, "顺手给这个模块画一版 HTML 原型并做去 AI 味视觉精修")
        self.assertEqual(r.returncode, 0)
        msg = json.loads(r.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("UI/工程分流保护", msg)
        self.assertIn("ui-brief.md", msg)
        self.assertNotIn('model="claude-opus-5-5-high"', msg)


class Gate2LedgerTests(unittest.TestCase):
    """#49：多 worktree 任务里，只认该 repo + 该 scope_sha 的最新一条记录。"""

    def rec(self, sha, verdict="PASS", must_fix=0, repo="demo-app"):
        return {"repo": repo, "scope_sha": sha, "verdict": verdict, "must_fix": must_fix}

    def test_match_ledger_ignores_other_worktree(self):
        g = load_guards()
        a, b = "a" * 64, "b" * 64
        recs = [self.rec(a), self.rec(b, "FAIL", 2)]  # 同仓另一个 worktree 的 FAIL 更晚
        self.assertEqual(g.match_ledger(recs, "demo-app", a)["verdict"], "PASS")
        self.assertEqual(g.match_ledger(recs + [self.rec(a, "FAIL", 1)], "demo-app", a)["verdict"], "FAIL")
        self.assertIsNone(g.match_ledger(recs, "demo-backend", a))
        self.assertIsNone(g.match_ledger(recs, "demo-app", "c" * 64))

    @unittest.skipUnless(os.access(SCOPE_HELPER, os.X_OK), "scope helper 不可用")
    def test_push_end_to_end_multi_worktree(self):
        tmp = tempfile.mkdtemp()
        try:
            run = lambda *a, cwd=None: subprocess.run(a, cwd=cwd, check=True, capture_output=True, text=True)
            bare = os.path.join(tmp, "demo-app.git")
            run("git", "init", "-q", "--bare", bare)
            fix = os.path.join(tmp, "ws", "tasks")
            task = os.path.join(fix, "multi-2026-11-21")
            wts = [os.path.join(task, n) for n in ("demo-app-a", "demo-app-b")]
            for i, wt in enumerate(wts):
                run("git", "clone", "-q", bare, wt)
                for k, v in (("user.email", "t@t"), ("user.name", "t")):
                    run("git", "-C", wt, "config", k, v)
                if i == 0:
                    run("git", "-C", wt, "checkout", "-qb", "develop")
                    open(os.path.join(wt, "base.txt"), "w").close()
                    run("git", "-C", wt, "add", "base.txt")
                    run("git", "-C", wt, "commit", "-qm", "base")
                    run("git", "-C", wt, "push", "-q", "origin", "develop")
                else:
                    run("git", "-C", wt, "fetch", "-q", "origin")
                    run("git", "-C", wt, "checkout", "-q", "develop")
                run("git", "-C", wt, "checkout", "-qb", f"fix/x{i}")
                with open(os.path.join(wt, f"f{i}.txt"), "w") as fh:
                    fh.write(str(i))
            shas = [json.loads(run(SCOPE_HELPER, wt).stdout)["scope_sha"] for wt in wts]
            ledger = os.path.join(task, "review-ledger.md")
            write_text(os.path.join(task, "review-2026-11-21.md"), "# r\n")

            def marker(sha, verdict, mf):
                return ('<!-- agent-ops-review-v1 ' + json.dumps({
                    "gate": 1, "round": 1, "repo": "demo-app", "scope_sha": sha, "verdict": verdict,
                    "must_fix": mf, "reviewer": "codex", "reviewed_at": "2026-11-21T03:00:00+08:00",
                    "artifact": "review-2026-11-21.md"}, separators=(",", ":")) + ' -->\n')

            env = {"AGENT_OPS_WORKSPACE": os.path.join(tmp, "ws"), "AGENT_OPS_SOT_DIR": fix}
            push = lambda wt, extra=None: run_guard("pre-tool", bash("git push -u origin fix/x", cwd=wt),
                                                   env={**env, **(extra or {})})
            self.assertEqual(push(wts[0]).returncode, 2, "无台账应 deny")
            with open(ledger, "w") as fh:
                fh.write(marker(shas[0], "PASS", 0) + marker(shas[1], "FAIL", 3))
            r = push(wts[0])
            self.assertEqual(r.returncode, 0, f"#49：另一 worktree 的更晚 FAIL 不应盖住本 worktree 的 PASS：{r.stdout}")
            self.assertEqual(push(wts[1]).returncode, 2)
            override = push(os.path.join(tmp, "ws"), {"AGENT_OPS_TEST_GATE2_WORKTREE": wts[0]})
            self.assertEqual(override.returncode, 0)
            with open(os.path.join(wts[0], "f0.txt"), "w") as fh:
                fh.write("changed after review")
            self.assertEqual(push(wts[0]).returncode, 2, "审后再改 ⇒ scope 变化应 deny")
        finally:
            shutil.rmtree(tmp)

    def test_records_parses_glued_valid_markers_but_still_rejects_malformed_or_duplicate_keys(self):
        g = load_guards()
        tmp = tempfile.mkdtemp()
        try:
            def mk(gate, rnd, sha, verdict, mf, ts):
                return ('<!-- agent-ops-review-v1 ' + json.dumps({
                    "gate": gate, "round": rnd, "repo": "demo-app", "scope_sha": sha,
                    "verdict": verdict, "must_fix": mf, "reviewer": "codex",
                    "reviewed_at": ts, "artifact": f"review-2026-11-30-g{gate}.md",
                }, separators=(",", ":")) + ' -->')

            sha_a, sha_b = "a" * 64, "b" * 64
            ledger = os.path.join(tmp, "review-ledger.md")

            # 1. Valid markers glued on one line (--><!--) must parse left-to-right safely
            write_text(
                ledger,
                "# ledger\n"
                + mk(2, 1, sha_a, "PASS", 0, "2026-11-30T15:12:24+08:00")
                + mk(2, 2, sha_a, "FAIL", 1, "2026-11-30T15:35:04+08:00")
                + "\n"
                + mk(3, 1, sha_b, "PASS", 0, "2026-11-30T15:57:24+08:00"),
            )
            recs, trusted = g._parse_ledger_records(ledger)
            self.assertTrue(trusted, "仅缺换行的合法粘连 marker 应正常解析")
            self.assertEqual(len(recs), 3)
            self.assertEqual(g.match_ledger(recs, "demo-app", sha_a)["verdict"], "FAIL")
            self.assertEqual(g.match_ledger(recs, "demo-app", sha_b)["verdict"], "PASS")

            # 2. Glued line with malformed JSON on 2nd marker must fail-closed
            write_text(
                ledger,
                mk(1, 1, sha_a, "PASS", 0, "2026-11-30T15:00:00+08:00")
                + '<!-- agent-ops-review-v1 {"gate":2,broken} -->\n',
            )
            self.assertEqual(g._parse_ledger_records(ledger), ([], False))

            # 3. Glued line with trailing garbage or duplicate JSON key must fail-closed
            write_text(
                ledger,
                mk(1, 1, sha_a, "PASS", 0, "2026-11-30T15:00:00+08:00") + "extra\n",
            )
            self.assertEqual(g._parse_ledger_records(ledger), ([], False))

            write_text(
                ledger,
                '<!-- agent-ops-review-v1 {"gate":1,"round":1,"repo":"demo-app",'
                f'"scope_sha":"{sha_a}","verdict":"FAIL","verdict":"PASS","must_fix":0,'
                '"reviewer":"codex","reviewed_at":"2026-11-30T15:00:00+08:00",'
                '"artifact":"review-2026-11-30.md"} -->\n',
            )
            self.assertEqual(g._parse_ledger_records(ledger), ([], False))
        finally:
            shutil.rmtree(tmp)

    @unittest.skipUnless(os.access(SCOPE_HELPER, os.X_OK), "scope helper 不可用")
    def test_pure_disjoint_merge_inherits_parent_pass_and_rejects_sneaky_or_overlapping_merges(self):
        tmp = tempfile.mkdtemp()
        try:
            run = lambda *a, cwd=None: subprocess.run(a, cwd=cwd, check=True, capture_output=True, text=True)
            bare = os.path.join(tmp, "demo-app.git")
            run("git", "init", "-q", "--bare", bare)
            fix = os.path.join(tmp, "ws", "tasks")
            task = os.path.join(fix, "merge-inherit-2026-11-30")
            wt_pr = os.path.join(task, "demo-app-pr")
            wt_up = os.path.join(tmp, "upstream-clone")

            # Init develop D0
            run("git", "clone", "-q", bare, wt_up)
            for k, v in (("user.email", "t@t"), ("user.name", "t")):
                run("git", "-C", wt_up, "config", k, v)
            run("git", "-C", wt_up, "checkout", "-qb", "develop")
            write_text(os.path.join(wt_up, "base.txt"), "base\n")
            run("git", "-C", wt_up, "add", "base.txt")
            run("git", "-C", wt_up, "commit", "-qm", "D0 base")
            run("git", "-C", wt_up, "push", "-q", "origin", "develop")

            # Clone PR worktree at D0, add pr_file.dart, commit C0, sign PASS in review-ledger.md
            run("git", "clone", "-q", bare, wt_pr)
            for k, v in (("user.email", "t@t"), ("user.name", "t")):
                run("git", "-C", wt_pr, "config", k, v)
            run("git", "-C", wt_pr, "checkout", "-q", "develop")
            run("git", "-C", wt_pr, "checkout", "-qb", "fix/pr-feature")
            write_text(os.path.join(wt_pr, "pr_file.dart"), "void prFeature() {}\n")
            run("git", "-C", wt_pr, "add", "pr_file.dart")
            run("git", "-C", wt_pr, "commit", "-qm", "C0 pr feature")
            sha_c0 = json.loads(run(SCOPE_HELPER, wt_pr).stdout)["scope_sha"]

            ledger = os.path.join(task, "review-ledger.md")
            write_text(os.path.join(task, "review-2026-11-30.md"), "# g1 pass\n")

            def marker(sha, verdict="PASS", mf=0, gate=1, rnd=1):
                return ('<!-- agent-ops-review-v1 ' + json.dumps({
                    "gate": gate, "round": rnd, "repo": "demo-app", "scope_sha": sha,
                    "verdict": verdict, "must_fix": mf, "reviewer": "codex",
                    "reviewed_at": "2026-11-30T17:00:00+08:00", "artifact": "review-2026-11-30.md",
                }, separators=(",", ":")) + ' -->\n')

            write_text(ledger, marker(sha_c0, "PASS", 0))
            env = {"AGENT_OPS_WORKSPACE": os.path.join(tmp, "ws"), "AGENT_OPS_SOT_DIR": fix}
            push = lambda: run_guard("pre-tool", bash("git push -u origin fix/pr-feature", cwd=wt_pr), env=env)
            self.assertEqual(push().returncode, 0, "C0 直接命中 PASS 应放行")

            # Upstream D1: disjoint AGENTS.md + other.dart
            write_text(os.path.join(wt_up, "AGENTS.md"), "rule +1\n")
            write_text(os.path.join(wt_up, "other.dart"), "void other() {}\n")
            run("git", "-C", wt_up, "add", "AGENTS.md", "other.dart")
            run("git", "-C", wt_up, "commit", "-qm", "D1 disjoint upstream")
            run("git", "-C", wt_up, "push", "-q", "origin", "develop")

            # Pure disjoint merge M1 -> must inherit C0 PASS!
            run("git", "-C", wt_pr, "fetch", "-q", "origin")
            run("git", "-C", wt_pr, "merge", "--no-ff", "-qm", "M1 merge develop D1", "origin/develop")
            m1_sha = run("git", "-C", wt_pr, "rev-parse", "HEAD").stdout.strip()
            m1_scope = json.loads(run(SCOPE_HELPER, wt_pr).stdout)["scope_sha"]
            self.assertNotEqual(m1_scope, sha_c0)
            r_m1 = push()
            self.assertEqual(r_m1.returncode, 0, f"零重叠纯洁合流 M1 应继承 C0 PASS：{r_m1.stdout} {r_m1.stderr}")

            # Chained pure disjoint merge M2 -> must still inherit C0 PASS!
            write_text(os.path.join(wt_up, "doc2.md"), "doc2\n")
            run("git", "-C", wt_up, "add", "doc2.md")
            run("git", "-C", wt_up, "commit", "-qm", "D2 second disjoint")
            run("git", "-C", wt_up, "push", "-q", "origin", "develop")
            run("git", "-C", wt_pr, "fetch", "-q", "origin")
            run("git", "-C", wt_pr, "merge", "--no-ff", "-qm", "M2 merge develop D2", "origin/develop")
            r_m2 = push()
            self.assertEqual(r_m2.returncode, 0, f"连续零重叠纯洁合流 M2 应继续继承 C0 PASS：{r_m2.stdout} {r_m2.stderr}")

            # Adversarial 1: dirty working tree on top of M2 -> must DENY
            write_text(os.path.join(wt_pr, "untracked.tmp"), "dirty\n")
            self.assertEqual(push().returncode, 2, "合并后工作区有未跟踪文件必须拦")
            os.remove(os.path.join(wt_pr, "untracked.tmp"))

            # Adversarial 2: explicit FAIL recorded on M1 scope -> must DENY both on M1 and on chained M2!
            write_text(ledger, marker(sha_c0, "PASS", 0) + marker(m1_scope, "FAIL", 1, gate=2, rnd=1))
            self.assertEqual(push().returncode, 2, "M2 链上父提交 M1 已有显式 FAIL 时严禁越过 M1 复活更早的 C0 PASS")
            run("git", "-C", wt_pr, "reset", "--hard", "-q", m1_sha)
            self.assertEqual(push().returncode, 2, "M1 已有显式 FAIL 时严禁回退继承父提交 PASS")
            write_text(ledger, marker(sha_c0, "PASS", 0))

            # Adversarial 3: sneaky 1-byte edit hidden inside merge commit M1 -> must DENY
            write_text(os.path.join(wt_pr, "pr_file.dart"), "void prFeature() { /* sneaky */ }\n")
            run("git", "-C", wt_pr, "add", "pr_file.dart")
            run("git", "-C", wt_pr, "commit", "--amend", "--no-edit", "-q")
            self.assertEqual(push().returncode, 2, "借 merge commit 夹带 1 字节私货改动必须拦")

            # Adversarial 4: non-base side branch disjoint merge (not ancestor of origin/develop) -> must DENY
            run("git", "-C", wt_pr, "reset", "--hard", "-q", "HEAD^1")  # back to C0
            run("git", "-C", wt_pr, "checkout", "-qb", "side/unapproved", "origin/develop~2")
            write_text(os.path.join(wt_pr, "side.txt"), "side\n")
            run("git", "-C", wt_pr, "add", "side.txt")
            run("git", "-C", wt_pr, "commit", "-qm", "unapproved side commit")
            run("git", "-C", wt_pr, "checkout", "-q", "fix/pr-feature")
            run("git", "-C", wt_pr, "merge", "--no-ff", "-qm", "merge non-base side", "side/unapproved")
            self.assertEqual(push().returncode, 2, "合入非 origin/develop 祖先的侧支严禁自动继承")

            # Adversarial 5: overlapping file conflict resolution -> must DENY
            run("git", "-C", wt_pr, "reset", "--hard", "-q", "HEAD^1")  # back to C0
            write_text(os.path.join(wt_up, "pr_file.dart"), "void prFeature() { /* upstream */ }\n")
            run("git", "-C", wt_up, "add", "pr_file.dart")
            run("git", "-C", wt_up, "commit", "-qm", "D3 overlapping pr_file")
            run("git", "-C", wt_up, "push", "-q", "origin", "develop")
            run("git", "-C", wt_pr, "fetch", "-q", "origin")
            merge_r = subprocess.run(
                ["git", "-C", wt_pr, "merge", "--no-ff", "-m", "M3 conflict", "origin/develop"],
                capture_output=True, text=True,
            )
            if merge_r.returncode != 0:
                write_text(os.path.join(wt_pr, "pr_file.dart"), "void prFeature() { /* resolved */ }\n")
                run("git", "-C", wt_pr, "add", "pr_file.dart")
                run("git", "-C", wt_pr, "commit", "--no-edit", "-q")
            self.assertEqual(push().returncode, 2, "上游触碰同一文件（含冲突手解）必须拦，强制合流复签")
        finally:
            shutil.rmtree(tmp)


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        isolated = patch.dict(os.environ, HOME=self.dir, AGENT_OPS_ROOT=ROOT, AGENT_OPS_STATE_DIR=self.dir)
        isolated.start()
        self.addCleanup(isolated.stop)
        self.out = os.path.join(self.dir, "out.md")
        self.log = os.path.join(self.dir, "log.txt")

    def tearDown(self):
        shutil.rmtree(self.dir)

    def classify(self, rc, timeout, out, log):
        write_text(self.out, out)
        write_text(self.log, log)
        r = subprocess.run([sys.executable, REVIEW, "classify-output", "--rc", str(rc), "--timeout", str(timeout),
                            "--output-file", self.out, "--log-file", self.log], capture_output=True, text=True)
        return r.returncode, json.loads(r.stdout)

    def test_default_model_is_gpt_6_2_sol(self):
        r = subprocess.run([sys.executable, REVIEW, "cmd", "--mode", "plan", "--worktree", self.dir,
                            "--task-dir", self.dir, "--dry-run"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        info = json.loads(r.stdout)
        self.assertEqual(info["model"], "gpt-6.3-astra")
        argv = info["argv"]
        self.assertEqual(argv[:4], ["codex", "exec", "-m", "gpt-6.3-astra"])
        for flag in ("--skip-git-repo-check", "--ephemeral"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("-s") + 1], "read-only")
        self.assertIn('model_reasoning_effort="xhigh"', argv)
        bad = subprocess.run([sys.executable, REVIEW, "cmd", "--mode", "plan", "--worktree", self.dir,
                              "--task-dir", self.dir, "--model", "gpt-5", "--dry-run"], capture_output=True, text=True)
        self.assertEqual(bad.returncode, 3)

    def test_gpt_6_3_astra_allows_all_high_plus_efforts(self):
        for eff in ("high", "xhigh", "max", "ultra", "persistent"):
            r = subprocess.run(
                [sys.executable, REVIEW, "cmd", "--mode", "gate", "--worktree", self.dir,
                 "--task-dir", self.dir, "--model", "gpt-6.3-astra", "--effort", eff, "--dry-run"],
                capture_output=True, text=True,
            )
            self.assertEqual(r.returncode, 0, f"effort={eff} failed: {r.stdout} {r.stderr}")
            info = json.loads(r.stdout)
            self.assertEqual((info["model"], info["effort"]), ("gpt-6.3-astra", eff))
            self.assertIn(f'model_reasoning_effort="{eff}"', info["argv"])
        # Non-6.3-astra model must reject max/ultra/persistent
        bad_sol = subprocess.run(
            [sys.executable, REVIEW, "cmd", "--mode", "gate", "--worktree", self.dir,
             "--task-dir", self.dir, "--model", "gpt-6.2-sol", "--effort", "max", "--dry-run"],
            capture_output=True, text=True,
        )
        self.assertEqual(bad_sol.returncode, 3)
        # seat spawn allows high+ on gpt-6.3-astra and rejects low/medium
        import seats as seats_mod
        for eff in ("high", "xhigh", "max", "ultra", "persistent"):
            res = seats_mod.spawn_orca_seat(
                "t-astra-eff", preset="codex-backend", project_id="demo-proj", workdir=self.dir,
                effort=eff, dry_run=True,
            )
            self.assertEqual(res["effort"], eff)
            self.assertIn(f'model_reasoning_effort="{eff}"', res["command"])
        with self.assertRaises(ValueError):
            seats_mod.spawn_orca_seat(
                "t-astra-low", preset="codex-backend", project_id="demo-proj", workdir=self.dir,
                effort="medium", dry_run=True,
            )

    def test_unusable_states(self):
        good = "结论 PASS\n"
        self.assertEqual(self.classify(1, 0, good, "")[1]["state"], "UNUSABLE")
        self.assertEqual(self.classify(0, 1, good, "")[1]["state"], "UNUSABLE")
        self.assertEqual(self.classify(0, 0, "", "")[1]["state"], "UNUSABLE")
        rc, res = self.classify(0, 0, good, "ERROR: You've hit your usage limit. Try again later.")
        self.assertEqual((rc, res["state"]), (3, "UNUSABLE"))
        self.assertEqual(self.classify(1, 0, "", "stream error: quota exceeded")[1]["state"], "UNUSABLE")
        self.assertEqual(self.classify(0, 0, "子审小结：无过度工程", "")[1]["state"], "UNUSABLE")
        self.assertEqual(self.classify(0, 0, "子审小结：单元测试 PASS", "")[1]["state"], "UNUSABLE")
        # Incomplete marker (missing required 9 fields) must be UNUSABLE, never PASS
        bad_mk = '<!-- agent-ops-review-v1 {"verdict":"PASS","must_fix":0} -->'
        self.assertEqual(self.classify(0, 0, "报告\n" + bad_mk, "")[1]["state"], "UNUSABLE")

    def test_pass_fail_from_marker_and_verdict(self):
        mk = lambda v, n: ('<!-- agent-ops-review-v1 {"gate":1,"round":1,"repo":"r","scope_sha":"%s","verdict":"%s",'
                           '"must_fix":%d,"reviewer":"codex","reviewed_at":"x","artifact":"a"} -->' % ("a" * 64, v, n))
        self.assertEqual(self.classify(0, 0, "报告\n" + mk("PASS", 0), "")[:1], (0,))
        self.assertEqual(self.classify(0, 0, "报告\n" + mk("PASS", 1), "")[1]["state"], "FAIL")
        self.assertEqual(self.classify(0, 0, "报告\n" + mk("FAIL", 0), "")[1]["state"], "FAIL")
        self.assertEqual(self.classify(0, 0, "1 结论：FAIL\n后面提到 PASS 条件", "")[1]["state"], "FAIL")
        # 被审代码里出现 rate limit 字样（非 error 行）不应把正常评审判 UNUSABLE
        self.assertEqual(self.classify(0, 0, "结论 PASS", "diff: + // apply rate limit to uploads")[1]["state"], "PASS")
        # 被审代码第 429 行含 Error 标识符（如 `429\t _lastShownErrorCode`）不应误判 HTTP 429 限流
        self.assertEqual(
            self.classify(0, 0, "报告\n" + mk("FAIL", 4), "   429\t    _lastShownErrorCode = code;\n")[1]["state"],
            "FAIL",
        )
        # 真正的 CLI HTTP 429 错误行仍必须判 UNUSABLE
        self.assertEqual(
            self.classify(0, 0, "结论 PASS", "ERROR: HTTP 429 Too Many Requests")[1]["state"],
            "UNUSABLE",
        )

    def test_codex_quota_auto_fallback_to_agy_option_b_no_opus(self):
        # Create fake bin dir with codex (simulating usage limit) + agy (simulating read-only sandbox PASS)
        fake_bin = os.path.join(self.dir, "bin")
        os.makedirs(fake_bin, exist_ok=True)
        codex_sh = os.path.join(fake_bin, "codex")
        agy_sh = os.path.join(fake_bin, "agy")
        write_text(
            codex_sh,
            "#!/bin/sh\necho 'ERROR: You have hit your usage limit. Try again later.'\nexit 1\n",
        )
        write_text(
            agy_sh,
            "#!/bin/sh\n"
            "# Guard against `-p --sandbox` bug (agy 1.5.14 requires prompt argument after -p)\n"
            "prev=''\n"
            "got_p=0\n"
            "for arg in \"$@\"; do\n"
            "  if [ \"$prev\" = \"-p\" ]; then\n"
            "    case \"$arg\" in -*|'') echo 'ERR: -p received flag or empty' >&2; exit 2;; esac\n"
            "    got_p=1\n"
            "  fi\n"
            "  prev=\"$arg\"\n"
            "done\n"
            "[ \"$got_p\" -eq 1 ] || { echo 'ERR: missing -p <prompt>' >&2; exit 2; }\n"
            "echo '1. 结论：PASS'\n"
            "exit 0\n",
        )
        os.chmod(codex_sh, 0o755)
        os.chmod(agy_sh, 0o755)
        env = dict(os.environ)
        env["PATH"] = fake_bin + os.pathsep + env.get("PATH", "")
        r = subprocess.run(
            [
                sys.executable, REVIEW, "cmd", "--mode", "plan", "--section", "S1",
                "--worktree", self.dir, "--task-dir", self.dir,
                "--tier", "L", "--author-family", "gemini", "--fallback", "auto",
            ],
            capture_output=True, text=True, env=env, timeout=30,
        )
        self.assertEqual(r.returncode, 0, f"Fallback should PASS: stdout={r.stdout} stderr={r.stderr}")
        res = json.loads(r.stdout)
        self.assertEqual(res["state"], "PASS")
        self.assertTrue(res["fallback_used"])
        self.assertEqual(res["provider"], "agy")
        self.assertEqual(res["model"], "gemini-4-carbon-high")
        self.assertFalse(res["model"].startswith("claude-"))
        self.assertFalse(res["heterogeneous"])
        art_txt = open(res["artifact"], encoding="utf-8").read()
        self.assertIn("agy -p --sandbox", art_txt)
        self.assertIn("gemini-4-carbon-high", art_txt)
        self.assertIn("同族独立审查", art_txt)
        # Dry-run also exposes Option B fallback plan (M tier -> neon-high, S tier -> hydrogen-high)
        dr = subprocess.run(
            [sys.executable, REVIEW, "cmd", "--mode", "plan", "--worktree", self.dir, "--task-dir", self.dir, "--tier", "M", "--dry-run"],
            capture_output=True, text=True,
        )
        self.assertEqual(json.loads(dr.stdout)["fallback_model"], "gemini-4-neon-xhigh")

    def test_bidirectional_auto_provider_flips_codex_author_to_agy_and_blocks_self_review(self):
        # 1. Default `--provider auto` + `--author-family codex` auto-switches to AGY Gemini (heterogeneous=True, no Opus)
        r_l = subprocess.run(
            [
                sys.executable, REVIEW, "cmd", "--mode", "plan", "--worktree", self.dir, "--task-dir", self.dir,
                "--author-family", "codex", "--tier", "L", "--dry-run",
            ],
            capture_output=True, text=True,
        )
        self.assertEqual(r_l.returncode, 0, r_l.stderr)
        info_l = json.loads(r_l.stdout)
        self.assertEqual((info_l["provider"], info_l["model"]), ("agy", "gemini-4-carbon-high"))
        self.assertTrue(info_l["heterogeneous"])
        self.assertEqual(info_l["argv"][:4], ["agy", "--sandbox", "--dangerously-skip-permissions", "--model"])

        r_m = subprocess.run(
            [
                sys.executable, REVIEW, "cmd", "--mode", "plan", "--worktree", self.dir, "--task-dir", self.dir,
                "--author-family", "codex", "--tier", "M", "--effort", "high", "--dry-run",
            ],
            capture_output=True, text=True,
        )
        self.assertEqual(r_m.returncode, 0, r_m.stderr)
        self.assertEqual(json.loads(r_m.stdout)["model"], "gemini-4-neon-xhigh")

        # 2. Explicit `--provider codex --author-family codex` without `--allow-same-family` is blocked (rc=3)
        blocked = subprocess.run(
            [
                sys.executable, REVIEW, "cmd", "--mode", "plan", "--worktree", self.dir, "--task-dir", self.dir,
                "--provider", "codex", "--author-family", "codex", "--dry-run",
            ],
            capture_output=True, text=True,
        )
        self.assertEqual(blocked.returncode, 3)
        self.assertIn("禁止同源自审", json.loads(blocked.stdout)["reason"])

        # 3. Explicit `--allow-same-family` overrides guard when explicitly authorized
        allowed = subprocess.run(
            [
                sys.executable, REVIEW, "cmd", "--mode", "plan", "--worktree", self.dir, "--task-dir", self.dir,
                "--provider", "codex", "--author-family", "codex", "--allow-same-family", "--dry-run",
            ],
            capture_output=True, text=True,
        )
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertFalse(json.loads(allowed.stdout)["heterogeneous"])

    def test_append_ledger_marker_fixes_missing_trailing_newline_and_deduplicates(self):
        spec = importlib.util.spec_from_file_location("agent_ops_review_mod", REVIEW)
        rev = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(rev)
        ledger = os.path.join(self.dir, "review-ledger.md")
        sha1, sha2 = "1" * 64, "2" * 64
        r1 = {
            "gate": 2, "round": 1, "repo": "demo-app", "scope_sha": sha1,
            "verdict": "FAIL", "must_fix": 1, "reviewer": "codex",
            "reviewed_at": "2026-11-30T15:12:24+08:00", "artifact": "review-2026-11-30-g2.md",
        }
        r2 = {
            "gate": 2, "round": 2, "repo": "demo-app", "scope_sha": sha2,
            "verdict": "PASS", "must_fix": 0, "reviewer": "codex",
            "reviewed_at": "2026-11-30T15:35:04+08:00", "artifact": "review-2026-11-30-g2-r2.md",
        }
        mk1 = rev.MARKER_HEAD + json.dumps(r1, ensure_ascii=False, separators=(",", ":")) + rev.MARKER_TAIL
        mk2 = rev.MARKER_HEAD + json.dumps(r2, ensure_ascii=False, separators=(",", ":")) + rev.MARKER_TAIL

        # Existing file WITHOUT trailing newline
        write_text(ledger, mk1)
        written = rev.append_ledger_marker(ledger, mk2, r2)
        self.assertTrue(written)
        content = open(ledger, encoding="utf-8").read()
        self.assertNotIn("--><!--", content)
        self.assertTrue(content.endswith("\n"))
        self.assertEqual(len(content.splitlines()), 2)

        # Duplicate append with identical (gate, round, repo, scope_sha, verdict, must_fix, artifact) must dedupe
        r2_dup = dict(r2, reviewed_at="2026-11-30T15:36:00+08:00")
        mk2_dup = rev.MARKER_HEAD + json.dumps(r2_dup, ensure_ascii=False, separators=(",", ":")) + rev.MARKER_TAIL
        written_dup = rev.append_ledger_marker(ledger, mk2_dup, r2_dup)
        self.assertFalse(written_dup)
        self.assertEqual(len(open(ledger, encoding="utf-8").read().splitlines()), 2)

    def test_gate_prompt_stop_loss_r2_focus_and_exemptions(self):
        # 1. Round 1 gate dry-run with repeatable --exemption
        r1 = subprocess.run(
            [
                sys.executable, REVIEW, "cmd", "--mode", "gate", "--worktree", self.dir,
                "--task-dir", self.dir, "--gate", "19", "--round", "1",
                "--exemption", "848-G20-A: 7 protected baseline files stay 0 diff",
                "--exemption", "PR891: <16ms single-frame legal-confirm forced-logout accepted",
                "--dry-run",
            ],
            capture_output=True, text=True,
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)
        info1 = json.loads(r1.stdout)
        self.assertFalse(info1["r2_focused"])
        self.assertEqual(len(info1["exemptions"]), 2)
        p1 = open(info1["prompt_file"], encoding="utf-8").read()
        self.assertIn("已拍板豁免与硬边界", p1)
        self.assertIn("848-G20-A: 7 protected baseline files stay 0 diff", p1)
        self.assertIn("PR891: <16ms single-frame legal-confirm forced-logout accepted", p1)
        self.assertIn("0 diff 保护的既有基线文件", p1)
        self.assertIn("极窄毫秒级跨链路交错", p1)
        self.assertNotIn("第 2 轮聚焦约束", p1)

        # 2. Round 2 gate dry-run activates incremental-focus anti-snowball constraint by default
        r2 = subprocess.run(
            [
                sys.executable, REVIEW, "cmd", "--mode", "gate", "--worktree", self.dir,
                "--task-dir", self.dir, "--gate", "19", "--round", "2",
                "--exemption", "848-G20-A",
                "--dry-run",
            ],
            capture_output=True, text=True,
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)
        info2 = json.loads(r2.stdout)
        self.assertTrue(info2["r2_focused"])
        p2 = open(info2["prompt_file"], encoding="utf-8").read()
        self.assertIn("第 2 轮聚焦约束（防滚雪球）", p2)
        self.assertIn("严禁满仓重扫本轮未改动的既有旧文件", p2)

        # 3. Explicit --r2-full-rescan disables Round 2 incremental focus
        r2_full = subprocess.run(
            [
                sys.executable, REVIEW, "cmd", "--mode", "gate", "--worktree", self.dir,
                "--task-dir", self.dir, "--gate", "19", "--round", "2",
                "--r2-full-rescan", "--dry-run",
            ],
            capture_output=True, text=True,
        )
        self.assertEqual(r2_full.returncode, 0, r2_full.stderr)
        info2f = json.loads(r2_full.stdout)
        self.assertFalse(info2f["r2_focused"])
        p2f = open(info2f["prompt_file"], encoding="utf-8").read()
        self.assertNotIn("第 2 轮聚焦约束", p2f)

        # 4. Plan mode also honors --exemption and records it in saved artifact header
        fake_bin = os.path.join(self.dir, "bin_ex")
        os.makedirs(fake_bin, exist_ok=True)
        codex_sh = os.path.join(fake_bin, "codex")
        write_text(
            codex_sh,
            "#!/bin/sh\n"
            "out=''\nprev=''\nfor arg in \"$@\"; do\n"
            "  if [ \"$prev\" = \"-o\" ]; then out=\"$arg\"; fi\n"
            "  prev=\"$arg\"\ndone\n"
            "cat > /dev/null\n"
            "echo '1. 结论：PASS' > \"$out\"\nexit 0\n",
        )
        os.chmod(codex_sh, 0o755)
        env = dict(os.environ)
        env["PATH"] = fake_bin + os.pathsep + env.get("PATH", "")
        rp = subprocess.run(
            [
                sys.executable, REVIEW, "cmd", "--mode", "plan", "--section", "S2",
                "--worktree", self.dir, "--task-dir", self.dir,
                "--exemption", "UI-only PR excludes downstream pipeline",
            ],
            capture_output=True, text=True, env=env, timeout=30,
        )
        self.assertEqual(rp.returncode, 0, rp.stderr)
        res_p = json.loads(rp.stdout)
        self.assertEqual(res_p["state"], "PASS")
        art_txt = open(res_p["artifact"], encoding="utf-8").read()
        self.assertIn("已拍板豁免：UI-only PR excludes downstream pipeline", art_txt)


if __name__ == "__main__":
    unittest.main()
