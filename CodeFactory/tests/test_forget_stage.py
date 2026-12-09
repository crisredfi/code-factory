"""A failed review decision reruns only the reviewers without a valid verdict; a passed review is not run again.

Run: python3 -m unittest discover -s CodeFactory/tests -v
"""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from cf import state, steps  # noqa: E402


class ForgetStage(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.jd = Path(self.tmp.name) / "issue-9"
        self.rd = self.jd / "round-7"
        self.rd.mkdir(parents=True)
        self._saved = state.job_dir
        state.job_dir = lambda job_id: self.jd
        self.done = ["REVIEW|None|7|review-architecture", "REVIEW|None|7|review-code",
                     "REVIEW|None|7|review-security", "REVIEW|None|7|revise-code", "BUILD|plan|7|builder"]
        self.st = {"job_id": "issue-9", "state": "REVIEW", "phase": None, "round": 7, "done": list(self.done)}

    def tearDown(self):
        state.job_dir = self._saved
        self.tmp.cleanup()

    def run_forget(self):
        saved = {}
        with mock.patch.object(state, "load_state", side_effect=lambda job_id: dict(self.st, done=list(self.st["done"]))), \
             mock.patch.object(state, "save_state", side_effect=lambda st: saved.update(st)):
            steps._forget_stage("issue-9")
        return saved.get("done", self.st["done"])

    def test_passed_reviews_keep_their_run_and_the_invalid_one_is_run_again(self):
        (self.rd / "review-architecture.md").write_text("VERDICT: PASS\nRISK: LOW\n")
        (self.rd / "review-code.md").write_text("VERDICT: PASS\nRISK: LOW\n")
        (self.rd / "review-security.md").write_text("VERDICT: PASS\n")  # no RISK line: not valid
        kept = self.run_forget()
        self.assertIn("REVIEW|None|7|review-architecture", kept)
        self.assertIn("REVIEW|None|7|review-code", kept)
        self.assertNotIn("REVIEW|None|7|review-security", kept)
        self.assertIn("REVIEW|None|7|revise-code", kept)
        self.assertIn("BUILD|plan|7|builder", kept, "keys of other stages are not touched")

    def test_a_review_with_a_changes_verdict_is_valid_and_keeps_its_run(self):
        (self.rd / "review-architecture.md").write_text("VERDICT: CHANGES\nRISK: MEDIUM\n")
        kept = self.run_forget()
        self.assertIn("REVIEW|None|7|review-architecture", kept)


if __name__ == "__main__":
    unittest.main()
