"""Fault-matrix unit tests for the agent-ops kernel (store / events / seats / ops CLI).

State is isolated in a TemporaryDirectory via AGENT_OPS_STATE_DIR (and by patching config.STATE_ROOT per test),
so the real ~/.local/state/agent-ops is never touched. Project configs are read (read-only) from
~/agent-ops/projects.
"""
from __future__ import annotations

import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_MODULE_TMP = tempfile.TemporaryDirectory(prefix="agent-ops-test-")
os.environ["AGENT_OPS_STATE_DIR"] = _MODULE_TMP.name  # before config import: never the real state dir
sys.path.insert(0, str(ROOT))

import config  # noqa: E402
import events  # noqa: E402
import seats  # noqa: E402
import store  # noqa: E402

REAL_STATE = Path(os.path.expanduser("~/.local/state/agent-ops")).resolve()
DEAD_PID = 99999999
OPS = str(ROOT / "ops.py")


class IsolatedStateTest(unittest.TestCase):
    project = "demo-proj"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agent-ops-case-")
        self.state = Path(self._tmp.name) / "state"
        self._saved = (config.STATE_ROOT, config.TELEMETRY_DIR, os.environ.get("AGENT_OPS_STATE_DIR"))
        config.STATE_ROOT = self.state
        config.TELEMETRY_DIR = self.state / "telemetry"
        os.environ["AGENT_OPS_STATE_DIR"] = str(self.state)
        self.assertNotEqual(config.STATE_ROOT.resolve() if config.STATE_ROOT.exists() else config.STATE_ROOT,
                            REAL_STATE)

    def tearDown(self) -> None:
        config.STATE_ROOT, config.TELEMETRY_DIR, env = self._saved
        os.environ["AGENT_OPS_STATE_DIR"] = env or _MODULE_TMP.name
        self._tmp.cleanup()

    def ops(self, *argv: str):
        env = {**os.environ, "AGENT_OPS_STATE_DIR": str(self.state)}
        r = subprocess.run([sys.executable, OPS, *argv], capture_output=True, text=True, env=env, timeout=60)
        return r.returncode, r.stdout, r.stderr


