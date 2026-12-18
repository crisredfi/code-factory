"""factory drain: tick until nothing is active and nothing queued can start. Faked ticks and state, no agents."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from cf import cli, queue  # noqa: E402

CFG = {"max_parallel_jobs": 1}


def rows(*states):
    return {"jobs": {f"issue-{i}": {"job_id": f"issue-{i}", "issue": i, "state": s, "priority": "P2",
                                     "queue_pos": i, "title": "t"} for i, s in enumerate(states, 1)}}


class Drain(unittest.TestCase):
    def run_drain(self, snapshots, ticks, blocked=(), **kw):
        """snapshots[i]: the index after i ticks ran; ticks: the return value of each fake run_tick call."""
        tk, out, sleeps, calls = iter(ticks), [], [], {"calls": 0, "ran": 0}

        def fake_tick(cfg, dry=False, out=print):
            calls["calls"] += 1
            out("tick line")
            ok = next(tk)
            calls["ran"] += ok
            return ok

        def index():
            return snapshots[min(calls["ran"], len(snapshots) - 1)]
        with mock.patch.object(queue, "run_tick", fake_tick), \
                mock.patch.object(queue.alerts, "idle"), \
                mock.patch.object(queue.state, "load_index", index), \
                mock.patch.object(queue.state, "load_state", lambda j: {"blocked_by": list(blocked)}):
            n = queue.drain(CFG, out=out.append, sleep=sleeps.append, **kw)
        return n, calls["calls"], out, sleeps

    def test_loops_until_nothing_active(self):
        n, calls, out, _ = self.run_drain([rows("BUILD"), rows("REVIEW"), rows("MERGE_PENDING")], [True, True])
        self.assertEqual((n, calls), (2, 2))
        self.assertEqual(out.count("tick line"), 2)

    def test_nothing_to_do_runs_no_tick(self):
        n, calls, _, _ = self.run_drain([rows("COMPLETE", "NEEDS_INFO")], [])
        self.assertEqual((n, calls), (0, 0))

    def test_queued_job_that_can_start_keeps_going(self):
        n, calls, _, _ = self.run_drain([rows("QUEUED"), rows("BUILD"), rows("COMPLETE")], [True, True])
        self.assertEqual(calls, 2)

    def test_blocked_queued_job_does_not_keep_it_running(self):
        n, calls, _, _ = self.run_drain([rows("QUEUED")], [], blocked=[99])
        self.assertEqual(calls, 0)

    def test_queued_job_with_full_capacity_is_not_startable_alone(self):
        # one slot, one active job: the loop runs for the active job; when it parks, the queued one can start
        n, calls, _, _ = self.run_drain([rows("BUILD", "QUEUED"), rows("COMPLETE", "BUILD"), rows("COMPLETE", "COMPLETE")],
                                        [True, True])
        self.assertEqual(calls, 2)

    def test_locked_tick_waits_and_retries_without_counting(self):
        n, calls, _, sleeps = self.run_drain([rows("BUILD"), rows("COMPLETE")], [False, False, True], wait=7)
        self.assertEqual((n, calls, sleeps), (1, 3, [7, 7]))

    def test_lock_retries_are_bounded(self):
        with self.assertRaises(queue.FactoryError):
            self.run_drain([rows("BUILD")], [False] * 10, wait=1, max_lock_waits=3)

    def test_max_ticks_caps_the_loop(self):
        n, calls, out, _ = self.run_drain([rows("BUILD")], [True] * 10, max_ticks=3)
        self.assertEqual((n, calls), (3, 3))
        self.assertTrue(any("max-ticks" in l for l in out))

    def test_dry_run_is_one_tick(self):
        n, calls, _, _ = self.run_drain([rows("BUILD")], [True] * 3, dry=True)
        self.assertEqual((n, calls), (1, 1))


class Cli(unittest.TestCase):
    def test_parser(self):
        a = cli.build_parser().parse_args(["drain", "--max-ticks", "5", "--dry-run"])
        self.assertEqual((a.cmd, a.max_ticks, a.dry_run), ("drain", 5, True))

    def test_run_calls_drain(self):
        a = cli.build_parser().parse_args(["drain"])
        with mock.patch.object(cli.queue, "drain", return_value=2) as d:
            cli.run(a, CFG)
        self.assertEqual(d.call_args.args[0], CFG)


if __name__ == "__main__":
    unittest.main()
