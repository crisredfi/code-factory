"""A fail-fast stop goes back to the coder like a blocked build, and only a spent budget asks a human.

Run: python3 -m unittest discover -s CodeFactory/tests -v
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from cf import decide, state  # noqa: E402

CFG = {"max_stuck_rounds": 2, "max_revisions_per_day": 25}


class FailFastRetry(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.jd = Path(self.tmp.name) / "issue-9"
        self.jd.mkdir()
        self._saved = state.job_dir, state.all_states
        state.job_dir = lambda job_id: self.jd
        self.st = {"job_id": "issue-9", "state": "BUILD", "phase": "build", "round": 1, "round_limit": 5,
                   "stuck_streak": 0, "history": []}
        state.all_states = lambda: [self.st]  # only this job, never the real queue

    def tearDown(self):
        state.job_dir, state.all_states = self._saved
        self.tmp.cleanup()

    def test_a_failed_check_sends_the_job_back_to_the_coder_with_its_output(self):
        to, note = decide.fail_fast_outcome(self.st, CFG, "swift test exit 1")
        self.assertEqual(to, "BUILD")
        self.assertEqual(self.st["round"], 2)
        self.assertEqual(self.st["phase"], "revise")
        self.assertEqual(self.st["stuck_streak"], 1)
        checks = (self.jd / "round-1" / "checks.md").read_text()
        self.assertIn("a check failed and ended the run: swift test exit 1", checks)
        self.assertIn("sent back to the coder", note)

    def test_a_failure_asks_a_human_only_after_the_stuck_budget_is_spent(self):
        self.st["stuck_streak"] = 2
        to, note = decide.fail_fast_outcome(self.st, CFG, "swift test exit 1")
        self.assertEqual(to, "NEEDS_HUMAN")
        self.assertIn("a human decides", note)

    def test_the_last_allowed_round_still_asks_a_human(self):
        self.st["round"] = self.st["round_limit"]
        to, _ = decide.fail_fast_outcome(self.st, CFG, "swift test exit 1")
        self.assertEqual(to, "NEEDS_HUMAN")


if __name__ == "__main__":
    unittest.main()
