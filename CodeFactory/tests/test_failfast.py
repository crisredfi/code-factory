"""The fail-fast hook: a failed check ends the run, a red test-first run and a non-check do not."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HOOK = Path(__file__).resolve().parent.parent / "scripts" / "failfast_hook.py"
sys.path.insert(0, str(HOOK.parent))
import failfast_hook as ff  # noqa: E402


class Verdict(unittest.TestCase):
    def test_failed_test_run_stops(self):
        cmd = 'swift test --filter A > .factory-logs/s1-green.log 2>&1; echo "exit=$?"'
        self.assertIn("failed", ff.verdict(cmd, "✘ Test run with 6 tests failed\nexit=1", False))

    def test_red_run_of_test_first_work_is_allowed(self):
        cmd = 'swift test --filter A > .factory-logs/s1-red.log 2>&1; echo "exit=$?"'
        self.assertIsNone(ff.verdict(cmd, "✘ Test run failed\nexit=1", False))

    def test_passing_run_and_non_checks_are_allowed(self):
        self.assertIsNone(ff.verdict('swift test > l.log 2>&1; echo "exit=$?"', "exit=0", False))
        self.assertIsNone(ff.verdict("grep -n foo f.swift", "exit=1", False))

    def test_lint_failure_event_stops(self):
        self.assertIsNotNone(ff.verdict("make lint", "x.swift:3:1: error: File Length Violation", True))


class Hook(unittest.TestCase):
    def test_marker_and_stop_answer(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "a.log").write_text("x.swift:1:1: error: Expectation failed\n")
            marker = Path(d, "m.json")
            inp = json.dumps({"tool_name": "Bash", "cwd": d, "tool_response": {"stdout": "exit=2"},
                              "tool_input": {"command": 'swift test > a.log 2>&1; echo "exit=$?"'}})
            r = subprocess.run([sys.executable, str(HOOK)], input=inp, capture_output=True, text=True,
                               env={**os.environ, "CF_FAILFAST_FILE": str(marker)})
            self.assertFalse(json.loads(r.stdout)["continue"])
            self.assertIn("Expectation failed", json.loads(marker.read_text())["report"])

    def test_bad_input_is_let_through(self):
        r = subprocess.run([sys.executable, str(HOOK)], input="not json", capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout), (0, ""))


if __name__ == "__main__":
    unittest.main()


class LintGetsOneFix(unittest.TestCase):
    def _run(self, d, cmd, out):
        inp = json.dumps({"tool_name": "Bash", "cwd": d, "tool_response": {"stdout": out}, "tool_input": {"command": cmd}})
        marker = Path(d, "m.json")
        r = subprocess.run([sys.executable, str(HOOK)], input=inp, capture_output=True, text=True,
                           env={**os.environ, "CF_FAILFAST_FILE": str(marker)})
        return bool(r.stdout.strip()) and marker.exists()

    def test_lint_failures_never_stop_the_run(self):
        # Lint reports style on the whole project. The gate lints only the changed files, so a violation the builder
        # did not cause must not end its run, however many times it fails.
        lint = 'swiftlint lint --strict --quiet f.swift > l.log 2>&1; echo "EXIT: $?"'
        with tempfile.TemporaryDirectory() as d:
            for _ in range(3):
                self.assertFalse(self._run(d, lint, "EXIT: 2\nf.swift:1:1: error: Trailing Newline Violation"))
            self.assertFalse(self._run(d, "make lint", "EXIT: 2\nerror: Violation"))

    def test_lint_in_the_same_command_as_a_test_still_stops_on_the_test(self):
        both = 'swiftlint lint --quiet f.swift && swift test > g.log 2>&1; echo "exit=$?"'
        with tempfile.TemporaryDirectory() as d:
            self.assertTrue(self._run(d, both, "✘ Test run failed\nexit=1"))

    def test_test_failures_always_stop(self):
        t = 'swift test --filter A > g.log 2>&1; echo "exit=$?"'
        with tempfile.TemporaryDirectory() as d:
            self.assertTrue(self._run(d, t, "✘ Test run failed\nexit=1"))


class FullVerifyIsRefused(unittest.TestCase):
    def _pre(self, cmd):
        inp = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": cmd}})
        r = subprocess.run([sys.executable, str(HOOK)], input=inp, capture_output=True, text=True)
        return json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] if r.stdout.strip() else "allow"

    def test_full_verify_refused_narrow_checks_allowed(self):
        for c in ("make verify", "cd x && make verify > .factory-logs/v.log 2>&1", "python3 tools/run-verify.py",
                  "python3 -I tools/run-verify.py > a.log"):
            self.assertEqual(self._pre(c), "deny", c)
        for c in ("swift test --filter A", "xcodebuild test -only-testing:AppTests/A", "swiftlint lint f.swift",
                  "make lint", "cat tools/run-verify.py", "grep verify docs/BUILD.md"):
            self.assertEqual(self._pre(c), "allow", c)
