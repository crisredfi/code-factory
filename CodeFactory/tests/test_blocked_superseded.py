"""A queued job waits on its `Depends on` issues; one rejected as already delivered (superseded) counts as done.

Fakes and in-memory rows only: no GitHub, no agents.
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from cf import lifecycle, queue, report, state  # noqa: E402

CFG = {"max_parallel_jobs": 1}


def row(issue, st, **kw):
    r = {"job_id": f"issue-{issue}", "issue": issue, "state": st, "priority": "P2", "queue_pos": issue,
         "title": f"t{issue}"}
    r.update(kw)
    return r


def child(issue, st, **kw):
    return {"job_id": f"issue-{issue}", "issue": issue, "state": st, "priority": "P2", "queue_pos": issue,
            "title": f"t{issue}", "created_at": "x", "updated_at": "x", **kw}


class IsBlocked(unittest.TestCase):
    def blocked(self, dep):
        job = row(2, "QUEUED", blocked_by=[1])
        by_issue = {2: job} if dep is None else {1: dep, 2: job}
        return queue.is_blocked(job, by_issue)

    def test_superseded_rejected_dependency_is_satisfied(self):
        self.assertFalse(self.blocked(row(1, "REJECTED", superseded=True)))

    def test_complete_dependency_is_satisfied(self):
        self.assertFalse(self.blocked(row(1, "COMPLETE")))

    def test_plain_rejected_dependency_blocks(self):
        self.assertTrue(self.blocked(row(1, "REJECTED")))
        self.assertTrue(self.blocked(row(1, "REJECTED", superseded=False)))

    def test_missing_or_unfinished_dependency_blocks(self):
        self.assertTrue(self.blocked(None))
        self.assertTrue(self.blocked(row(1, "BUILD")))
        self.assertTrue(self.blocked(row(1, "QUEUED", superseded=True)))

    def test_uses_the_lifecycle_rule(self):
        with mock.patch.object(lifecycle, "_satisfied", return_value=True):
            self.assertFalse(self.blocked(row(1, "BUILD")))

    def test_blockers_name_the_issue_and_its_state(self):
        job = row(3, "QUEUED", blocked_by=[1, 2, 9])
        by_issue = {1: row(1, "REJECTED"), 2: row(2, "BUILD"), 3: job}
        text = queue.blockers(job, by_issue)
        self.assertEqual(text, ["#1 is REJECTED", "#2 is BUILD", "#9 is not in the queue"])


class NextJobs(unittest.TestCase):
    def run_next(self, index_rows, states, dry=True):
        idx = {"jobs": {r["job_id"]: r for r in index_rows}}
        with mock.patch.object(queue.state, "load_index", lambda: idx), \
                mock.patch.object(queue.state, "load_state", lambda j: states[j]):
            return queue.next_jobs(CFG, dry)

    def test_job_behind_superseded_dependency_starts(self):
        out = self.run_next([row(1, "REJECTED", superseded=True), row(2, "QUEUED")],
                            {"issue-1": {}, "issue-2": {"blocked_by": [1]}})
        self.assertEqual(out, ["would start issue-2 [P2] t2"])

    def test_old_index_row_without_superseded_reads_state_json(self):
        out = self.run_next([row(1, "REJECTED"), row(2, "QUEUED")],
                            {"issue-1": {"superseded": True}, "issue-2": {"blocked_by": [1]}})
        self.assertEqual(out, ["would start issue-2 [P2] t2"])

    def test_old_index_row_plain_rejected_still_blocks_and_says_why(self):
        out = self.run_next([row(1, "REJECTED"), row(2, "QUEUED")],
                            {"issue-1": {}, "issue-2": {"blocked_by": [1]}})
        self.assertEqual(out[0], "nothing to start")
        self.assertIn("issue-2 is blocked: #1 is REJECTED", "\n".join(out))


class IndexRow(unittest.TestCase):
    def test_row_carries_superseded(self):
        self.assertTrue(state.index_row(child(1, "REJECTED", superseded=True))["superseded"])
        self.assertFalse(state.index_row(child(1, "REJECTED"))["superseded"])


class Status(unittest.TestCase):
    def test_status_explains_a_blocked_queued_job(self):
        idx = {"jobs": {"issue-1": row(1, "REJECTED"), "issue-2": row(2, "QUEUED")}}
        with mock.patch.object(report.state, "load_index", lambda: idx), \
                mock.patch.object(queue.state, "load_index", lambda: idx), \
                mock.patch.object(queue.state, "load_state", lambda j: {"blocked_by": [1]} if j == "issue-2" else {}), \
                mock.patch.object(report.state, "render_board", lambda: None):
            text = report.status(CFG)
        self.assertIn("blocked: #1 is REJECTED", text)


if __name__ == "__main__":
    unittest.main()
