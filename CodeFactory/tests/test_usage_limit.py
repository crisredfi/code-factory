"""A runner usage limit is a wait, not a job error: it is detected from the agent log, never counted toward
max_step_errors, and the job waits for the retry time instead of going to NEEDS_HUMAN.

Run: python3 -m unittest discover -s CodeFactory/tests -v
"""
import datetime as dt
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from cf import agents, util  # noqa: E402

LIMIT_LOG = ("$ claude -p --model claude-opus-5-5 ...\nexit=1\n--- stdout ---\n"
             "You've hit your 5-hour limit · resets 4:40am (Europe/Madrid)\n\n--- stderr ---\n")


class UsageLimitDetection(unittest.TestCase):
    def test_reset_time_is_read_from_the_log(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "intake.log"
            log.write_text(LIMIT_LOG)
            self.assertEqual(agents.usage_limit_reset(log), "4:40am (Europe/Madrid)")

    def test_an_ordinary_failure_is_not_a_limit(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "build.log"
            log.write_text("error: SwiftCompile failed\nexit=1\n")
            self.assertIsNone(agents.usage_limit_reset(log))

    def test_a_missing_log_is_not_a_limit(self):
        self.assertIsNone(agents.usage_limit_reset(Path("/nonexistent/none.log")))

    def test_runner_limit_is_a_factory_error_so_old_handlers_still_catch_it(self):
        self.assertTrue(issubclass(util.RunnerLimit, util.FactoryError))


if __name__ == "__main__":
    unittest.main()
