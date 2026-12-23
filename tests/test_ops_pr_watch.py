"""Unit tests for pr_watch.py and `ops.py pr probe|watch`."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import config  # type: ignore
import pr_watch  # type: ignore
import store  # type: ignore
import events  # type: ignore


class PrWatchTests(unittest.TestCase):
    def setUp(self):
        self.state = tempfile.mkdtemp()
        self._old_state_env = os.environ.get("AGENT_OPS_STATE_DIR")
        self._old_state_root = config.STATE_ROOT
        self._old_telem_dir = config.TELEMETRY_DIR
        os.environ["AGENT_OPS_STATE_DIR"] = self.state
        config.STATE_ROOT = Path(self.state)
        config.TELEMETRY_DIR = Path(self.state) / "telemetry"

    def tearDown(self):
        config.STATE_ROOT = self._old_state_root
        config.TELEMETRY_DIR = self._old_telem_dir
        if self._old_state_env is None:
            os.environ.pop("AGENT_OPS_STATE_DIR", None)
        else:
            os.environ["AGENT_OPS_STATE_DIR"] = self._old_state_env
        shutil.rmtree(self.state, ignore_errors=True)

    def _make_runner(self, frames):
        idx = {"n": 0}

        def runner(args, timeout=30):
            frame = frames[min(idx["n"], len(frames) - 1)]
            if args[:2] == ["pr", "view"]:
                pr_data = frame.get("pr")
                if pr_data is None:
                    idx["n"] += 1
                    return 1, "", "network timeout"
                return 0, json.dumps(pr_data), ""
            if args[:1] == ["api"] and args[1].endswith("/reviews"):
                return 0, json.dumps(frame.get("reviews", [])), ""
            if args[:1] == ["api"] and args[1].endswith("/comments"):
                idx["n"] += 1
                return 0, json.dumps(frame.get("comments", [])), ""
            return 1, "", "unexpected args"

        return runner

    def test_watch_waits_for_checks_and_coderabbit_then_emits_events(self):
        st = store.Store("demo-proj")
        st.upsert_task("t-pr", title="test pr", tier="L", status="waiting_user")
        head = "960251ebb3c4d548e9db1b4dce104f57984ca646"
        frames = [
            # Frame 1: transient gh failure (must not crash or emit false close)
            {"pr": None},
            # Frame 2: checks in progress, CodeRabbit not yet reviewed on head
            {
                "pr": {
                    "number": 834,
                    "state": "OPEN",
                    "headRefOid": head,
                    "baseRefName": "develop",
                    "mergeable": "UNKNOWN",
                    "mergeStateStatus": "UNKNOWN",
                    "reviewDecision": "REVIEW_REQUIRED",
                    "statusCheckRollup": [
                        {"name": "Lint and Contracts", "status": "COMPLETED", "conclusion": "SUCCESS"},
                        {"name": "Tests (shard 0)", "status": "IN_PROGRESS", "conclusion": ""},
                    ],
                },
                "reviews": [],
                "comments": [],
            },
            # Frame 3: all checks settled + CodeRabbit CHANGES_REQUESTED + 1 Major + 1 Minor
            {
                "pr": {
                    "number": 834,
                    "state": "OPEN",
                    "headRefOid": head,
                    "baseRefName": "develop",
                    "mergeable": "MERGEABLE",
                    "mergeStateStatus": "BEHIND",
                    "reviewDecision": "CHANGES_REQUESTED",
                    "statusCheckRollup": [
                        {"name": "Lint and Contracts", "status": "COMPLETED", "conclusion": "SUCCESS"},
                        {"name": "Tests (shard 0)", "status": "COMPLETED", "conclusion": "SUCCESS"},
                        {"name": "Branch Freshness", "status": "COMPLETED", "conclusion": "FAILURE"},
                        {"name": "CodeRabbit", "status": "COMPLETED", "conclusion": "SUCCESS"},
                    ],
                },
                "reviews": [
                    {
                        "id": 6008361449,
                        "user": {"login": "coderabbitai[bot]"},
                        "state": "CHANGES_REQUESTED",
                        "commit_id": head,
                        "submitted_at": "2026-11-21T21:43:02Z",
                    }
                ],
                "comments": [
                    {
                        "id": 4655135638,
                        "user": {"login": "coderabbitai[bot]"},
                        "commit_id": head,
                        "path": "lib/a.dart",
                        "line": 303,
                        "body": "**Major** dispose leak",
                    },
                    {
                        "id": 4655135640,
                        "user": {"login": "coderabbitai[bot]"},
                        "commit_id": head,
                        "path": "lib/a.dart",
                        "line": 738,
                        "body": "**Minor** unhandled future",
                    },
                ],
            },
        ]
        res = pr_watch.watch_pr(
            project_id="demo-proj",
            repo="example-org/demo-app",
            pr_number=834,
            expected_head=head,
            task_id="t-pr",
            wait_checks=True,
            wait_coderabbit=True,
            interval_sec=0.01,
            timeout_sec=10.0,
            runner=self._make_runner(frames),
            sleep_fn=lambda _: None,
        )
        self.assertEqual(res["status"], "SETTLED")
        snap = res["snapshot"]
        self.assertTrue(snap["baseline_behind"])
        self.assertTrue(snap["coderabbit_settled"])
        self.assertEqual(snap["coderabbit_inline_count"], 2)
        self.assertEqual(snap["coderabbit_inlines"][0]["severity"], "major")
        self.assertEqual(snap["coderabbit_inlines"][1]["severity"], "minor")
        self.assertEqual([c["name"] for c in snap["checks"]["failed"]], ["Branch Freshness"])

        evs = events.recent_events("demo-proj", limit=20)
        ev_types = [e["type"] for e in evs]
        for expected in ("pr.baseline_behind", "pr.coderabbit_reviewed", "pr.checks_settled", "pr.watch_done"):
            self.assertIn(expected, ev_types)

        task = st.get_task("t-pr")
        self.assertEqual(task["meta"]["pr_watch"]["state"], "settled")
        self.assertEqual(task["meta"]["pr_watch"]["coderabbit_inline_count"], 2)

    def test_head_changed_stops_immediately(self):
        frames = [
            {
                "pr": {
                    "number": 834,
                    "state": "OPEN",
                    "headRefOid": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                    "baseRefName": "develop",
                    "mergeable": "MERGEABLE",
                    "mergeStateStatus": "CLEAN",
                    "reviewDecision": "REVIEW_REQUIRED",
                    "statusCheckRollup": [],
                },
                "reviews": [],
                "comments": [],
            }
        ]
        res = pr_watch.watch_pr(
            project_id="demo-proj",
            repo="example-org/demo-app",
            pr_number=834,
            expected_head="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            runner=self._make_runner(frames),
            sleep_fn=lambda _: None,
        )
        self.assertEqual(res["status"], "HEAD_CHANGED")

    def test_ops_cli_pr_help(self):
        r = subprocess.run([sys.executable, os.path.join(ROOT, "ops.py"), "pr", "-h"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("watch", r.stdout)
        self.assertIn("probe", r.stdout)
        self.assertIn("bug-check", r.stdout)

    def test_bug_check_precheck_incremental_deferral_and_seed(self):
        from unittest.mock import patch
        sot_dir = os.path.join(self.state, "sot")
        os.makedirs(sot_dir, exist_ok=True)
        self.enterContext(patch.object(config, "load_project_config", return_value={"id": "demo-proj", "sot_dir": sot_dir}))
        issues_state = [
            {
                "number": 617,
                "title": "Bug A newest",
                "updatedAt": "2026-12-01T02:00:00Z",
                "url": "https://github.com/example-org/issues/issues/617",
                "labels": [{"name": "bug"}, {"name": "priority/P1"}],
                "assignees": [{"login": "dev-user"}],
            },
            {
                "number": 640,
                "title": "Bug B second",
                "updatedAt": "2026-11-30T02:00:00Z",
                "url": "https://github.com/example-org/issues/issues/640",
                "labels": [{"name": "bug"}],
                "assignees": [{"login": "dev-user"}],
            },
            {
                "number": 638,
                "title": "Bug C oldest",
                "updatedAt": "2026-11-29T02:00:00Z",
                "url": "https://github.com/example-org/issues/issues/638",
                "labels": [{"name": "bug"}],
                "assignees": [{"login": "dev-user"}],
            },
        ]

        def runner(args, timeout=20.0):
            return 0, json.dumps(issues_state), ""

        sd = os.path.join(self.state, "bug-state")
        bug_repo = "example-org/issues"
        r1 = pr_watch.bug_check("demo-proj", repo=bug_repo, max_items=2, state_dir=sd, runner=runner)
        self.assertTrue(r1["changed"])
        self.assertEqual([c["number"] for c in r1["changes"]], [617, 640])
        self.assertEqual(r1["deferred_count"], 1)
        self.assertTrue(os.path.isfile(r1["delta_path"]))

        hold = pr_watch.bug_check("demo-proj", repo=bug_repo, max_items=2, state_dir=sd, runner=runner)
        self.assertEqual(hold["status"], "awaiting_receipt")
        self.enterContext(patch.object(pr_watch, "triage_receipt", return_value="delivered"))

        r2 = pr_watch.bug_check("demo-proj", repo=bug_repo, max_items=2, state_dir=sd, runner=runner)
        self.assertTrue(r2["changed"])
        self.assertEqual([c["number"] for c in r2["changes"]], [638])
        self.assertEqual(r2["deferred_count"], 0)

        r3 = pr_watch.bug_check("demo-proj", repo=bug_repo, max_items=2, state_dir=sd, runner=runner)
        self.assertFalse(r3["changed"])
        self.assertEqual(r3["changes"], [])

        issues_state[1]["updatedAt"] = "2026-12-01T08:00:00Z"
        issues_state.pop(2)
        r4 = pr_watch.bug_check("demo-proj", repo=bug_repo, max_items=2, state_dir=sd, runner=runner)
        self.assertTrue(r4["changed"])
        self.assertEqual([c["number"] for c in r4["changes"]], [640])
        self.assertEqual(r4["changes"][0]["reason"], "updated")
        self.assertEqual(r4["pruned"], ["638"])

        issues_state.append({
            "number": 655,
            "title": "Seeded bug",
            "updatedAt": "2026-12-01T09:00:00Z",
            "url": "https://github.com/example-org/issues/issues/655",
            "labels": [{"name": "bug"}],
            "assignees": [{"login": "dev-user"}],
        })
        r5 = pr_watch.bug_check("demo-proj", repo=bug_repo, seed=True, state_dir=sd, runner=runner)
        self.assertFalse(r5["changed"])
        r6 = pr_watch.bug_check("demo-proj", repo=bug_repo, state_dir=sd, runner=runner)
        self.assertFalse(r6["changed"])


if __name__ == "__main__":
    unittest.main()
