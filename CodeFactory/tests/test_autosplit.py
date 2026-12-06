"""A spec with too many criteria is split into small issues and the job becomes an epic. GitHub is stubbed."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_factory import Base  # noqa: E402

from cf import autosplit, decide, github, state, steps, util  # noqa: E402


def spec(n: int) -> str:
    acs = "\n".join(f"- [ ] AC-{i}: criterion {i} text\n  continues on a second line" for i in range(1, n + 1))
    return ("# Spec: demo\n\n## Goal\nDo the demo.\n\n## Platforms\n- macOS\n\n## Platform rules the criteria depend on\n"
            f"- keep secrets out\n\n## Acceptance criteria\n{acs}\n\n## Test plan\nWrite tests first.\n\n"
            "## Out of scope\n- Everything else.\n")


class AutoSplit(Base):
    def setUp(self):
        super().setUp()
        self.cfg["auto_split"] = {"enabled": True}
        st = state.new_state("issue-9", 9, "Big thing", "https://github.com/o/r/issues/9",
                             ["factory", "area/ai", "factory:needs-human"], self.cfg, 5)
        st["state"] = "SPEC"
        state.save_state(st)
        state.job_dir("issue-9").mkdir(parents=True, exist_ok=True)
        self.created = []
        self.numbers = iter(range(100, 200))

    def create(self, cfg, title, body, labels=None):
        n = next(self.numbers)
        self.created.append((n, title, body, labels))
        return n

    def run_spec(self, n):
        (state.job_dir("issue-9") / "spec.md").write_text(spec(n))
        with mock.patch.object(github, "create_issue", side_effect=self.create), \
                mock.patch.object(util, "gh", return_value="old body\n"):
            return steps.apply("issue-9", self.cfg)

    def test_twelve_criteria_become_three_parts_of_four_in_a_chain(self):
        to, note = self.run_spec(12)
        self.assertEqual(to, "WAITING_CHILDREN")
        self.assertEqual([c[0] for c in self.created], [100, 101, 102])
        bodies = [c[2] for c in self.created]
        self.assertTrue(bodies[0].startswith("Parent: #9 · part 1 of 3"))
        self.assertNotIn("Depends on", bodies[0])
        self.assertIn("Depends on: #100", bodies[1])
        self.assertIn("Depends on: #101", bodies[2])
        for i, body in enumerate(bodies):
            own = {f"AC-{n}" for n in range(1 + 4 * i, 5 + 4 * i)}
            for ac in own:
                self.assertIn(f"- [ ] {ac}:", body)
            self.assertNotIn(f"- [ ] AC-{(8 + 4 * i) % 12 + 1}:", body)
        self.assertIn("continues on a second line", bodies[0])
        self.assertIn("keep secrets out", bodies[0])
        self.assertEqual(self.created[0][3], ["area/ai", "factory"])  # parent's labels, not its factory:* states
        self.assertEqual(state.load_state("issue-9")["children"], [100, 101, 102])

    def test_children_are_queued_p0_ahead_of_everything_in_order(self):
        self.run_spec(12)
        order = [r["job_id"] for r in sorted(state.load_index()["jobs"].values(),
                                             key=lambda r: (r["priority"], r["queue_pos"])) if r["state"] == "QUEUED"]
        self.assertEqual(order[:3], ["issue-100", "issue-101", "issue-102"])
        self.assertEqual(state.load_state("issue-101")["parent"], 9)
        self.assertEqual(state.load_state("issue-101")["blocked_by"], [100])

    def test_eight_or_fewer_criteria_are_built_not_split(self):
        to, _ = self.run_spec(8)
        self.assertEqual(to, "BUILD")
        self.assertEqual(self.created, [])

    def test_a_part_of_a_split_is_never_split_again(self):
        st = state.load_state("issue-9")
        st["parent"] = 3
        state.save_state(st)
        to, _ = self.run_spec(12)
        self.assertEqual(to, "BUILD")

    def test_switched_off_builds_as_before(self):
        self.cfg["auto_split"] = {"enabled": False}
        to, _ = self.run_spec(12)
        self.assertEqual(to, "BUILD")

    def test_a_failure_halfway_resumes_without_duplicates(self):
        (state.job_dir("issue-9") / "spec.md").write_text(spec(12))
        calls = {"n": 0}

        def flaky(cfg, title, body, labels=None):
            calls["n"] += 1
            if calls["n"] == 2:
                raise util.FactoryError("gh down")
            return self.create(cfg, title, body, labels)

        with mock.patch.object(github, "create_issue", side_effect=flaky), mock.patch.object(util, "gh", return_value=""):
            with self.assertRaises(util.FactoryError):
                steps.apply("issue-9", self.cfg)
        self.assertEqual(len(self.created), 1)
        self.run_spec(12)
        self.assertEqual([c[0] for c in self.created], [100, 101, 102], "part 1 was not created twice")

    def test_chunks_are_balanced(self):
        self.assertEqual([len(c) for c in autosplit.chunks(list(range(9)), 4)], [3, 3, 3])
        self.assertEqual([len(c) for c in autosplit.chunks(list(range(10)), 4)], [4, 3, 3])


class PartPrompt(Base):
    def test_the_spec_writer_is_told_to_keep_a_part_to_its_listed_criteria(self):
        from cf import agents
        part = state.new_state("issue-5", 5, "Part", "", ["factory"], self.cfg, 1)
        part["parent"] = 3
        whole = state.new_state("issue-6", 6, "Whole", "", ["factory"], self.cfg, 2)
        self.assertIn("exactly the acceptance criteria the issue lists",
                      agents.stage_items("spec", self.cfg, part)[0]["extra"])
        self.assertEqual(agents.stage_items("spec", self.cfg, whole)[0]["extra"], "")
        self.assertEqual(agents.stage_items("intake", self.cfg, part)[0]["extra"], "")


class ScratchLogs(unittest.TestCase):
    def test_gate_ignores_agent_scratch_logs(self):
        from cf import gate
        for name in ["build-s12.txt", "build-int-lint.log", ".factory-logs/run.txt", "sub/.factory-logs/x"]:
            self.assertTrue(gate.is_local_state(name, []), name)
        self.assertFalse(gate.is_local_state("App/Settings/Build.swift", []))


if __name__ == "__main__":
    unittest.main()