# ---------------------------------------------------------------------- ① WAL + permissions
class TestStorage(IsolatedStateTest):
    def test_wal_mode_and_private_permissions(self):
        st = store.Store(self.project)
        st.upsert_task("t1", title="T1")
        self.assertEqual(st.journal_mode(), "wal")
        raw = sqlite3.connect(str(st.path))
        try:
            self.assertEqual(raw.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
            tables = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            raw.close()
        self.assertTrue({"tasks", "runs", "leases", "file_locks"} <= tables)
        self.assertEqual(st.path, self.state / self.project / "ops.db")
        self.assertEqual(stat.S_IMODE(os.stat(st.path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(st.path.parent).st_mode), 0o700)
        for side in ("-wal", "-shm"):
            p = Path(str(st.path) + side)
            if p.exists():
                self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600, side)

    def test_upsert_keeps_unspecified_fields_and_merges_meta(self):
        st = store.Store(self.project)
        t = st.upsert_task("t1", title="A", tier="l", worktree="/wt", meta={"a": 1})
        self.assertEqual((t["epoch"], t["tier"], t["status"], t["meta"]), (1, "L", "pending", {"a": 1}))
        t = st.upsert_task("t1", status="running", meta={"b": 2})
        self.assertEqual((t["title"], t["worktree"], t["status"]), ("A", "/wt", "running"))
        self.assertEqual(t["meta"], {"a": 1, "b": 2})
        self.assertEqual(t["epoch"], 1)
        self.assertEqual(st.upsert_task("new", bump_epoch=True)["epoch"], 1)


# ---------------------------------------------------------------------- ② epoch fencing
class TestEpochFencing(IsolatedStateTest):
    def test_stale_run_heartbeat_is_rejected_after_bump(self):
        st = store.Store(self.project)
        st.upsert_task("task_A", title="A", tier="L")
        old = st.start_run("task_A", 1, "w1", "agy", "claude-opus-5-5-high", pid=os.getpid())
        st.update_run_heartbeat(old["run_id"], 1)  # current epoch: fine

        t = st.upsert_task("task_A", bump_epoch=True, assigned_seat="w2")
        self.assertEqual(t["epoch"], 2)
        self.assertEqual(st.get_run(old["run_id"])["status"], "superseded")
        new = st.start_run("task_A", 2, "w2", "agy", "gemini-4-argon-high")

        before = st.get_run(old["run_id"])
        with self.assertRaises(store.StaleEpochError):
            st.update_run_heartbeat(old["run_id"], 1, status="done")
        with self.assertRaises(store.StaleEpochError):  # lying about the epoch does not help either
            st.update_run_heartbeat(old["run_id"], 2, status="done")
        self.assertEqual(st.get_run(old["run_id"]), before, "stale write must not change the row")
        with self.assertRaises(store.StaleEpochError):
            st.start_run("task_A", 1, "w1", "agy", "x")
        with self.assertRaises(store.EpochConflictError):  # second writer for the same epoch
            st.start_run("task_A", 2, "w3", "agy", "y")
        with self.assertRaises(store.StaleEpochError):
            st.assert_current_epoch("task_A", 1)
        # Stale run_id cannot acquire leases after epoch bump
        with self.assertRaises(store.StaleEpochError):
            st.acquire_lease("cpu_heavy", old["run_id"], os.getpid(), "w1")
        # Stale expected_epoch on task upsert and file lock is rejected inside transaction
        with self.assertRaises(store.StaleEpochError):
            st.upsert_task("task_A", status="done", expected_epoch=1)
        with self.assertRaises(store.StaleEpochError):
            st.acquire_file_lock("/tmp/f.py", "task_A", "w1", epoch=1)

        done = st.update_run_heartbeat(new["run_id"], 2, status="done")
        self.assertEqual(done["status"], "done")
        self.assertIsNotNone(done["finished_at"])

    def test_cli_stale_epoch_exit_code_2(self):
        rc, out, _ = self.ops("task", "upsert", "--project", self.project, "--id", "tA", "--title", "A")
        self.assertEqual(rc, 0, out)
        rc, out, _ = self.ops("run", "start", "--project", self.project, "--task-id", "tA", "--seat", "w1")
        run_id = json.loads(out)["run_id"]
        self.assertEqual(self.ops("task", "upsert", "--project", self.project, "--id", "tA", "--bump-epoch")[0], 0)
        rc, _, err = self.ops("run", "heartbeat", "--project", self.project, "--run-id", run_id, "--epoch", "1")
        self.assertEqual(rc, 2, err)
        self.assertIn("STALE_EPOCH", err)
        rc, _, err = self.ops("lock", "release", "--project", self.project, "--file", "/tmp/x", "--task-id", "tA",
                              "--seat", "w1", "--epoch", "1")
        self.assertEqual(rc, 2, err)


# ---------------------------------------------------------------------- ③ leases
class TestLeases(IsolatedStateTest):
    def test_cpu_heavy_two_lanes_full_then_dead_pid_reclaimed(self):
        me = os.getpid()
        st = store.Store(self.project)
        self.assertEqual(st.lease_defaults("cpu_heavy")["capacity"], 2)
        a = store.acquire_lease(self.project, "cpu_heavy", "run-1", me, "w1")
        b = store.acquire_lease(self.project, "cpu_heavy", "run-2", me, "w2")
        c = store.acquire_lease(self.project, "cpu_heavy", "run-3", me, "w3")
        self.assertTrue(a["acquired"] and b["acquired"])
        self.assertEqual({a["slot"], b["slot"]}, {0, 1})
        self.assertFalse(c["acquired"])
        self.assertEqual({h["holder_run_id"] for h in c["holders"]}, {"run-1", "run-2"})

        renew = store.acquire_lease(self.project, "cpu_heavy", "run-1", me, "w1")
        self.assertTrue(renew["acquired"] and renew["renewed"])
        self.assertEqual(renew["slot"], a["slot"])

        # holder of run-1 dies: simulate with a pid that cannot exist
        conn = sqlite3.connect(str(st.path))
        conn.execute("UPDATE leases SET holder_pid=? WHERE holder_run_id='run-1'", (DEAD_PID,))
        conn.commit()
        conn.close()
        self.assertTrue(store.pid_is_dead(DEAD_PID))
        self.assertTrue([lz for lz in store.list_leases(self.project) if lz["holder_pid_dead"]])
        c2 = store.acquire_lease(self.project, "cpu_heavy", "run-3", me, "w3")
        self.assertTrue(c2["acquired"])
        self.assertEqual(c2["slot"], a["slot"])
        self.assertEqual([(r["holder_run_id"], r["reason"]) for r in c2["reclaimed"]], [("run-1", "holder_pid_dead")])
        self.assertEqual({lz["holder_run_id"] for lz in store.list_leases(self.project, "cpu_heavy")},
                         {"run-2", "run-3"})

        self.assertTrue(store.release_lease(self.project, "cpu_heavy", "run-2")["released"])
        self.assertFalse(store.release_lease(self.project, "cpu_heavy", "run-2")["released"])
        self.assertTrue(store.acquire_lease(self.project, "cpu_heavy", "run-4", me, "w4")["acquired"])
        # Cross-project host capacity & capacity override guard: demo-proj has 2 slots full -> side-proj cannot take a 3rd
        self.assertFalse(store.acquire_lease("side-proj", "cpu_heavy", "run-side-proj-1", me, "w5")["acquired"])
        with self.assertRaises(ValueError):
            st.acquire_lease("cpu_heavy", "run-over", me, "w6", capacity=5)

    def test_expired_lease_reclaimed_and_device_exclusive(self):
        st = store.Store(self.project)
        self.assertEqual(st.lease_defaults("device_demo_01")["capacity"], 1)
        self.assertTrue(st.acquire_lease("device_demo_01", "run-a", None, "w1")["acquired"])
        self.assertFalse(st.acquire_lease("device_demo_01", "run-b", None, "w2")["acquired"])
        conn = sqlite3.connect(str(st.path))
        conn.execute("UPDATE leases SET expires_at=1 WHERE holder_run_id='run-a'")
        conn.commit()
        conn.close()
        res = st.acquire_lease("device_demo_01", "run-b", None, "w2")
        self.assertTrue(res["acquired"])
        self.assertEqual(res["reclaimed"][0]["reason"], "expired")

    def test_concurrent_processes_never_exceed_capacity(self):
        me = str(os.getpid())

        def grab(i: int) -> int:
            return self.ops("lease", "acquire", "--project", self.project, "--resource", "cpu_heavy",
                            "--run-id", f"race-{i}", "--pid", me, "--seat", f"s{i}")[0]

        with ThreadPoolExecutor(max_workers=6) as ex:
            rcs = list(ex.map(grab, range(6)))
        self.assertEqual(sorted(rcs), [0, 0, 1, 1, 1, 1])
        self.assertEqual(len(store.list_leases(self.project, "cpu_heavy")), 2)


# ---------------------------------------------------------------------- ④ file locks
class TestFileLocks(IsolatedStateTest):
    def test_cross_seat_conflict_and_release(self):
        d = Path(self._tmp.name) / "repo"
        (d / "lib").mkdir(parents=True)
        f = d / "lib" / "a.dart"
        f.write_text("x")
        link = Path(self._tmp.name) / "repo-link"
        link.symlink_to(d)
        p = self.project

        self.assertFalse(store.check_file_lock(p, str(f))["locked"])
        r1 = store.acquire_file_lock(p, str(f), "task-1", "w1")
        self.assertTrue(r1["acquired"])
        self.assertEqual(r1["file_path"], os.path.realpath(f))
        self.assertTrue(store.acquire_file_lock(p, str(f), "task-1", "w1")["already_held"])

        # other seat via a symlinked / relative-looking path -> same realpath -> refused
        r2 = store.acquire_file_lock(p, str(link / "lib" / ".." / "lib" / "a.dart"), "task-2", "w2")
        self.assertFalse(r2["acquired"])
        self.assertEqual((r2["holder"]["holder_task_id"], r2["holder"]["holder_seat"]), ("task-1", "w1"))
        chk = store.check_file_lock(p, str(link / "lib" / "a.dart"))
        self.assertTrue(chk["locked"])
        self.assertEqual(chk["holder_seat"], "w1")

        # same task, different seat is still another writer
        self.assertFalse(store.acquire_file_lock(p, str(f), "task-1", "w9")["acquired"])
        # wrong holder cannot release
        bad = store.release_file_lock(p, str(f), "task-2", "w2")
        self.assertFalse(bad["released"])
        self.assertEqual(bad["reason"], "held_by_other")
        self.assertTrue(store.check_file_lock(p, str(f))["locked"])
        # owner releases, then the other seat can take it
        self.assertTrue(store.release_file_lock(p, str(f), "task-1", "w1")["released"])
        self.assertFalse(store.check_file_lock(p, str(f))["locked"])
        self.assertTrue(store.acquire_file_lock(p, str(f), "task-2", "w2")["acquired"])

        # directory lock covers files beneath it, and child file lock blocks parent directory lock + cross-project lock
        other = d / "lib2"
        other.mkdir()
        self.assertTrue(store.acquire_file_lock(p, str(other), "task-3", "w3")["acquired"])
        self.assertFalse(store.acquire_file_lock(p, str(other / "b.dart"), "task-1", "w1")["acquired"])
        self.assertFalse(store.acquire_file_lock("side-proj", str(other / "b.dart"), "task-m", "wm")["acquired"])
        self.assertEqual(store.check_file_lock(p, str(other / "b.dart"))["holder_seat"], "w3")
        self.assertFalse(store.check_file_lock(p, str(d / "lib2x.dart"))["locked"])
        # child locked first -> another seat cannot lock parent directory
        sub = d / "lib3"
        sub.mkdir()
        self.assertTrue(store.acquire_file_lock(p, str(sub / "child.dart"), "task-4", "w4")["acquired"])
        self.assertFalse(store.acquire_file_lock(p, str(sub), "task-5", "w5")["acquired"])

    def test_cli_lock_conflict_rc(self):
        f = str(Path(self._tmp.name) / "shared.json")
        base = ["--project", self.project, "--file", f]
        self.assertEqual(self.ops("lock", "acquire", *base, "--task-id", "t1", "--seat", "w1")[0], 0)
        rc, out, _ = self.ops("lock", "acquire", *base, "--task-id", "t2", "--seat", "w2")
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(out)["holder"]["holder_seat"], "w1")
        self.assertEqual(self.ops("lock", "check", *base, "--task-id", "t2", "--seat", "w2")[0], 1)
        self.assertEqual(self.ops("lock", "check", *base, "--task-id", "t1", "--seat", "w1")[0], 0)
        self.assertEqual(self.ops("lock", "release", *base, "--task-id", "t1", "--seat", "w1")[0], 0)
        self.assertEqual(self.ops("lock", "check", *base)[0], 0)


