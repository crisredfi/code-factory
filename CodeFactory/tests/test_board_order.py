"""Board and status order: each column lists the job that entered it most recently first.

Run: python3 -m unittest discover -s CodeFactory/tests -v
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from cf import state  # noqa: E402


def row(job_id, priority="P2", pos=1):
    return {"job_id": job_id, "state": "BUILD", "priority": priority, "queue_pos": pos}


class NewestFirst(unittest.TestCase):
    def test_most_recent_entry_is_first(self):
        times = {"a": "2026-12-09T10:00:00Z", "b": "2026-12-09T12:00:00Z", "c": "2026-12-09T11:00:00Z"}
        rows = [row("a"), row("b"), row("c")]
        ordered = state.newest_first(rows, entered=lambda j, col: times[j])
        self.assertEqual([r["job_id"] for r in ordered], ["b", "c", "a"])

    def test_priority_and_queue_position_do_not_decide_the_order(self):
        times = {"old-p0": "2026-12-01T00:00:00Z", "new-p3": "2026-12-09T00:00:00Z"}
        rows = [row("old-p0", priority="P0", pos=1), row("new-p3", priority="P3", pos=99)]
        ordered = state.newest_first(rows, entered=lambda j, col: times[j])
        self.assertEqual([r["job_id"] for r in ordered], ["new-p3", "old-p0"])

    def test_equal_times_keep_job_id_order(self):
        rows = [row("job-9"), row("job-2"), row("job-5")]
        ordered = state.newest_first(rows, entered=lambda j, col: "2026-12-09T00:00:00Z")
        self.assertEqual([r["job_id"] for r in ordered], ["job-2", "job-5", "job-9"])

    def test_entered_at_reads_the_newest_entry_into_the_column(self):
        st = {
            "job_id": "x", "state": "BUILD", "updated_at": "2026-12-09T09:00:00Z",
            "history": [
                {"at": "2026-12-09T08:00:00Z", "from": None, "to": "BUILD"},
                {"at": "2026-12-09T09:00:00Z", "from": "BUILD", "to": "REVIEW"},
                {"at": "2026-12-09T10:00:00Z", "from": "REVIEW", "to": "BUILD"},
            ],
        }
        original = state.load_state
        state.load_state = lambda job_id: st
        try:
            self.assertEqual(state.entered_at("x", "BUILD"), "2026-12-09T10:00:00Z")
            self.assertEqual(state.entered_at("x", "REVIEW"), "2026-12-09T09:00:00Z")
        finally:
            state.load_state = original


if __name__ == "__main__":
    unittest.main()
