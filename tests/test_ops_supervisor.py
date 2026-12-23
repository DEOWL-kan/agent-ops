"""Unit tests for supervisor.py (`ops.py health check|worktrees|clean`) and controller handoff routing."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import config  # type: ignore
import ops  # type: ignore
import seats  # type: ignore
import store  # type: ignore
import supervisor  # type: ignore


def _git(cwd: str, *args: str) -> str:
    r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, check=True)
    return r.stdout.strip()


class SupervisorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.state = os.path.join(self.tmp, "state")
        self.ws = os.path.join(self.tmp, "my-workspace")
        self.sot = os.path.join(self.ws, "tasks")
        os.makedirs(self.state, exist_ok=True)
        os.makedirs(self.sot, exist_ok=True)
        self._old_state_env = os.environ.get("AGENT_OPS_STATE_DIR")
        self._old_state_root = config.STATE_ROOT
        os.environ["AGENT_OPS_STATE_DIR"] = self.state
        config.STATE_ROOT = Path(self.state)

    def tearDown(self) -> None:
        config.STATE_ROOT = self._old_state_root
        if self._old_state_env is None:
            os.environ.pop("AGENT_OPS_STATE_DIR", None)
        else:
            os.environ["AGENT_OPS_STATE_DIR"] = self._old_state_env
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_health_check_zero_token_when_healthy_and_dedupes_alerts(self) -> None:
        st = store.Store("demo-proj")
        sd = Path(self.state) / "demo-proj"
        ok_disk = lambda _p: (1000 * 1024**3, 600 * 1024**3, 400 * 1024**3)
        high_disk = lambda _p: (1000 * 1024**3, 860 * 1024**3, 140 * 1024**3)

        r_ok = supervisor.health_check_precheck(
            "demo-proj", state_dir=sd, emit_events=False, workspace_root=self.ws,
            serve_alive_fn=lambda: True, disk_usage_fn=ok_disk, st=st,
        )
        self.assertFalse(r_ok["changed"])
        self.assertEqual(r_ok["alert_count"], 0)

        r_bad = supervisor.health_check_precheck(
            "demo-proj", state_dir=sd, emit_events=False, workspace_root=self.ws,
            serve_alive_fn=lambda: False, disk_usage_fn=high_disk, st=st,
        )
        self.assertTrue(r_bad["changed"])
        keys = {a["key"] for a in r_bad["new_alerts"]}
        self.assertIn("serve_down", keys)
        self.assertIn("disk_high:85", keys)
        self.assertTrue(Path(r_bad["delta_path"]).exists())

        r_same = supervisor.health_check_precheck(
            "demo-proj", state_dir=sd, emit_events=False, workspace_root=self.ws,
            serve_alive_fn=lambda: False, disk_usage_fn=high_disk, st=st,
        )
        self.assertFalse(r_same["changed"])
        self.assertEqual(r_same["alert_count"], 2)

        r_force = supervisor.health_check_precheck(
            "demo-proj", force=True, state_dir=sd, emit_events=False, workspace_root=self.ws,
            serve_alive_fn=lambda: False, disk_usage_fn=high_disk, st=st,
        )
        self.assertTrue(r_force["changed"])
        self.assertEqual(len(r_force["new_alerts"]), 2)

    def test_detects_stale_run_and_done_task_worktree(self) -> None:
        st = store.Store("demo-proj")
        wt = os.path.join(self.sot, "done-task-1", "repo-done")
        os.makedirs(wt, exist_ok=True)
        Path(wt, ".git").write_text("gitdir: /tmp/fake\n", encoding="utf-8")
        st.upsert_task("done-task-1", title="Merged PR", tier="L", status="done", worktree=wt)

        st.upsert_task("active-task", title="Active", tier="L", status="running")
        run = st.start_run("active-task", epoch=1, seat_id="w1", host="mac", model="gemini-4-carbon-high")

        snap = supervisor.inspect_health(
            "demo-proj",
            workspace_root=self.ws,
            stale_run_sec=60.0,
            serve_alive_fn=lambda: True,
            disk_usage_fn=lambda _p: (1000 * 1024**3, 500 * 1024**3, 500 * 1024**3),
            now_ts=time.time() + 120.0,
            st=st,
        )
        keys = {a["key"] for a in snap["alerts"]}
        self.assertIn(f"stuck_run:{run['run_id']}", keys)
        self.assertIn(f"done_worktree:done-task-1:{wt}", keys)

    def test_controller_rotate_defaults_to_short_controller_handoff(self) -> None:
        handoff = Path(self.sot) / "CONTROLLER_HANDOFF.md"
        handoff.write_text("# short handoff\n", encoding="utf-8")
        fake_seat = {
            "seat_id": "controller",
            "title": "总控 · demo-proj",
            "preset": "writer",
            "model": "gemini-4-neon-xhigh",
            "effort": "xhigh",
            "workdir": self.ws,
            "worktree_id": "wt-1",
            "handle": "term_old",
        }
        with mock.patch.object(seats, "resolve_seat", return_value=fake_seat), \
             mock.patch.object(seats, "spawn_orca_seat", return_value={"spawned": False, "dry_run": True}) as sp:
            seats.rotate_orca_seat("controller", project_id="demo-proj", dry_run=True)
        prompt = sp.call_args.kwargs["prompt"]
        self.assertIn(str(handoff), prompt)

    def test_controller_rotate_warns_when_handoff_drops_ledger_ref(self) -> None:
        handoff = Path(self.sot) / "CONTROLLER_HANDOFF.md"
        ledger = Path(self.sot) / "BACKLOG_LEDGER.md"
        handoff.write_text("# short handoff without ledger link\n", encoding="utf-8")
        ledger.write_text("# ledger\n- #921\n", encoding="utf-8")
        fake_seat = {
            "seat_id": "controller",
            "title": "总控 · demo-proj",
            "preset": "writer",
            "model": "gemini-4-neon-xhigh",
            "effort": "xhigh",
            "workdir": self.ws,
            "worktree_id": "wt-1",
            "handle": "term_old",
        }
        with mock.patch.object(seats, "resolve_seat", return_value=fake_seat), \
             mock.patch.object(seats, "spawn_orca_seat", return_value={"spawned": False, "dry_run": True}) as sp:
            res = seats.rotate_orca_seat("controller", project_id="demo-proj", dry_run=True)
        prompt = sp.call_args.kwargs["prompt"]
        self.assertIn(str(ledger), prompt)
        self.assertTrue(any("BACKLOG_LEDGER.md" in w for w in res.get("warnings") or []))

    def test_supervisor_detects_missing_ledger_ref_and_untracked_dirty_pr(self) -> None:
        st = store.Store("demo-proj")
        sd = Path(self.state) / "demo-proj"
        sd.mkdir(parents=True, exist_ok=True)
        (Path(self.sot) / "CONTROLLER_HANDOFF.md").write_text("# handoff no ref\n", encoding="utf-8")
        (Path(self.sot) / "BACKLOG_LEDGER.md").write_text("# ledger\n- #921 tracked\n", encoding="utf-8")
        (sd / "scout-state.json").write_text(json.dumps({
            "example-org/app#921": {"state": "OPEN", "mergeable": "CONFLICTING"},
            "example-org/app#999": {"state": "OPEN", "mergeable": "CONFLICTING"},
            "example-org/app#888": {"state": "MERGED", "mergeable": "CONFLICTING"},
            "example-org/app#777": {"state": "OPEN", "mergeable": "MERGEABLE"},
        }), encoding="utf-8")
        snap = supervisor.inspect_health(
            "demo-proj",
            workspace_root=self.ws,
            serve_alive_fn=lambda: True,
            disk_usage_fn=lambda _p: (1000 * 1024**3, 500 * 1024**3, 500 * 1024**3),
            st=st,
            state_dir=sd,
        )
        keys = {a["key"] for a in snap["alerts"]}
        self.assertIn("handoff_missing_ledger_ref", keys)
        self.assertIn("untracked_dirty_pr:example-org/app#999", keys)
        self.assertNotIn("untracked_dirty_pr:example-org/app#921", keys)
        self.assertNotIn("untracked_dirty_pr:example-org/app#888", keys)
        self.assertNotIn("untracked_dirty_pr:example-org/app#777", keys)

    def test_health_clean_safe_dry_run_and_apply_protects_dirty_main_active_and_unpushed(self) -> None:
        """End-to-end safety test for `clean_reclaimable_worktrees` on real git worktrees."""
        bare_remote = os.path.join(self.tmp, "remote.git")
        main_repo = os.path.join(self.ws, "demo-repo")
        subprocess.run(["git", "init", "--bare", "-q", bare_remote], check=True)
        subprocess.run(["git", "clone", "-q", bare_remote, main_repo], check=True)
        _git(main_repo, "config", "user.email", "test@example.com")
        _git(main_repo, "config", "user.name", "Test User")
        Path(main_repo, "README.md").write_text("hello\n", encoding="utf-8")
        _git(main_repo, "add", "README.md")
        _git(main_repo, "commit", "-q", "-m", "init")
        _git(main_repo, "push", "-q", "-u", "origin", "HEAD")

        # 1) Clean linked worktree -> ELIGIBLE and REMOVED on --apply
        wt_clean = os.path.join(self.sot, "t-clean", "wt-clean")
        _git(main_repo, "worktree", "add", "-q", "-b", "feat/clean", wt_clean)

        # 2) Dirty linked worktree -> SKIPPED (dirty_or_unreadable)
        wt_dirty = os.path.join(self.sot, "t-dirty", "wt-dirty")
        _git(main_repo, "worktree", "add", "-q", "-b", "feat/dirty", wt_dirty)
        Path(wt_dirty, "untracked.txt").write_text("keep me\n", encoding="utf-8")

        # 3) Linked worktree with unpushed upstream commit -> SKIPPED (unpushed_commits)
        wt_unpushed = os.path.join(self.sot, "t-unpushed", "wt-unpushed")
        _git(main_repo, "worktree", "add", "-q", "-b", "feat/unpushed", wt_unpushed)
        _git(wt_unpushed, "push", "-q", "-u", "origin", "feat/unpushed")
        Path(wt_unpushed, "local.txt").write_text("local only\n", encoding="utf-8")
        _git(wt_unpushed, "add", "local.txt")
        _git(wt_unpushed, "commit", "-q", "-m", "local unpushed")

        # 4) Linked worktree with active run -> SKIPPED (active_run_exists)
        wt_active = os.path.join(self.sot, "t-active", "wt-active")
        _git(main_repo, "worktree", "add", "-q", "-b", "feat/active", wt_active)

        st = store.Store("demo-proj")
        st.upsert_task("t-clean", title="Clean done", tier="S", status="done", worktree=wt_clean)
        st.upsert_task("t-dirty", title="Dirty done", tier="S", status="done", worktree=wt_dirty)
        st.upsert_task("t-unpushed", title="Unpushed done", tier="S", status="done", worktree=wt_unpushed)
        st.upsert_task("t-main", title="Main repo must never be deleted", tier="S", status="done", worktree=main_repo)
        import sqlite3
        st.upsert_task("t-active", title="Done task with active run", tier="S", status="done", worktree=wt_active)
        # Simulate an active/unreconciled run still holding `t-active` despite task status=done
        conn = sqlite3.connect(str(Path(self.state) / "demo-proj" / "ops.db"))
        try:
            conn.execute(
                "INSERT INTO runs(run_id, task_id, epoch, seat_id, host, model, pid, status, started_at, heartbeat_at) "
                "VALUES ('run-live-1', 't-active', 1, 'w1', 'mac', 'gemini-4-neon-high', ?, 'running', ?, ?)",
                (os.getpid(), time.time(), time.time()),
            )
            conn.commit()
        finally:
            conn.close()
        # Also acquire a dead-PID lease to verify --release-dead-leases
        st.acquire_lease("cpu_heavy", "run-dead", holder_pid=99999999, holder_seat="dead-seat")

        # Dry-run preview must NOT delete anything
        preview = supervisor.clean_reclaimable_worktrees(
            "demo-proj", workspace_root=self.ws, apply=False, release_dead_leases=True, st=st, emit_events=False,
        )
        self.assertTrue(preview["ok"])
        self.assertTrue(preview["dry_run"])
        self.assertEqual(preview["eligible_count"], 1)
        self.assertEqual(preview["removed_count"], 0)
        self.assertEqual(preview["eligible"][0]["worktree"], os.path.normpath(wt_clean))
        skip_reasons = {s["task_id"]: s["skip_reason"] for s in preview["skipped"]}
        self.assertEqual(skip_reasons["t-dirty"], "dirty_or_unreadable")
        self.assertEqual(skip_reasons["t-unpushed"], "unpushed_commits")
        self.assertEqual(skip_reasons["t-main"], "not_linked_worktree")
        self.assertEqual(skip_reasons["t-active"], "active_run_exists")
        self.assertTrue(os.path.isdir(wt_clean))
        self.assertEqual(len(preview["dead_leases_candidates"]), 1)
        self.assertEqual(len(preview["dead_leases_released"]), 0)

        # Apply mode removes ONLY wt_clean and releases ONLY the dead lease
        applied = supervisor.clean_reclaimable_worktrees(
            "demo-proj", workspace_root=self.ws, apply=True, release_dead_leases=True, st=st, emit_events=False,
        )
        self.assertTrue(applied["ok"])
        self.assertFalse(applied["dry_run"])
        self.assertEqual(applied["removed_count"], 1)
        self.assertFalse(os.path.exists(wt_clean))
        self.assertTrue(os.path.isdir(wt_dirty))
        self.assertTrue(os.path.isdir(wt_unpushed))
        self.assertTrue(os.path.isdir(main_repo))
        self.assertTrue(os.path.isdir(wt_active))
        self.assertEqual(len(applied["dead_leases_released"]), 1)
        self.assertEqual(len(st.list_leases()), 0)


if __name__ == "__main__":
    unittest.main()
