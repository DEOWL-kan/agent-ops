"""Unit tests for agent-ops Batch B2 (collect.py, adapters, serve.py, static/index.html)."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

AGENT_OPS_DIR = Path(__file__).resolve().parent.parent
if str(AGENT_OPS_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_OPS_DIR))

import collect
import serve
import adapters


class TestOpsBoard(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agent-ops-b2-test-")
        self.state_root = Path(self._tmp.name).resolve()
        self._old_env = os.environ.get("AGENT_OPS_STATE_DIR")
        os.environ["AGENT_OPS_STATE_DIR"] = str(self.state_root)
        os.environ["AGENT_OPS_QUIET"] = "1"
        self.project_configs = []
        for project in ("demo-app", "proj-b"):
            root = self.state_root / "workspace" / project
            sot = root / "tasks"
            sot.mkdir(parents=True)
            cfg = {"id": project, "name": project.upper(), "adapter": "generic", "root": str(root), "sot_dir": str(sot)}
            if project == "demo-app":
                cfg["repos"] = [{"id": "app-repo", "github": "Example/app", "base_branch": "develop"}]
                cfg["leases"] = {"cpu_heavy": {"capacity": 2}}
                subprocess.run(["git", "init", "-q", str(root / "app-repo")], check=True)
                artifact = sot / "sample-task-2026-11-21" / "task.md"
                artifact.parent.mkdir()
                artifact.write_text("Model gpt-6.3-astra\n")
            self.project_configs.append(cfg)
        self.enterContext(patch.object(collect.config, "list_projects", return_value=self.project_configs))
        self.enterContext(patch.object(collect.config, "load_project_config",
                                       side_effect=lambda project: next(p for p in self.project_configs if p["id"] == project)))
        self.project_dir = self.state_root / "demo-app"

        # Seed telemetry file with ctx % and tok/s
        telem_dir = self.state_root / "telemetry"
        telem_dir.mkdir(parents=True, exist_ok=True)
        sample_telem = {
            "host": "agy",
            "session_id": "test-session-01",
            "model": "gemini-4-argon-high",
            "effort": "high",
            "ctx_tokens": 185000,
            "ctx_window": 1000000,
            "ctx_pct": 18.5,
            "tok_per_sec": 74.6,
            "rolling_tok_per_sec": 68.2,
            "last_out_tokens": 410,
            "last_turn_sec": 5.5,
            "agent_state": "working",
            "seat_id": "w2-board",
            "project_id": "demo-app",
            "updated_epoch": time.time(),
            "updated_at": "2026-11-21T02:55:00+08:00",
        }
        (telem_dir / "agy-test-session-01.json").write_text(
            json.dumps(sample_telem), encoding="utf-8"
        )

        # Seed lightweight ops.db for demo-app
        pr_state_dir = self.state_root / "demo-app"
        pr_state_dir.mkdir(parents=True, exist_ok=True)
        db_path = pr_state_dir / "ops.db"
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                "CREATE TABLE tasks (task_id TEXT PRIMARY KEY, project_id TEXT, title TEXT, tier TEXT, "
                "status TEXT, assigned_seat TEXT, epoch INTEGER, repo TEXT, pr_number INTEGER, meta_json TEXT)"
            )
            conn.execute(
                "INSERT INTO tasks VALUES ('b2-board', 'demo-app', 'Live SSE Board', 'L', 'running', 'w2-board', 1, '', NULL, '{}')"
            )
            conn.execute(
                "CREATE TABLE leases (resource_id TEXT, slot INTEGER, holder_run_id TEXT, holder_pid INTEGER, holder_seat TEXT, acquired_at REAL, expires_at REAL, PRIMARY KEY(resource_id, slot))"
            )
            conn.execute(
                "INSERT INTO leases VALUES ('cpu_heavy', 0, 'run-1', ?, 'w2-board', ?, ?)",
                (os.getpid(), time.time(), time.time() + 1200),
            )
            conn.execute(
                "CREATE TABLE file_locks (file_path TEXT PRIMARY KEY, holder_task_id TEXT, holder_seat TEXT, acquired_at REAL)"
            )
            conn.execute(
                "INSERT INTO file_locks VALUES ('/tmp/agent-ops/collect.py', 'b2-board', 'w2-board', ?)",
                (time.time(),),
            )
            conn.commit()
        finally:
            conn.close()

        # Seed events.jsonl
        events_path = pr_state_dir / "events.jsonl"
        events_path.write_text(
            json.dumps(
                {
                    "id": "evt-1",
                    "ts": time.time(),
                    "iso_time": "2026-11-21T02:55:01+08:00",
                    "project_id": "demo-app",
                    "type": "task.started",
                    "task_id": "b2-board",
                    "seat_id": "w2-board",
                    "payload": {"msg": "started B2"},
                }
            )
            + "\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        if self._old_env is None:
            os.environ.pop("AGENT_OPS_STATE_DIR", None)
        else:
            os.environ["AGENT_OPS_STATE_DIR"] = self._old_env
        self._tmp.cleanup()

    def test_collect_snapshot_completeness(self) -> None:
        """① Test collect_snapshot() structure completeness (telemetry tok_per_sec, 4 pools, projects, observed_at)."""
        snap = collect.collect_snapshot(state_root=self.state_root)
        self.assertIn("observed_at", snap)
        self.assertIsInstance(snap["observed_at"], str)
        self.assertIn("stale", snap)

        # Telemetry & tok_per_sec verification
        self.assertIn("telemetry", snap)
        sessions = snap["telemetry"]["sessions"]
        self.assertGreaterEqual(len(sessions), 1)
        s0 = sessions[0]
        self.assertEqual(s0["session_id"], "test-session-01")
        self.assertAlmostEqual(s0["tok_per_sec"], 74.6)
        self.assertAlmostEqual(s0["ctx_pct"], 18.5)

        # 4 Model Pools verification
        self.assertIn("model_pools", snap)
        for pool_key in ("agy_gemini", "agy_claude", "agy_gpt", "codex_cli"):
            self.assertIn(pool_key, snap["model_pools"])

        # Projects & SQLite state verification
        self.assertIn("projects", snap)
        self.assertIn("demo-app", snap["projects"])
        self.assertIn("proj-b", snap["projects"])
        pr_proj = snap["projects"]["demo-app"]
        self.assertIn("observed_at", pr_proj)
        self.assertIn("worktrees", pr_proj)
        self.assertIn("tasks", pr_proj)
        self.assertEqual(len(pr_proj["db_tasks"]), 1)
        self.assertEqual(len(snap["file_locks"]), 1)
        self.assertEqual(len(snap["events"]), 1)

        # Verify board-snapshot.json atomic write & 0600 permissions
        snap_file = self.state_root / "board-snapshot.json"
        self.assertTrue(snap_file.is_file())
        mode = stat.S_IMODE(snap_file.stat().st_mode)
        self.assertEqual(mode, 0o600)

    def test_live_pipeline_uses_current_head_freezes_and_seats(self) -> None:
        head = "d5006ef5a144" + "b" * 28
        old_head = "56ed8af5213c" + "c" * 28
        frozen = "沙箱测试 · 第七轮冻结"
        db = self.project_dir / "ops.db"
        with closing(sqlite3.connect(db)) as conn, conn:
            for task, number, status, meta in [
                ("pr834", 834, "blocked", {"review_round": 2, "must_fix": 2, "freeze_reason": frozen}),
                ("pr848", 848, "waiting_user", {"review_round": 2}),
                ("b4-pr3", None, "running", {"human_confirmation_required": True, "review_verdict": "FAIL"}),
                ("pr841", 841, "waiting", {"phase": "waiting_review", "pushed_head": old_head}),
                ("pr894", 894, "waiting", {}),
                ("pr900", 900, "waiting", {}),
                ("pr910", 910, "done", {"merged_at": "2026-12-01"}),
                ("pr911", 911, "waiting", {"phase": "gate1_review_pass_waiting_gate2"}),
                ("pr912", 912, "waiting", {}),
            ]:
                conn.execute("INSERT INTO tasks VALUES (?, 'demo-app', ?, 'M', ?, 'w2-board', 1, 'app-repo', ?, ?)",
                             (task, task, status, number, json.dumps(meta)))
        self._write_state("scout-state.json", {
            "Example/app#834": {"state": "OPEN", "head_sha": head, "tech_checks_all_green": True,
                                "governance_flow_failed": True, "failed_checks": []},
            "Example/app#841": {"state": "OPEN", "head_sha": head, "tech_checks_all_green": True,
                                "coderabbit_state": "APPROVED", "latest_human_review_state": "APPROVED",
                                "latest_human_review_matches_head": False, "latest_human_review_id": 1221,
                                "latest_human_review_user": "alice",
                                "pr_url": "https://github.com/Example/app/pull/841"},
            "Example/app#894": {"state": "OPEN", "head_sha": head, "tech_checks_all_green": False},
            "Example/app#900": {"state": "OPEN", "checks_all_settled": True, "checks_all_green": True,
                                "review_decision": "APPROVED", "head_sha": head, "tech_checks_all_green": True,
                                "coderabbit_state": "APPROVED", "latest_human_review_state": "APPROVED",
                                "latest_human_review_matches_head": True, "latest_human_review_user": "alice"},
            "Example/app#910": {"state": "MERGED"},
            "Example/app#911": {"state": "OPEN", "head_sha": head, "tech_checks_all_green": True,
                                "checks_all_green": False, "governance_flow_failed": True,
                                "coderabbit_state": "APPROVED"},
            "Example/app#912": {"state": "OPEN", "head_sha": head, "tech_checks_all_green": True,
                                "checks_all_green": False, "checks_all_settled": False,
                                "coderabbit_state": "APPROVED", "latest_human_review_state": "PENDING"},
            "Example/web#841": {"state": "OPEN", "head_sha": head, "tech_checks_all_green": False,
                                "tech_failed_checks": ["build"], "coderabbit_state": "APPROVED"},
        })
        self._write_state("seats.json", {"w2-board": {"title": "看板执行席", "model": "gemini-4-carbon-high",
                                                     "preset": "writer", "workdir": "/fixture"}})
        project = collect.collect_snapshot("demo-app", self.state_root)["projects"]["demo-app"]
        board = project["live_board"]
        self.assertEqual(board["kpis"]["need_user"], 3)
        self.assertEqual({n["task_id"] for n in board["needs_user"]}, {"pr834", "pr848", "b4-pr3"})
        self.assertEqual(board["needs_user"][0]["reason"], frozen)
        items = {i["task_id"] or i["pr_badge"]["repo"]: i for i in board["pipeline_items"]}
        self.assertEqual((items["pr834"]["stage_index"], items["pr834"]["stages"][3]["state"]), (4, "blocked"))
        self.assertEqual(items["pr834"]["pr_badge"]["tech_ci"], "green")
        self.assertEqual((items["pr841"]["group"], items["pr841"]["stage_index"]), ("waiting_external", 4))
        self.assertEqual(items["pr841"]["owner_label"], "待 @alice 评审")
        self.assertEqual(items["pr841"]["pr_badge"]["review_id"], 1221)
        self.assertEqual(items["pr894"]["stage_index"], 3)
        self.assertEqual(items["Example/web"]["pr_badge"]["tech_ci"], "failed")
        self.assertEqual(items["Example/web"]["status_label"], "CI 未通过")
        self.assertEqual(items["pr900"]["group"], "auto_merge")
        for task_id in ("pr911", "pr912"):
            item = items[task_id]
            self.assertEqual((item["group"], item["stage_index"]), ("waiting_external", 4))
            self.assertNotIn("自动合入", item["owner_label"])
        self.assertEqual(items["pr910"]["owner_label"], "已合入 develop")
        self.assertTrue(all(s["state"] == "done" for s in items["pr910"]["stages"]))
        self.assertEqual(items["b2-board"]["seat_info"]["title"], "看板执行席")
        self.assertEqual(board["active_seats"][0]["task_id"], "b2-board")

    def _write_state(self, name, data):
        (self.project_dir / name).write_text(json.dumps(data, ensure_ascii=False))

    def test_rotation_uses_override_and_provider_threshold_without_44_percent_alarm(self) -> None:
        samples = [
            ("agy-44", "agy", 44.5, "85%", False, False),
            ("agy-78", "agy", 78, "85%", False, True),
            ("agy-custom", "agy", 75, "74%", False, True),
            ("claude-79", "claude", 79.9, "", False, False),
            ("codex-80", "codex", 80, "", False, True),
            ("agy-explicit", "agy", 65, "85%", True, True),
        ]
        for session_id, host, pct, override, explicit, _ in samples:
            row = {"session_id": session_id, "project_id": "demo-app", "host": host, "ctx_pct": pct,
                   "auto_compact_override": override, "needs_rotation": explicit}
            (self.state_root / "telemetry" / f"{session_id}.json").write_text(json.dumps(row))
        board = collect.collect_snapshot("demo-app", self.state_root)["projects"]["demo-app"]["live_board"]
        self.assertEqual({s["session_id"]: s["needs_rotation"] for s in board["active_seats"]
                          if s["session_id"] != "test-session-01"},
                         {sample[0]: sample[-1] for sample in samples})
        self.assertEqual(board["kpis"]["need_user"], 4)

    def test_session_and_task_heartbeats_are_distinct(self):
        import inspect
        import supervisor
        import live_board
        from copy import deepcopy
        now = 1750000000
        cutoff = inspect.signature(supervisor.inspect_health).parameters["stale_run_sec"].default
        def board(age, session=None, *, status="running", epoch=1, finished=None, started=1):
            task = dict(task_id="report", epoch=1, title="report", status=status, assigned_seat="w",
                        worktree="/tmp/test-seat")
            run = dict(task_id="report", epoch=epoch, seat_id="w", model="original", status="running", started_at=started,
                       heartbeat_at=now-age if type(age) in (int,float) else age, finished_at=finished)
            db = dict(tasks=[task],runs=[run],leases=[])
            original = deepcopy(db)
            with patch.object(live_board.time,"time",return_value=now):
                result = live_board.build_live_board(self.project_dir,self.project_configs[0],db,
                                                      [] if session is None else [session])
            self.assertEqual(db,original)
            return result["active_seats"],result["pipeline_items"][0],result["operations"]["health"]["silent_runs"]

        for age in (0,cutoff-1):
            active,row,silent = board(age)
            self.assertEqual((len(active),row["seat_info"]["is_busy"],silent),(1,True,0))
            self.assertIs(row["seat_info"]["silent_run"],False)
        self.assertEqual(len(board(None,started=now-1)[0]),1)
        for age in (cutoff,cutoff+1,86400,None,"not-a-date",True,-3600):
            with self.subTest(age=age):
                active,row,silent = board(age)
                self.assertEqual((active,silent),([],1))
                self.assertEqual(row["seat_info"]["seat_id"],"w")
                self.assertFalse(row["seat_info"]["is_busy"])
                self.assertIs(row["seat_info"]["silent_run"],True)
                self.assertEqual(row["status_label"],"心跳待核实")
                self.assertEqual(row["stages"][0]["state"],"unknown")
        for kw in (dict(epoch=0),dict(finished=now-1),dict(status="done"),dict(status="archived"),
                   dict(status="failed"),dict(status="error"),dict(status="superseded")):
            active,row,silent = board(86400,**kw)
            self.assertIs(row["seat_info"]["silent_run"],False)
            self.assertEqual((active,silent),([],0))
            self.assertNotEqual(row["status_label"],"心跳待核实")
        for state in ("idle","working"):
            session = dict(session_id="new",seat_id="w",model="gemini",cwd="/tmp/test-seat",
                           stale=False,agent_state=state)
            active,row,silent = board(86400,session)
            self.assertEqual((len(active),active[0]["is_busy"],active[0]["task_id"]),(1,state=="working",None))
            self.assertEqual((active[0]["model"],row["seat_info"]["model"]),("gemini","original"))
            self.assertIs(row["seat_info"]["silent_run"],True)
            self.assertFalse(row["seat_info"]["is_busy"])
            self.assertEqual(silent,1)
        self.assertTrue(board(1)[1]["seat_info"]["is_busy"])

    def test_silent_run_preserves_pr_blocker_and_decision(self):
        import live_board
        run = dict(task_id="report",seat_id="w",epoch=1,status="running",heartbeat_at=time.time()-86400)
        cases = [
            ("有合并冲突",1,dict(mergeable="CONFLICTING")),
            ("CI 未通过",3,dict(failed_checks=["build"])),
            ("评审待修",4,dict(latest_human_review_state="CHANGES_REQUESTED",latest_human_review_matches_head=True)),
            ("流程阻塞",4,dict(governance_flow_failed=True,review_decision="APPROVED")),
            ("评审阻塞",4,dict(review_decision="CHANGES_REQUESTED")),
            ("待拍板",4,dict(failed_checks=["build"])),
            ("草稿",1,dict(is_draft=True)),
        ]
        for label,stage,scout in cases:
            for phase in ("","fixing","reviewing"):
                with self.subTest(label=label,phase=phase):
                    frozen = label=="待拍板"
                    meta = dict(phase=phase,human_confirmation_required=frozen,freeze_reason="请确认拆分")
                    task = dict(task_id="report",title="Test",repo="Example/demo",pr_number=1,epoch=1,
                                status="running",meta=meta)
                    self._write_state("scout-state.json",{"Example/demo#1":dict(scout,state="OPEN")})
                    b = live_board.build_live_board(self.project_dir,self.project_configs[0],
                                                   dict(tasks=[task],runs=[run],leases=[]),[])
                    row, = b["pipeline_items"]
                    self.assertEqual((b["active_seats"],b["operations"]["health"]["silent_runs"]),([],1))
                    self.assertIs(row["seat_info"]["is_busy"],False)
                    self.assertIs(row["seat_info"]["silent_run"],True)
                    self.assertEqual((row["status_label"],row["stage_index"]),(label,stage))
                    blocked = label!="草稿"
                    self.assertIs(row["blocked"],blocked)
                    self.assertEqual(row["stages"][stage-1]["state"],"blocked" if blocked else "unknown")
                    expected = "need_user" if frozen else "waiting_external" if label=="评审阻塞" else "working"
                    self.assertEqual(row["group"],expected)
                    self.assertEqual((b["kpis"]["need_user"],len(b["needs_user"])),(int(frozen),int(frozen)))
                    if frozen:
                        self.assertEqual(b["needs_user"][0]["reason"],"请确认拆分")

    def test_slim_runs_and_sql_event_fallback(self) -> None:
        with closing(sqlite3.connect(self.project_dir / "ops.db")) as conn, conn:
            conn.execute("CREATE TABLE runs (run_id TEXT PRIMARY KEY, task_id TEXT, epoch INTEGER, seat_id TEXT, "
                         "status TEXT, started_at REAL, heartbeat_at REAL, finished_at REAL)")
            conn.executemany("INSERT INTO runs VALUES (?, 'b2-board', 0, 'old', 'done', 0, 0, ?)",
                             [(f"past-{i}", i) for i in reversed(range(403))])
            conn.execute("INSERT INTO runs VALUES ('active', 'b2-board', 1, 'run-seat', 'running', 0, 0, NULL)")
            conn.execute("CREATE TABLE events (id TEXT, ts REAL, type TEXT, payload_json TEXT)")
            conn.execute("""INSERT INTO events VALUES ('sql-evt', 1, 'worker.done', '{"status":"done"}')""")
        (self.project_dir / "events.jsonl").unlink()
        (self.project_dir / "scout-state.json").write_text("{")
        snap = collect.collect_snapshot("demo-app", self.state_root)
        project = snap["projects"]["demo-app"]
        self.assertEqual([r["run_id"] for r in project["runs"]], ["active"] + [f"past-{i}" for i in range(402, 377, -1)])
        self.assertEqual(len(snap["runs"]), 26)
        self.assertEqual(project["live_board"]["pipeline_items"][0]["seat_info"]["seat_id"], "run-seat")
        self.assertEqual(snap["events"][0]["payload"]["status"], "done")
        self.assertEqual(set(snap["projects"]), {"demo-app"})
        self.assertFalse(snap["stale"])

    def test_http_server_routes_and_path_traversal_guard(self) -> None:
        """② Start ThreadingHTTPServer on random free port; test GET /, /api/snapshot, /artifacts/ & traversal guard."""
        server = serve.create_server(
            host="127.0.0.1", port=0, state_root=self.state_root, sse_interval=0.5
        )
        host, port = server.server_address[:2]
        base_url = f"http://{host}:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        try:
            # 1) GET / -> 200 HTML
            with urllib.request.urlopen(f"{base_url}/", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                ctype = resp.headers.get("Content-Type", "")
                self.assertIn("text/html", ctype)
                html = resp.read().decode("utf-8")
                self.assertIn("开发进度与席位看板", html)
                self.assertIn("tok/s", html)
                self.assertIn('id="sec-pipeline"', html)

            # 2) GET /api/snapshot -> 200 JSON
            with urllib.request.urlopen(f"{base_url}/api/snapshot?project=all", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn("no-store", resp.headers.get("Cache-Control", ""))
                data = json.loads(resp.read().decode("utf-8"))
                self.assertIn("observed_at", data)
                self.assertIn("projects", data)
                self.assertIn("demo-app", data["projects"])
                self.assertIn("AGY Gemini 4", data["model_pools"]["agy_gemini"]["label"])

            with urllib.request.urlopen(f"{base_url}/api/snapshot?project=demo-app", timeout=5) as resp:
                scoped = json.load(resp)
                self.assertEqual(set(scoped["projects"]), {"demo-app"})
                self.assertIn("live_board", scoped["projects"]["demo-app"])
                self.assertFalse(scoped["stale"])
            for view, fields in (("details", {"worktrees", "artifacts"}), ("full", {"prs", "seats", "tasks"})):
                with urllib.request.urlopen(f"{base_url}/api/snapshot?project=demo-app&view={view}", timeout=5) as resp:
                    self.assertLessEqual(fields, json.load(resp)["projects"]["demo-app"].keys())

            # 3) SSE shares the HTTP project scope and sends a heartbeat when nothing changes.
            with urllib.request.urlopen(f"{base_url}/api/events?project=demo-app&once=1", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn("text/event-stream", resp.headers.get("Content-Type", ""))
                raw_sse = resp.read().decode("utf-8")
                self.assertIn("event: snapshot", raw_sse)
                self.assertIn("data: {", raw_sse)
                self.assertEqual(set(json.loads(raw_sse.splitlines()[1][6:])["projects"]), {"demo-app"})
            with urllib.request.urlopen(f"{base_url}/api/events?project=demo-app", timeout=5) as resp:
                self.assertEqual(resp.readline().strip(), b"event: snapshot")
                self.assertTrue(resp.readline().startswith(b"data: "))
                resp.readline()
                self.assertEqual(resp.readline().strip(), b"event: heartbeat")

            # 4) GET /artifacts/demo-app/... valid same-origin artifact access
            valid_artifact_url = (
                f"{base_url}/artifacts/demo-app/tasks/sample-task-2026-11-21/task.md"
            )
            with urllib.request.urlopen(valid_artifact_url, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                content = resp.read().decode("utf-8")
                self.assertIn("gpt-6.3-astra", content)

            # 5) GET /artifacts/demo-app/../../etc/passwd & dotfiles (.env) -> 403 Forbidden
            traversal_urls = [
                f"{base_url}/artifacts/demo-app/../../etc/passwd",
                f"{base_url}/artifacts/demo-app/%2e%2e/%2e%2e/etc/passwd",
                f"{base_url}/artifacts/proj-b/../../../etc/passwd",
                f"{base_url}/artifacts/proj-b/.env",
                f"{base_url}/artifacts/demo-app/.agent-dispatch.json",
            ]
            for bad_url in traversal_urls:
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(bad_url, timeout=5)
                try:
                    self.assertEqual(ctx.exception.code, 403, f"expected 403 for {bad_url}")
                finally:
                    ctx.exception.close()

            # 6) Non-loopback Host header (DNS rebinding guard) -> 403 Forbidden
            bad_host_req = urllib.request.Request(
                f"{base_url}/api/snapshot", headers={"Host": "evil.example.com"}
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(bad_host_req, timeout=5)
            try:
                self.assertEqual(ctx.exception.code, 403)
            finally:
                ctx.exception.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_custom_adapter_failure_degrades_to_stale(self) -> None:
        """③ Custom adapter error sets stale=True and collect_error without crashing."""
        def failing_adapter(project_cfg, cmd_runner=None):
            raise RuntimeError("boom")

        with patch.dict(adapters.ADAPTER_MAP, {"broken": failing_adapter}):
            snap = adapters.collect_for_project({"id": "broken", "adapter": "broken"})
        self.assertTrue(snap["stale"])
        self.assertIn("boom", snap["collect_error"])
        self.assertIn("observed_at", snap)

    def test_awaiting_human_review_excludes_local_in_flight_statuses(self) -> None:
        """PRs with local running/waiting_review/frozen_r2_fail status must not count as awaiting human review."""
        import live_board

        scout = {"checks_all_settled": True, "review_decision": "REVIEW_REQUIRED"}
        pr = {
            "state": "OPEN",
            "tech_failed_checks": [],
            "flow_failed_checks": [],
            "reviewer": None,
            "human_review_state": None,
            "review_matches_head": False,
        }
        self.assertTrue(live_board._is_awaiting_human_review("waiting_external", scout, pr, "pr_pushed"))
        self.assertTrue(live_board._is_awaiting_human_review("waiting_external", scout, pr, ""))
        for st in ("running", "waiting_review", "in_review", "frozen_r2_fail", "frozen"):
            self.assertFalse(
                live_board._is_awaiting_human_review("waiting_external", scout, pr, st),
                f"status={st} should be excluded from awaiting_human_prs",
            )
        self.assertFalse(
            live_board._is_awaiting_human_review("waiting_external", {**scout, "baseline_behind": True}, pr, "pr_pushed"),
            "baseline_behind PR needs sync, not human review",
        )

    def test_board_auto_sync_lifecycle_and_waiting_review(self) -> None:
        """Auto-sync: worker.done closes runs, scout terminal PR archives/merges task, board renders waiting_review & reviewer_actor."""
        import argparse
        import config
        import live_board
        import ops
        import pr_watch
        import store

        db_file = self.project_dir / "ops.db"
        db_file.unlink()
        with patch.object(config, "STATE_ROOT", self.state_root):
            st = store.Store("demo-app")
            st.upsert_task("sync-t1", title="Sync Task 1", tier="L", status="pending")
            st.upsert_task("sync-t2", title="Sync Task 2", tier="L", status="running", assigned_seat="w2", pr_number=999, repo="Example/app")
            run = st.start_run("sync-t1", 1, seat_id="w1", host="codex", model="gpt-6.3-astra")
            st.acquire_lease("cpu_heavy", run["run_id"], holder_pid=os.getpid(), holder_seat="w1")

            # 1) worker.done automatically closes open run, frees lease, moves task running -> waiting_review
            with patch.object(ops.seats, "list_seats", return_value=[]):
                rc = ops.cmd_event(argparse.Namespace(
                    project="demo-app", action="emit", type="worker.done",
                    task_id="sync-t1", seat_id="w1", dedupe_id="d1",
                    payload=json.dumps({"epoch": 1, "scope_sha": "a" * 64}),
                    consumer="c", limit=10, peek=False,
                ))
            self.assertEqual(rc, 0)
            self.assertEqual(st.list_runs("sync-t1", active_only=True), [])
            self.assertEqual(st.list_leases("cpu_heavy"), [])
            t1 = st.get_task("sync-t1")
            self.assertEqual(t1["status"], "waiting_review")
            self.assertEqual(t1["scope_sha"], "a" * 64)

            # Board renders PR-less waiting_review in working stage 2 (待异构审), not backlog, and ignores closed run
            board = live_board.build_live_board(
                self.project_dir, self.project_configs[0],
                dict(tasks=[t1], runs=st.list_runs("sync-t1"), leases=[]), [],
            )
            row1, = board["pipeline_items"]
            self.assertEqual((row1["group"], row1["stage_index"], row1["status_label"]), ("working", 2, "待异构审"))
            self.assertEqual(board["active_seats"], [])

            # Reviewing stage uses reviewer_actor metadata instead of writer family
            t1_rev = dict(t1, status="reviewing", meta_json=json.dumps({"phase": "heterogeneous_review", "reviewer_actor": "AGY 席"}))
            board_rev = live_board.build_live_board(
                self.project_dir, self.project_configs[0],
                dict(tasks=[t1_rev], runs=[], leases=[]), [],
            )
            self.assertEqual(board_rev["pipeline_items"][0]["owner_label"], "AGY 席 正在复审")

            # 2) scout terminal PR syncs task to merged/archived before pruning removes snapshot
            st.upsert_task("sync-t1", repo="Example/app", pr_number=1401, status="pr_pushed")
            pr_watch._sync_terminal_pr_to_store("demo-app", "Example/app", 1401, "MERGED", task_id_hint="sync-t1", state_dir=self.project_dir)
            self.assertEqual(st.get_task("sync-t1")["status"], "merged")
            pr_watch._sync_terminal_pr_to_store("demo-app", "Example/app", 999, "CLOSED", state_dir=self.project_dir)
            t2_after = st.get_task("sync-t2")
            self.assertEqual(t2_after["status"], "archived")
            self.assertTrue(t2_after["meta"]["archived_readonly"])
            self.assertFalse(t2_after["meta"]["human_confirmation_required"])

    def test_gc_project_seats_protects_active_and_user_seats(self) -> None:
        """seat gc only removes finished/empty CLI-created folder workspaces and dead registry entries."""
        import config
        import seats
        import store

        db_file = self.project_dir / "ops.db"
        db_file.unlink()
        root = str(Path(self.project_configs[0]["root"]).resolve())
        with patch.object(config, "STATE_ROOT", self.state_root):
            st = store.Store("demo-app")
            st.upsert_task("t-active", title="In review", tier="L", status="waiting_review", assigned_seat="active-writer")
            st.upsert_task("t-running", title="Running codex", tier="L", status="running", assigned_seat="codex-live-writer")
            st.upsert_task("t-pushed", title="Pushed", tier="L", status="pr_pushed", assigned_seat="pushed-writer")
            (self.project_dir / "seats.json").write_text(json.dumps({
                "controller": {"handle": "term_ctrl", "mode": "orca", "title": "总控"},
                "design-ui-proto": {"handle": "term_design", "mode": "orca", "title": "设计席 · UI原型"},
                "competitor-research": {"handle": "term_comp", "mode": "orca", "title": "竞品分析"},
                "active-writer": {"handle": "term_active", "mode": "orca", "task_id": "t-active"},
                "codex-live-writer": {"handle": "term_codex_live", "mode": "orca", "task_id": "t-running", "title": "Live Codex"},
                "pushed-writer": {"handle": "term_pushed", "mode": "orca", "task_id": "t-pushed"},
                "dead-old-writer": {"handle": "term_gone", "mode": "orca", "task_id": "t-pushed"},
            }), encoding="utf-8")

            old_ms = (time.time() - 7200) * 1000
            ps_payload = {"ok": True, "raw": {"worktrees": [
                {"worktreeId": f"r::{root}::workspace:ctrl", "path": root, "cliCreated": True, "isMainWorktree": False, "displayName": "总控", "lastActivityAt": old_ms, "agents": [{"address": "term_ctrl", "state": "working"}]},
                {"worktreeId": f"r::{root}::workspace:des", "path": root, "cliCreated": True, "isMainWorktree": False, "displayName": "设计席 · UI原型", "lastActivityAt": old_ms, "agents": [{"address": "term_design", "state": "done"}]},
                {"worktreeId": f"r::{root}::workspace:comp", "path": root, "cliCreated": True, "isMainWorktree": False, "displayName": "竞品分析（专席）", "lastActivityAt": old_ms, "agents": [{"address": "term_comp", "state": "done"}]},
                {"worktreeId": f"r::{root}::workspace:act", "path": root, "cliCreated": True, "isMainWorktree": False, "displayName": "Active Writer", "lastActivityAt": old_ms, "agents": [{"address": "term_active", "state": "done"}]},
                {"worktreeId": f"r::{root}::workspace:codexlive", "path": root, "cliCreated": True, "isMainWorktree": False, "displayName": "Live Codex", "lastActivityAt": old_ms, "liveTerminalCount": 2, "agents": []},
                {"worktreeId": f"r::{root}::workspace:manual", "path": root, "cliCreated": False, "isMainWorktree": False, "displayName": "手动窗口", "lastActivityAt": old_ms, "agents": []},
                {"worktreeId": "r::/tmp/other::workspace:x", "path": "/tmp/other", "cliCreated": True, "isMainWorktree": False, "displayName": "Other Repo", "lastActivityAt": old_ms, "agents": []},
                {"worktreeId": f"r::{root}::workspace:pushed", "path": root, "cliCreated": True, "isMainWorktree": False, "displayName": "Pushed Writer", "lastActivityAt": time.time() * 1000, "agents": [{"address": "term_pushed", "state": "done"}]},
                {"worktreeId": f"r::{root}::workspace:empty", "path": root, "cliCreated": True, "isMainWorktree": False, "displayName": "Empty Leftover", "lastActivityAt": old_ms, "liveTerminalCount": 1, "agents": []},
            ]}}
            removed_ids: list[str] = []
            res = seats.gc_project_seats(
                "demo-app",
                apply=True,
                ps_fn=lambda: ps_payload,
                term_list_fn=lambda: (True, [{"handle": "term_codex_live", "worktreeId": f"r::{root}::workspace:codexlive"}]),
                rm_fn=lambda wid: (removed_ids.append(wid) or (0, '{"ok":true}', "")),
            )
            self.assertTrue(res["ok"])
            self.assertEqual(sorted(removed_ids), sorted([f"r::{root}::workspace:pushed", f"r::{root}::workspace:empty"]))
            self.assertEqual(sorted(res["pruned_registry"]), ["dead-old-writer", "pushed-writer"])
            reg_after = json.loads((self.project_dir / "seats.json").read_text(encoding="utf-8"))
            self.assertEqual(sorted(reg_after.keys()), ["active-writer", "codex-live-writer", "competitor-research", "controller", "design-ui-proto"])


if __name__ == "__main__":
    unittest.main()
