"""Revise rounds: one coder per [must] finding, the runner's env block."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from cf import agents, paths  # noqa: E402

REVIEW = """VERDICT: CHANGES_REQUESTED
RISK: MEDIUM

## Findings
- [must] App/A.swift:10 — AC-3 is not implemented. The sink does not page.
  Implement it with the LiveShellContentTests cases.
- [should] App/B.swift:1 — rename this.
- [must] App/C.swift:5 — AC-5 reset is missing. — Add it.
"""

CFG = {"stages": {"build": {"model": "m-build"}}, "coding": None, "max_parallel_subtasks": 3}


class Env(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.saved = paths.JOBS
        paths.JOBS = self.tmp
        self.addCleanup(setattr, paths, "JOBS", self.saved)
        (self.tmp / "issue-1" / "round-1").mkdir(parents=True)
        self.st = {"job_id": "issue-1", "round": 2, "state": "BUILD", "phase": "revise"}

    def review(self, text):
        (self.tmp / "issue-1" / "round-1" / "review-code.md").write_text(text)


class OpenFindings(Env):
    def test_must_bullets_are_found_with_their_continuation_lines(self):
        self.review(REVIEW)
        found = agents.open_findings(self.st)
        self.assertEqual(len(found), 2)
        self.assertIn("AC-3 is not implemented", found[0])
        self.assertIn("Implement it with the LiveShellContentTests cases.", found[0])
        self.assertTrue(found[0].startswith("(code) "))
        self.assertIn("AC-5 reset is missing", found[1])

    def test_no_review_no_findings(self):
        self.assertEqual(agents.open_findings(self.st), [])


class CoderItems(Env):
    def test_one_finding_or_none_keeps_the_single_coder(self):
        items = agents.coder_items(self.st, CFG)
        self.assertEqual([i["tag"] for i in items], ["revise-code"])
        self.review("VERDICT: CHANGES_REQUESTED\n- [must] App/A.swift — one thing.\n")
        self.assertEqual([i["tag"] for i in agents.coder_items(self.st, CFG)], ["revise-code"])

    def test_several_findings_get_one_sequential_coder_each(self):
        self.review(REVIEW)
        items = agents.coder_items(self.st, CFG)
        self.assertEqual([i["tag"] for i in items], ["revise-code-1", "revise-code-2"])
        self.assertTrue(all(i["sequential"] for i in items))
        self.assertEqual(items[1]["output"], "build/revise-code-2.md")
        self.assertIn("coder 2 of 2", items[1]["extra"])
        self.assertIn("AC-5 reset is missing", items[1]["extra"])
        self.assertNotIn("AC-3 is not implemented", items[1]["extra"])

    def test_the_cap_groups_the_rest_on_the_last_coder(self):
        self.review("\n".join(f"- [must] f{n}.swift — thing {n}." for n in range(1, 8)) + "\n")
        items = agents.coder_items(self.st, CFG | {"revise": {"max_coders": 3}})
        self.assertEqual(len(items), 3)
        last = items[-1]["extra"]
        for n in (3, 4, 5, 6, 7):
            self.assertIn(f"thing {n}.", last)
        self.assertNotIn("thing 2.", last)


class RunnerEnv(unittest.TestCase):
    def test_config_env_is_added_and_wins(self):
        env = agents.runner_env({"runner": {"env": {"A": "1", "B": 2}}}, {"A": "shell", "C": "c"})
        self.assertEqual(env, {"A": "1", "B": "2", "C": "c"})
        self.assertEqual(agents.runner_env({"runner": {}}, {"C": "c"}), {"C": "c"})


class StepGivesAJobItsWorktree(unittest.TestCase):
    def run_step(self, st):
        from contextlib import nullcontext
        from unittest import mock
        from cf import gate, state, steps
        saved = []
        with mock.patch.object(state, "load_state", return_value=st), \
                mock.patch.object(state, "save_state", side_effect=saved.append), \
                mock.patch.object(state, "job_lock", return_value=nullcontext()), \
                mock.patch.object(steps, "_run_stage"), mock.patch.object(steps, "_clear_error"), \
                mock.patch.object(gate, "ensure_worktree", side_effect=lambda s, c: s.update(worktree="/w")) as ens:
            steps.step_job("issue-1", {"worktree_dir": "wt", "target_repo": "/nowhere"}, dry=False, out=lambda *_: None)
        return ens, saved

    def test_a_build_job_without_a_checkout_gets_one(self):
        ens, saved = self.run_step({"job_id": "issue-1", "state": "BUILD", "worktree": None})
        ens.assert_called_once()
        self.assertEqual(saved[0]["worktree"], "/w")

    def test_other_states_and_jobs_with_a_checkout_are_left_alone(self):
        ens, _ = self.run_step({"job_id": "issue-1", "state": "QUEUED", "worktree": None})
        ens.assert_not_called()
        ens, _ = self.run_step({"job_id": "issue-1", "state": "BUILD", "worktree": "/exists"})
        ens.assert_not_called()


if __name__ == "__main__":
    unittest.main()