# ---------------------------------------------------------------------- ⑤ events
class TestEvents(IsolatedStateTest):
    def test_cursor_incremental_no_loss_no_dup(self):
        p = self.project
        emitted = [events.emit_event(p, "task.update", {"n": i}, task_id="t1", seat_id="w1") for i in range(3)]
        path = events.events_path(p)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        for k in ("id", "ts", "iso_time", "project_id", "type", "task_id", "seat_id", "payload"):
            self.assertIn(k, emitted[0])

        got = events.poll_events(p)
        self.assertEqual([e["id"] for e in got], [e["id"] for e in emitted])
        self.assertEqual(events.poll_events(p), [])

        more = [events.emit_event(p, "run.heartbeat", {"n": i}) for i in range(3, 6)]
        self.assertEqual([e["id"] for e in events.poll_events(p, limit=2, advance_cursor=False)],
                         [more[0]["id"], more[1]["id"]])  # peek does not move the cursor
        first = events.poll_events(p, limit=2)
        rest = events.poll_events(p, limit=100)
        self.assertEqual([e["id"] for e in first + rest], [e["id"] for e in more])

        # independent consumer sees everything from the start
        self.assertEqual([e["payload"]["n"] for e in events.poll_events(p, consumer_id="board")], list(range(6)))

        # half-written line is not consumed until completed
        with open(path, "ab") as f:
            f.write(b'{"id":"partial","type":"x"')
        self.assertEqual(events.poll_events(p), [])
        with open(path, "ab") as f:
            f.write(b',"payload":{}}\n')
        self.assertEqual([e["id"] for e in events.poll_events(p)], ["partial"])

        # interrupted writer leaving incomplete line (>64KB) followed by emit_event from next writer must NOT lose earlier events or the new event
        with open(path, "ab") as f:
            f.write(b'{"id":"crashed-70kb-half-line","blob":"' + (b"x" * 70000))
        recovered_ev = events.emit_event(p, "recovered.after.crash")
        self.assertEqual([e["id"] for e in events.poll_events(p)], [recovered_ev["id"]])

        # corrupt line is skipped without blocking later events
        with open(path, "ab") as f:
            f.write(b"not json\n")
        tail_ev = events.emit_event(p, "after.corrupt")
        self.assertEqual([e["id"] for e in events.poll_events(p)], [tail_ev["id"]])

        all_ids = [e["id"] for e in events.poll_events(p, consumer_id="audit", limit=None)]
        self.assertEqual(len(all_ids), len(set(all_ids)), "no duplicate ids")
        self.assertEqual(len(all_ids), 9)

        recent = events.recent_events(p, limit=2)
        self.assertEqual([e["id"] for e in recent], [recovered_ev["id"], tail_ev["id"]])

    def test_dedupe_and_truncation_reset(self):
        p = self.project
        a = events.emit_event(p, "review.done", {"v": "PASS"}, dedupe_id="rev-1")
        b = events.emit_event(p, "review.done", {"v": "PASS"}, dedupe_id="rev-1")
        self.assertEqual(a["id"], b["id"])
        self.assertTrue(b.get("deduped"))
        self.assertEqual(len(events.poll_events(p)), 1)
        events.events_path(p).write_bytes(b"")  # truncated / rotated
        c = events.emit_event(p, "fresh")
        self.assertEqual([e["id"] for e in events.poll_events(p)], [c["id"]])


