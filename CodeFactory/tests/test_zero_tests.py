"""A green checks run that executed zero tests must not pass the gate.

Why: a test run can exit 0 while running nothing (every test skipped, filtered out, or unregistered). The
factory's whole premise is tests first, so a PASS with no tests executed is a false green.

Run: python3 -m unittest discover -s CodeFactory/tests -v
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from cf import gate  # noqa: E402


class ZeroTests(unittest.TestCase):
    def test_xctest_and_swift_testing_zero_runs_are_flagged(self):
        self.assertTrue(gate.zero_tests_ran("Test Suite 'All tests' passed.\n Executed 0 tests, with 0 failures"))
        self.assertTrue(gate.zero_tests_ran("✔ Test run with 0 tests passed after 0.001 seconds."))

    def test_unittest_pytest_and_tap_zero_runs_are_flagged(self):
        self.assertTrue(gate.zero_tests_ran("----------------------------------------------------------------------\n"
                                            "Ran 0 tests in 0.000s\n\nOK"))
        self.assertTrue(gate.zero_tests_ran("collected 0 items\n\nno tests ran in 0.01s"))
        self.assertTrue(gate.zero_tests_ran("TAP version 13\n1..0\n# tests 0\n"))

    def test_real_runs_are_not_flagged(self):
        self.assertFalse(gate.zero_tests_ran("Executed 12 tests, with 0 failures (0 unexpected)"))
        self.assertFalse(gate.zero_tests_ran("Ran 3 tests in 0.002s\n\nOK"))
        self.assertFalse(gate.zero_tests_ran("collected 4 items\n4 passed in 0.10s"))
        self.assertFalse(gate.zero_tests_ran("# tests 10\n# pass 10"))

    def test_output_without_a_test_runner_is_not_flagged(self):
        self.assertFalse(gate.zero_tests_ran("verify: total: PASS\nbuild ok"))
        self.assertFalse(gate.zero_tests_ran(""))


if __name__ == "__main__":
    unittest.main()
