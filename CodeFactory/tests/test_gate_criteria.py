"""The gate fails a job whose build.md does not mark every acceptance criterion `met`, and runs the App tests when
the branch touches App code. Issue 602 reached review with deferred criteria and failing App tests.

Run: python3 -m unittest discover -s CodeFactory/tests -v
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from cf import gate, config  # noqa: E402

SPEC = "## Acceptance criteria\n- [ ] AC-1: one\n  continues here\n- [ ] **AC-2**: two\n- [ ] AC-3: three\n"


class CriteriaVerdicts(unittest.TestCase):
    def test_every_criterion_met_passes(self):
        build = "- AC-1: met — test a\n- **AC-2**: met — test b\n- AC-3: met — test c\n"
        self.assertEqual(gate.criteria_problems(SPEC, build), [])

    def test_a_criterion_marked_not_met_fails(self):
        build = "- AC-1: met\n- AC-2: not met — deferred to round 4\n- AC-3: met\n"
        problems = gate.criteria_problems(SPEC, build)
        self.assertEqual(len(problems), 1)
        self.assertIn("AC-2 is not met", problems[0])

    def test_a_criterion_with_no_verdict_fails(self):
        build = "- AC-1: met\n- AC-2: met\n"
        problems = gate.criteria_problems(SPEC, build)
        self.assertEqual(len(problems), 1)
        self.assertIn("AC-3 has no verdict", problems[0])

    def test_missing_build_report_fails_every_criterion(self):
        self.assertEqual(len(gate.criteria_problems(SPEC, "")), 3)

    def test_a_spec_without_criteria_adds_no_problem(self):
        self.assertEqual(gate.criteria_problems("## Goal\nnone\n", ""), [])


class ExtraChecks(unittest.TestCase):
    RULE = {"name": "AppTests", "when": ["App/*", "AppTests/*"], "command": ["true"]}

    def test_a_rule_runs_when_a_changed_file_matches(self):
        self.assertEqual(gate.extra_checks(["App/Reader/View.swift"], [self.RULE]), [self.RULE])

    def test_a_rule_is_skipped_for_docs_only_changes(self):
        self.assertEqual(gate.extra_checks(["docs/search.md", "DooMailKit/Sources/X.swift"], [self.RULE]), [])

    def test_a_failing_command_is_a_problem_with_its_output(self):
        rule = {"name": "probe", "when": ["*"], "command": [sys.executable, "-c", "print('hi'); raise SystemExit(3)"]}
        with tempfile.TemporaryDirectory() as wt:
            problems, output = gate.run_extra_checks(Path(wt), [rule], timeout=30)
        self.assertEqual(problems, ["probe failed (exit 3)"])
        self.assertIn("== probe (exit 3)", output)
        self.assertIn("hi", output)

    def test_a_passing_command_adds_no_problem(self):
        rule = {"name": "probe", "when": ["*"], "command": [sys.executable, "-c", "pass"]}
        with tempfile.TemporaryDirectory() as wt:
            problems, _ = gate.run_extra_checks(Path(wt), [rule], timeout=30)
        self.assertEqual(problems, [])

    def test_worktree_placeholder_is_replaced(self):
        rule = {"name": "probe", "when": ["*"],
                "command": [sys.executable, "-c", "import sys; sys.exit(0 if sys.argv[1] else 1)", "{worktree}"]}
        with tempfile.TemporaryDirectory() as wt:
            problems, _ = gate.run_extra_checks(Path(wt), [rule], timeout=30)
        self.assertEqual(problems, [])


class CommittedConfig(unittest.TestCase):
    def test_app_tests_run_when_app_code_changes(self):
        rules = config.load().get("extra_checks", [])
        app = [r for r in rules if r["name"] == "AppTests"]
        self.assertEqual(len(app), 1)
        self.assertIn("App/*", app[0]["when"])
        self.assertIn("-only-testing:AppTests", app[0]["command"])


if __name__ == "__main__":
    unittest.main()