# ---------------------------------------------------------------------- ⑥ classify_screen + seat gating
SCREEN_CASES = [
    # WAITING_APPROVAL
    ("Bash command\n  git status\nDo you want to proceed?\n❯ 1. Yes\n  2. No", seats.WAITING_APPROVAL),
    ("Allow edit to lib/main.dart?\n  Allow once   Allow always   Deny", seats.WAITING_APPROVAL),
    ("codex wants to run: rm -rf build\nApprove this command? ", seats.WAITING_APPROVAL),
    ("Overwrite existing file? [y/N]", seats.WAITING_APPROVAL),
    ("╭──────────────────╮\n│ Claude needs your permission to use Bash │\n╰──────────────────╯",
     seats.WAITING_APPROVAL),
    # ERROR_OR_EXITED
    ("Traceback (most recent call last):\n  File \"x.py\", line 1\nKeyError: 'a'", seats.ERROR_OR_EXITED),
    ("FATAL: could not connect to server", seats.ERROR_OR_EXITED),
    ("You've hit your usage limit. Try again at 5pm.\n> ", seats.ERROR_OR_EXITED),
    ("error: quota exceeded for model gpt-6.2-sol", seats.ERROR_OR_EXITED),
    ("Session ended.\n[process exited with code 0]", seats.ERROR_OR_EXITED),
    # BUSY_RUNNING
    ("✻ Thinking… (12s · esc to interrupt)\n╭────╮\n│ >  │\n╰────╯", seats.BUSY_RUNNING),
    ("● Running flutter test -j 8 ...", seats.BUSY_RUNNING),
    ("Executing tool call: run_command", seats.BUSY_RUNNING),
    ("• Working (3m 10s • esc to interrupt)\n› ", seats.BUSY_RUNNING),
    ("compiling module 37 of 120", seats.BUSY_RUNNING),  # unknown non-blank -> conservative busy
    # READY_FOR_INPUT
    ("Done. All 42 tests passed.\n╭──────────────────╮\n│ >                │\n╰──────────────────╯\n  ? for shortcuts",
     seats.READY_FOR_INPUT),
    ("summary written to progress.md\n❯ ", seats.READY_FOR_INPUT),
    ("codex> ", seats.READY_FOR_INPUT),
    ("claude> ", seats.READY_FOR_INPUT),
    ("› Implement {feature}", seats.READY_FOR_INPUT),
    ("", seats.BUSY_RUNNING),
    ("\n   \n\t\n", seats.BUSY_RUNNING),
    ("output:\n> markdown blockquote line", seats.BUSY_RUNNING),
    ("rm: build: Permission denied\n❯ ", seats.READY_FOR_INPUT),
    ("\x1b[32m❯\x1b[0m ", seats.READY_FOR_INPUT),
]


