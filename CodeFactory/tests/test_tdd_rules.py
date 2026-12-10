"""Test-first rules: a red run must compile and fail on an assertion, every covered subtask records RED and GREEN,
and a build waits until every planned subtask has run. Issue 611 reached the gate with a red test that did not
compile and with subtasks that had not run.

Run only these while iterating: python3 -I -m unittest discover -s tests -p test_tdd_rules.py
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from cf import decide, gate  # noqa: E402
import failfast_hook as hook  # noqa: E402

RED_LOG = "swift test --filter NewMailCandidateTests > .factory-logs/s1-red.log 2>&1"
GREEN_LOG = "swift test --filter NewMailCandidateTests > .factory-logs/s1-run1.log 2>&1"
COMPILE_ERROR = ("/w/NewMailCandidateTests.swift:75:27: error: value of type 'NewMailCandidate' has no member 'date'\n"
                 "SwiftCompile normal arm64 /w/NewMailCandidateTests.swift failed with a nonzero exit code\n"
                 "** BUILD FAILED **")
ASSERTION_FAIL = "✘ Test run with 2 tests in 1 suite failed after 0.02 seconds with 1 issue.\n  Expectation failed: x == y"


class RedRuns(unittest.TestCase):
    def test_a_red_run_that_compiled_and_failed_on_an_assertion_is_allowed(self):
        self.assertIsNone(hook.verdict(RED_LOG, ASSERTION_FAIL, True))

    def test_a_red_run_that_did_not_compile_stops_the_run(self):
        report = hook.verdict(RED_LOG, COMPILE_ERROR, True)
        self.assertIsNotNone(report)
        self.assertIn("did not compile", report)

    def test_a_failing_run_that_is_not_red_still_stops_the_run(self):
        self.assertIsNotNone(hook.verdict(GREEN_LOG, ASSERTION_FAIL, True))

    def test_a_passing_run_is_fine(self):
        self.assertIsNone(hook.verdict(GREEN_LOG, "✔ Test run with 2 tests passed", False))


class RedAndGreenEvidence(unittest.TestCase):
    PLAN = {"subtasks": [
        {"id": "s1", "specialist": "ios-engineer", "covers": ["AC-1"]},
        {"id": "s2", "specialist": "test-engineer", "covers": ["AC-2"]},
        {"id": "s3", "specialist": "os-engineer", "covers": []},
    ]}

    def test_complete_evidence_passes(self):
        reports = {"s1": "RED: t -> expected 1, got 0\nGREEN: t -> passed\n", "s2": "RED: u -> fails\n"}
        self.assertEqual(gate.tdd_problems(self.PLAN, reports), [])

    def test_missing_red_is_a_problem(self):
        reports = {"s1": "GREEN: t -> passed\n", "s2": "RED: u -> fails\n"}
        problems = gate.tdd_problems(self.PLAN, reports)
        self.assertEqual(len(problems), 1)
        self.assertIn("s1 has no RED line", problems[0])

    def test_implementation_without_green_is_a_problem(self):
        reports = {"s1": "RED: t -> fails\n", "s2": "RED: u -> fails\n"}
        problems = gate.tdd_problems(self.PLAN, reports)
        self.assertIn("s1 has no GREEN line", problems[0])

    def test_a_subtask_covering_nothing_needs_no_evidence(self):
        self.assertEqual(gate.tdd_problems(self.PLAN, {"s1": "RED: t\nGREEN: t\n", "s2": "RED: u\n"}), [])


class PendingSubtasks(unittest.TestCase):
    PLAN = {"subtasks": [{"id": "s1"}, {"id": "s2"}, {"id": "s3"}]}

    def test_subtasks_with_a_success_record_are_not_pending(self):
        st = {"done": ["BUILD|subtasks|1|sub-s1", "BUILD|subtasks|2|sub-s2"]}
        self.assertEqual(decide.pending_subtasks(st, self.PLAN), ["s3"])

    def test_a_success_record_from_any_round_counts(self):
        st = {"done": ["BUILD|subtasks|1|sub-s1", "BUILD|subtasks|1|sub-s2", "BUILD|subtasks|1|sub-s3"]}
        self.assertEqual(decide.pending_subtasks(st, self.PLAN), [])

    def test_no_records_means_every_subtask_is_pending(self):
        self.assertEqual(decide.pending_subtasks({"done": []}, self.PLAN), ["s1", "s2", "s3"])


if __name__ == "__main__":
    unittest.main()
