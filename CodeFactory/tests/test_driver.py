"""The driver: stale locks clear themselves, a crashed tick does not end drain, drain ends with a summary of what
it cannot move, `drain --watch` survives failures, and the launchd plist runs the project's wrapper."""
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from cf import locks, queue, report, state, watchdog  # noqa: E402
from cf.util import FactoryError  # noqa: E402
from test_factory import Base  # noqa: E402


def dead_pid():
    p = subprocess.Popen(["true"])
    p.wait()
    return p.pid


class StaleLocks(Base):
    def jd(self, name="issue-1"):
        d = self.tmp / "jobs" / name
        d.mkdir(parents=True, exist_ok=True)
        return d

    def test_dead_agent_pid_is_cleared_and_logged(self):
        pf = self.jd() / ".agent.pid"
        pf.write_text(str(dead_pid()))
        out = []
        locks.clear_stale(out.append)
        self.assertFalse(pf.exists())
        self.assertIn("cleared stale issue-1/.agent.pid", out[0])

    def test_live_agent_pid_is_kept(self):
        pf = self.jd() / ".agent.pid"
        pf.write_text(str(os.getpid()))
        self.assertEqual(locks.clear_stale(lambda m: None), [])
        self.assertTrue(pf.exists())

    def test_reused_pid_is_cleared(self):
        # the pid file is older than the process that now has that pid: the agent died and the pid was reused
        pf = self.jd() / ".agent.pid"
        pf.write_text(str(os.getpid()))
        old = time.time() - 86400 * 400
        os.utime(pf, (old, old))
        out = []
        locks.clear_stale(out.append)
        self.assertFalse(pf.exists())
        self.assertIn("reused", out[0])

    def test_unheld_old_lock_is_removed_and_held_one_is_kept(self):
        lock = self.jd() / ".lock"
        lock.write_text("")
        old = time.time() - 600
        os.utime(lock, (old, old))
        with state.job_lock("issue-1"):  # held now (job_lock rewrites the file, so age it again)
            os.utime(lock, (old, old))
            self.assertEqual(locks.clear_stale(lambda m: None), [])
            self.assertTrue(lock.exists())
        os.utime(lock, (old, old))
        out = []
        locks.clear_stale(out.append)
        self.assertFalse(lock.exists())
        self.assertIn("issue-1/.lock", out[0])

    def test_young_lock_is_left_alone(self):
        lock = self.jd() / ".lock"
        lock.write_text("")
        self.assertEqual(locks.clear_stale(lambda m: None), [])

    def test_job_lock_works_after_the_file_was_removed(self):
        with state.job_lock("issue-1"):
            (self.jd() / ".lock").unlink()
        with state.job_lock("issue-1"):
            pass

    def test_claim_job_takes_over_a_stale_pid_file(self):
        d = self.jd()
        (d / ".agent.pid").write_text(str(dead_pid()))
        watchdog._claim_job(d)

    def test_tick_clears_stale_locks_before_stepping(self):
        pf = self.jd() / ".agent.pid"
        pf.write_text(str(dead_pid()))
        out = []
        queue.run_tick(self.cfg_now(), False, out.append)
        self.assertFalse(pf.exists())
        self.assertTrue(any("cleared stale" in l for l in out))


def rows(*states):
    return {"jobs": {f"issue-{i}": {"job_id": f"issue-{i}", "issue": i, "state": s, "priority": "P2",
                                     "queue_pos": i, "title": f"t{i}"} for i, s in enumerate(states, 1)}}


class Drain(unittest.TestCase):
    def go(self, ticks, snaps, **kw):
        it, out, calls = iter(ticks), [], {"n": 0}

        def fake_tick(cfg, dry=False, out=print):
            calls["n"] += 1
            r = next(it)
            if isinstance(r, Exception):
                raise r
            return r
        idx = lambda: snaps[min(calls["n"], len(snaps) - 1)]  # noqa: E731
        with mock.patch.object(queue, "run_tick", fake_tick), mock.patch.object(queue.alerts, "idle"), mock.patch.object(queue.state, "load_index", idx), \
                mock.patch.object(queue.state, "load_state", lambda j: {"blocked_by": []}):
            try:
                n = queue.drain({"max_parallel_jobs": 1}, out=out.append, sleep=lambda s: None, **kw)
            except FactoryError as e:
                return e, out
        return n, out

    def test_a_crashed_tick_is_retried(self):
        n, out = self.go([RuntimeError("boom"), True], [rows("BUILD"), rows("BUILD"), rows("COMPLETE")])
        self.assertEqual(n, 1)
        self.assertTrue(any("tick crashed (RuntimeError: boom); crash 1 of 3" in l for l in out))

    def test_repeated_crashes_end_the_drain_with_an_error(self):
        e, out = self.go([RuntimeError("a")] * 5, [rows("BUILD")])
        self.assertIsInstance(e, FactoryError)
        self.assertIn("3 ticks crashed in a row", str(e))

    def test_queued_jobs_are_work(self):
        n, _ = self.go([True, True, True, True], [rows("QUEUED", "QUEUED"), rows("BUILD", "QUEUED"),
                                                  rows("COMPLETE", "BUILD"), rows("COMPLETE", "COMPLETE")])
        self.assertEqual(n, 3)

    def test_summary_lists_parked_and_blocked_jobs(self):
        n, out = self.go([], [rows("NEEDS_HUMAN", "MERGE_PENDING", "SPLIT_REVIEW", "COMPLETE")])
        text = "\n".join(out)
        self.assertIn("3 job(s) left", text)
        self.assertIn("issue-1 is NEEDS_HUMAN", text)
        self.assertIn("issue-2 is MERGE_PENDING: `merge`", text)
        self.assertIn("issue-3 is SPLIT_REVIEW", text)
        self.assertNotIn("issue-4", text)

    def test_answered_needs_info_job_is_pending(self):
        with mock.patch.object(queue.state, "load_index", lambda: rows("NEEDS_INFO")), \
                mock.patch.object(queue.state, "load_state", lambda j: {"answered": True, "blocked_by": []}):
            self.assertTrue(queue.drain_pending({"max_parallel_jobs": 1}))


class Watch(unittest.TestCase):
    def test_survives_failures_and_stops_when_asked(self):
        stops, out, calls = iter([False] * 5 + [True]), [], {"drain": 0}

        def fake_drain(cfg, dry=False, **kw):
            calls["drain"] += 1
            if calls["drain"] == 1:
                raise FactoryError("gh down")
            if calls["drain"] == 2:
                raise ValueError("odd")
            return 0
        with mock.patch.object(queue, "drain", fake_drain):
            n = queue.watch({}, 1, out=out.append, sleep=lambda s: None, sync=lambda: "synced",
                            should_stop=lambda: next(stops))
        self.assertEqual(n, 3)
        self.assertTrue(any("round 1 failed: gh down" in l for l in out))
        self.assertTrue(any("round 2 crashed (ValueError: odd)" in l for l in out))


class Launchd(Base):
    def test_plist_runs_the_wrapper_in_watch_mode(self):
        from cf import paths
        with mock.patch.object(paths, "PROJECT", Path("/p/My App")), mock.patch.object(paths, "CONFIG_DIR", Path("/p/My App/factory")), \
                mock.patch.object(paths, "STATE", Path("/p/My App/factory/.state")):
            text = report.launchd_plist()
        self.assertIn("<string>/p/My App/factory/bin/factory</string><string>drain</string><string>--watch</string>", text)
        self.assertIn("com.codefactory.my-app", text)
        self.assertIn("<key>KeepAlive</key><true/>", text)


if __name__ == "__main__":
    unittest.main()