class TestSeats(IsolatedStateTest):
    def test_classify_screen_four_states_100_percent(self):
        wrong = [(t, exp, seats.classify_screen(t)) for t, exp in SCREEN_CASES if seats.classify_screen(t) != exp]
        self.assertEqual(wrong, [], f"accuracy {len(SCREEN_CASES) - len(wrong)}/{len(SCREEN_CASES)}")
        self.assertEqual({exp for _, exp in SCREEN_CASES}, set(seats.SCREEN_STATES))

    def _fake_tmux(self, screen: str):
        calls = []

        def fake(argv, timeout=30):
            calls.append(argv)
            if argv[:2] == ["tmux", "capture-pane"]:
                return 0, screen, ""
            return 0, "", ""

        orig = seats._run_cmd
        seats._run_cmd = fake
        self.addCleanup(setattr, seats, "_run_cmd", orig)
        return calls

    def test_send_refuses_when_not_ready(self):
        calls = self._fake_tmux("✻ Thinking… (esc to interrupt)\n│ > │")
        res = seats.send_to_seat("tmux:%7", "do the thing")
        self.assertFalse(res["sent"])
        self.assertEqual(res["state"], seats.BUSY_RUNNING)
        self.assertFalse([c for c in calls if "send-keys" in c], "must not send-keys to a busy seat")

    def test_send_when_ready_and_registry(self):
        calls = self._fake_tmux("all done\n❯ ")
        seats.register_seat("W1", "tmux", "%3", "W1 席", project_id=self.project)
        self.assertEqual([s["seat_id"] for s in seats.list_seats(self.project)], ["W1"])
        self.assertEqual(seats.probe_seat("W1", self.project)["state"], seats.READY_FOR_INPUT)
        res = seats.send_to_seat("W1", "hello", project_id=self.project)
        self.assertTrue(res["sent"])
        self.assertIn(["tmux", "send-keys", "-t", "%3", "-l", "--", "hello"], calls)
        self.assertIn(["tmux", "send-keys", "-t", "%3", "Enter"], calls)
        self.assertFalse(seats.send_to_seat("agy:w1-core", "x")["sent"])
        self.assertEqual(seats.probe_seat("agy:w1-core")["state"], seats.AGY_MANAGED)
        self.assertEqual(seats.probe_seat(f"headless:{DEAD_PID}")["state"], seats.ERROR_OR_EXITED)
        self.assertEqual(seats.probe_seat(f"headless:{os.getpid()}")["state"], seats.BUSY_RUNNING)
        with self.assertRaises(LookupError):
            seats.probe_seat("nope", self.project)

    def test_model_routing(self):
        m0 = seats.select_model_for_task("writer", "L", 0)
        m1 = seats.select_model_for_task("writer", "L", 1)
        m2 = seats.select_model_for_task("writer", "L", 2)
        mm0 = seats.select_model_for_task("writer", "M", 0)
        mm1 = seats.select_model_for_task("writer", "M", 1)
        ms0 = seats.select_model_for_task("writer", "S", 0)
        d0 = seats.select_model_for_task("design", "L", 0)
        cs0 = seats.select_model_for_task("controller", "S", 0)
        self.assertEqual((m0["model"], m0["provider"]), ("gemini-4-neon-xhigh", "agy"))
        self.assertEqual(m1["model"], "gemini-4-carbon-high")
        self.assertEqual(m2["model"], "gpt-6.3-astra")
        self.assertEqual(mm0["model"], "gemini-4-neon-high")
        self.assertEqual(mm1["model"], "gemini-4-neon-xhigh")
        self.assertEqual(ms0["model"], "gemini-helium-high")
        self.assertEqual((d0["model"], d0["provider"]), ("gpt-6.3-astra", "codex"))
        self.assertEqual(cs0["model"], "gemini-4-neon-xhigh")
        self.assertEqual(seats.select_model_for_task("gate_review", "M")["model"], "gpt-6.3-astra")
        rc, out, _ = self.ops("seat", "route", "--role", "gate_review", "--tier", "L")
        self.assertEqual((rc, json.loads(out)["model"]), (0, "gpt-6.3-astra"))
        rc, out, _ = self.ops("seat", "classify", "--text", "Do you want to proceed?")
        self.assertEqual((rc, out.strip()), (0, seats.WAITING_APPROVAL))

    def test_model_whitelist_and_no_inversion(self):
        # 1. Every AGY model across pools, role routing, specialist presets & project JSONs MUST be in VALID_AGY_MODELS
        for pool_id, meta in config.MODEL_POOLS.items():
            if meta["provider"] == "agy":
                for mid in meta["models"]:
                    self.assertIn(mid, config.VALID_AGY_MODELS, f"Invalid AGY model in pool {pool_id}: {mid}")
                    self.assertNotIn("argon", mid, f"Argon must stay retired from default pool {pool_id}: {mid}")
        for role, tiers in config.ROLE_MODEL_ROUTING.items():
            for tier, cands in tiers.items():
                for c in cands:
                    if c["pool"] != "codex_cli":
                        self.assertIn(c["model"], config.VALID_AGY_MODELS, f"Invalid AGY model in {role}.{tier}: {c}")
                        self.assertNotIn("argon", c["model"], f"Argon must not appear in default routing {role}.{tier}")
                        if role == "design" and c["pool"] == "agy_claude":
                            self.assertTrue(c["model"].startswith("claude-opus-5-5-"), "UI Claude pool must use Opus only")
                        if role != "design":
                            self.assertFalse(c["model"].startswith("claude-"), f"Non-UI role {role}.{tier} must not use Claude")
        valid_codex = set(config.MODEL_POOLS["codex_cli"]["models"])
        for preset_id, spec in seats.SPECIALIST_PRESETS.items():
            if spec.get("provider") == "codex":
                self.assertIn(spec["model"], valid_codex, f"Invalid Codex preset model {preset_id}: {spec['model']}")
            else:
                self.assertIn(spec["model"], config.VALID_AGY_MODELS, f"Invalid preset model {preset_id}: {spec['model']}")
            self.assertNotIn("argon", spec["model"])
        template_cfg = json.loads((config.AGENT_OPS_ROOT / "projects" / "template.json").read_text(encoding="utf-8"))
        self.assertIn(template_cfg["review"]["model"], valid_codex)
        for mid in template_cfg["review"].get("agy_pre_review_models", []):
            self.assertIn(mid, config.VALID_AGY_MODELS)
            self.assertNotIn("argon", mid)
        # 2. Carbon has NO xhigh in AGY — normalization must clamp safely to high
        self.assertEqual(config.normalize_agy_model_id("gemini-4-carbon-xhigh"), "gemini-4-carbon-high")
        self.assertEqual(config.normalize_agy_model_id("Gemini 4 Carbon", "xhigh"), "gemini-4-carbon-high")
        self.assertEqual(config.normalize_agy_model_id("gemini-4-argon-xhigh"), "gemini-4-argon-high")
        self.assertEqual(config.normalize_agy_model_id("Gemini Helium", "xhigh"), "gemini-helium-xhigh")
        self.assertEqual(config.normalize_agy_model_id("gemini-helium-high"), "gemini-helium-high")
        self.assertEqual(config.normalize_agy_model_id("Gemini Helium (Low)"), "gemini-helium-low")

    def test_adaptive_model_classification(self):
        cases = [
            ("帮我做一版新首页的 UI 设计稿和 HTML 原型，去 AI 味精修一下", "claude-opus-5-5-high"),
            ("跨仓全链路全面排查并发死锁和底层重构的疑难根因", "gemini-4-carbon-high"),
            ("帮我深度梳理一下这个支付模块的调用链和边界", "gemini-4-neon-xhigh"),
            ("讨论一下下周的开发计划和产品方案排期，顺便看图分析截图", "gemini-4-neon-high"),
            ("给这个单模块补一下单元测试覆盖并整理文档脚本", "gemini-helium-high"),
            ("帮我策划一波社媒运营文案和种子用户增长获客方案", "gemini-helium-medium"),
            ("帮我巡检一下各席位进度状态，顺便看下看板并拉起新席位", "gemini-helium-low"),
            ("帮我格式化一下这段文字，顺手改个错别字", "gemini-helium-low"),
            ("用 helium xhigh 帮我快修这个 M 档任务", "gemini-helium-xhigh"),
            ("用 carbon xhigh 帮我看看这个死锁问题", "gemini-4-carbon-high"),
            ("用 flash 帮我快速查一下这个目录", "gemini-helium-low"),
            ("用 argon 对比一下历史推理结果", "gemini-4-argon-high"),
        ]
        for text, expected in cases:
            res = config.classify_adaptive_model(text, current_model="gemini-4-neon-high")
            self.assertEqual(res["target_model"], expected, f"Failed for {text!r}: got {res}")
            self.assertIn(res["target_model"], config.VALID_AGY_MODELS)
        # Short follow-up <= 10 chars keeps current model without thrashing
        short = config.classify_adaptive_model("好的继续", current_model="claude-opus-5-5-high")
        self.assertEqual((short["target_model"], short["should_switch"]), ("claude-opus-5-5-high", False))
        # Negation / complaint about a model ("还用opus", "不要用opus", "为什么还在用argon") MUST NOT trigger explicit switch!
        for complaint in (
            "这里还搞错了还用opus",
            "不要用opus做后端开发了",
            "为什么还在用argon跑巡检",
            "别用flash high浪费token",
            "别用helium做深度架构评审",
        ):
            r = config.classify_adaptive_model(complaint, current_model="gemini-4-neon-high")
            self.assertNotIn("用户指定", r["category"], f"Complaint wrongly triggered explicit switch: {complaint!r} -> {r}")
            self.assertNotEqual(r["target_model"], "claude-opus-5-5-high", f"Complaint wrongly switched to Opus: {complaint!r}")

    def test_ui_engineering_split_prevents_heavy_ctx_opus_burn(self):
        # 1. Mixed SQL schema + HTML prototype on product seat stays on Neon & flags delegation to clean Opus design seat
        mixed = config.classify_adaptive_model(
            "帮我设计 growth.db 的 34 张 SQL 建表和接口契约，顺便出一个 HTML 原型",
            current_model="gemini-4-neon-high",
            ctx_pct=5.0,
            seat_id="side-product",
        )
        self.assertEqual(mixed["target_model"], "gemini-4-neon-high")
        self.assertTrue(mixed["delegate_ui_to_opus"])
        self.assertFalse(mixed["should_switch"])
        # 2. Pure UI prompt on a heavy-context (28%) non-design seat does NOT switch in-place to Opus
        heavy = config.classify_adaptive_model(
            "帮我把这个页面的配色和卡片样式做视觉精修",
            current_model="gemini-4-neon-high",
            ctx_pct=28.0,
            seat_id="side-product",
        )
        self.assertEqual(heavy["target_model"], "gemini-4-neon-high")
        self.assertTrue(heavy["delegate_ui_to_opus"])
        # 3. Dedicated design seat (even at 28% ctx) & light (<15%) pure UI window DO use Opus 5.5
        design_seat = config.classify_adaptive_model(
            "帮我把这个页面的配色和卡片样式做视觉精修",
            current_model="gemini-4-neon-high",
            ctx_pct=28.0,
            seat_id="side-proj-design",
        )
        self.assertEqual(design_seat["target_model"], "claude-opus-5-5-high")
        self.assertFalse(design_seat["delegate_ui_to_opus"])
        light_pure_ui = config.classify_adaptive_model(
            "帮我把这个页面的配色和卡片样式做视觉精修",
            current_model="gemini-4-neon-high",
            ctx_pct=8.0,
            seat_id="side-proj-controller",
        )
        self.assertEqual(light_pure_ui["target_model"], "claude-opus-5-5-high")
        self.assertFalse(light_pure_ui["delegate_ui_to_opus"])

    def test_rotate_orca_seat_sanitizes_legacy_argon_and_non_ui_opus(self):
        seats.register_seat(
            "side-proj-controller", "orca", "term_ctrl", "总控 · Antigravity",
            project_id=self.project, model="gemini-4-argon-high", effort="high",
        )
        seats.register_seat(
            "side-proj-growth", "orca", "term_ops", "增长席",
            project_id=self.project, preset="ops", model="gemini-4-argon-high", effort="high",
        )
        seats.register_seat(
            "side-product", "orca", "term_prod", "产品席",
            project_id=self.project, preset="writer", model="claude-opus-5-5-high", effort="high",
        )
        seats.register_seat(
            "ui-design", "orca", "term_ui", "设计席 · UI",
            project_id=self.project, preset="design", model="claude-opus-5-5-high", effort="high",
        )
        r_ctrl = seats.rotate_orca_seat("side-proj-controller", project_id=self.project, dry_run=True)
        r_ops = seats.rotate_orca_seat("side-proj-growth", project_id=self.project, dry_run=True)
        r_prod = seats.rotate_orca_seat("side-product", project_id=self.project, dry_run=True)
        r_ui = seats.rotate_orca_seat("ui-design", project_id=self.project, dry_run=True)
        r_ui_fb = seats.rotate_orca_seat("ui-design", project_id=self.project, dry_run=True, fallback_quota=True)
        self.assertEqual((r_ctrl["model"], r_ctrl["effort"]), ("gemini-4-neon-xhigh", "xhigh"))
        self.assertEqual((r_ops["model"], r_ops["effort"]), ("gemini-helium-medium", "medium"))
        self.assertEqual((r_prod["model"], r_prod["effort"]), ("gemini-4-neon-high", "high"))
        self.assertEqual((r_ui["model"], r_ui["effort"]), ("claude-opus-5-5-high", "high"))
        self.assertEqual((r_ui_fb["model"], r_ui_fb["effort"]), ("gemini-4-neon-high", "high"))
        # Design seat fallback when Opus quota < 10% -> Gemini 4 Neon High
        ui_low_q = config.classify_adaptive_model(
            "帮我把首页做一版高审美 HTML 原型和视觉精修",
            current_model="claude-opus-5-5-high",
            claude_quota_pct=0.0,
            seat_id="side-proj-design",
        )
        self.assertEqual(ui_low_q["target_model"], "gemini-4-neon-high")
        # Option B review fallback routing must NEVER touch Opus and all IDs must be valid
        for fam, tiers in config.REVIEW_FALLBACK_ROUTING.items():
            for tier, mid in tiers.items():
                self.assertIn(mid, config.VALID_AGY_MODELS, f"Invalid fallback model {fam}.{tier}: {mid}")
                self.assertFalse(mid.startswith("claude-"), f"Option B fallback must not use Claude: {fam}.{tier}={mid}")

    def test_codex_delegation_and_bidirectional_heterogeneous_pair(self):
        # 1. Explicitly scoped backend, research/triage, & gap-test task kinds route to Codex + AGY Gemini reviewer
        p_ai = config.select_execution_and_review_pair(
            role="writer", tier="L", repo="demo-ai", task_kind="backend_scoped"
        )
        self.assertEqual(p_ai["effective_role"], "backend_writer")
        self.assertEqual((p_ai["executor"]["provider"], p_ai["executor"]["model"]), ("codex", "gpt-6.3-astra"))
        self.assertEqual((p_ai["reviewer"]["provider"], p_ai["reviewer"]["model"]), ("agy", "gemini-4-carbon-high"))
        self.assertTrue(p_ai["heterogeneous"])
        self.assertFalse(p_ai["reviewer"]["model"].startswith("claude-"))

        # 1b. Bare backend repo or broad ble_sync does NOT blindly force Codex writer (prevents over-engineering/slowness)
        p_bare_pro = config.select_execution_and_review_pair(role="writer", tier="L", repo="demo-backend")
        self.assertEqual(p_bare_pro["effective_role"], "writer")
        self.assertEqual(p_bare_pro["executor"]["provider"], "agy")
        self.assertEqual(p_bare_pro["reviewer"]["provider"], "codex")
        p_ble = config.select_execution_and_review_pair(role="writer", tier="L", task_kind="ble_sync")
        self.assertEqual(p_ble["effective_role"], "writer")
        self.assertEqual(p_ble["executor"]["provider"], "agy")

        p_triage = config.select_execution_and_review_pair(role="writer", tier="M", task_kind="triage")
        self.assertEqual(p_triage["effective_role"], "research")
        self.assertEqual(p_triage["executor"]["provider"], "codex")
        self.assertEqual((p_triage["reviewer"]["provider"], p_triage["reviewer"]["model"]), ("agy", "gemini-4-neon-xhigh"))
        self.assertTrue(p_triage["heterogeneous"])

        p_mut = config.select_execution_and_review_pair(role="writer", tier="S", task_kind="mutation_test")
        self.assertEqual(p_mut["effective_role"], "test_engineer")
        self.assertEqual(p_mut["executor"]["provider"], "codex")
        self.assertEqual((p_mut["reviewer"]["provider"], p_mut["reviewer"]["model"]), ("agy", "gemini-4-neon-xhigh"))
        self.assertTrue(p_mut["heterogeneous"])

        # 2. Generic Flutter UI/feature writer stays on AGY Gemini and pairs with Codex reviewer
        p_fl = config.select_execution_and_review_pair(role="writer", tier="L", repo="demo-app")
        self.assertEqual(p_fl["executor"]["provider"], "agy")
        self.assertEqual((p_fl["reviewer"]["provider"], p_fl["reviewer"]["model"]), ("codex", "gpt-6.3-astra"))
        self.assertTrue(p_fl["heterogeneous"])

        # 3. Low Codex quota (<15%) or excluded codex gracefully falls back to AGY Gemini without Opus
        p_low = config.select_execution_and_review_pair(
            role="writer", tier="L", repo="demo-backend", task_kind="backend_scoped", codex_quota_pct=5.0
        )
        self.assertEqual(p_low["executor"]["provider"], "agy")
        self.assertFalse(p_low["executor"]["model"].startswith("claude-"))

        # 4. CLI `ops seat route --task-kind backend_scoped --pair` exposes full pair JSON
        rc, out, err = self.ops(
            "seat", "route", "--role", "writer", "--repo", "demo-ai",
            "--task-kind", "backend_scoped", "--tier", "L", "--pair",
        )
        self.assertEqual(rc, 0, err)
        pair_cli = json.loads(out)
        self.assertEqual(pair_cli["executor"]["model"], "gpt-6.3-astra")
        self.assertEqual(pair_cli["reviewer"]["model"], "gemini-4-carbon-high")
        self.assertTrue(pair_cli["heterogeneous"])

        # 4b. Codex seat presets enforce anti-bloat guardrails + state_machine routing
        self.assertEqual(seats.CODEX_SEAT_PRESETS["codex-research"]["effort"], "high")
        self.assertEqual(seats.CODEX_SEAT_PRESETS["codex-state"]["effort"], "xhigh")
        self.assertIn("极简原则", seats.CODEX_SEAT_PRESETS["codex-state"]["prompt"])
        self.assertIn("极简原则", seats.SPECIALIST_PRESETS["writer"]["prompt"])
        self.assertIn("精准断言", seats.CODEX_SEAT_PRESETS["codex-backend"]["prompt"])
        self.assertIn("按缺口启用", seats.CODEX_SEAT_PRESETS["codex-test"]["prompt"])
        for tk in ("state_machine", "concurrency", "r2_escalation"):
            p_sm = config.select_execution_and_review_pair(role="writer", tier="L", task_kind=tk)
            self.assertEqual(p_sm["executor"]["provider"], "codex")
            self.assertEqual(p_sm["executor"]["effort"], "xhigh")
            self.assertEqual(p_sm["reviewer"]["provider"], "agy")
            self.assertTrue(p_sm["heterogeneous"])
        # Retired 3.8 Flash aliases normalize cleanly to Hydrogen
        self.assertEqual(config.normalize_agy_model_id("gemini-3.8-flash-low"), "gemini-helium-low")
        self.assertEqual(config.normalize_agy_model_id("flash", "medium"), "gemini-helium-medium")

        # 5. Adaptive classifier flags Codex delegation hint on non-UI triage/backend prompts (never on UI design)
        r_triage = config.classify_adaptive_model("帮我给 bug-triage 批量预诊一下今天最新的 5 个问题", current_model="gemini-4-neon-high")
        self.assertTrue(r_triage["delegate_to_codex"])
        self.assertEqual(r_triage["codex_recommended_preset"], "codex-research")
        r_ui = config.classify_adaptive_model("帮我做一版新页面的 UI 设计稿和 HTML 原型", current_model="gemini-4-neon-high")
        self.assertFalse(r_ui["delegate_to_codex"])

    def test_cli_status_json(self):
        self.ops("task", "upsert", "--project", self.project, "--id", "t1", "--title", "T")
        self.ops("event", "emit", "--project", self.project, "--type", "x", "--payload", '{"a":1}')
        rc, out, err = self.ops("status", "--project", self.project, "--json")
        self.assertEqual(rc, 0, err)
        snap = json.loads(out)
        self.assertEqual([t["task_id"] for t in snap["tasks"]], ["t1"])
        self.assertEqual(snap["recent_events"][0]["payload"], {"a": 1})
        self.assertTrue(snap["db"].startswith(os.path.realpath(self.state)))  # config resolves /var -> /private/var


if __name__ == "__main__":
    unittest.main()
