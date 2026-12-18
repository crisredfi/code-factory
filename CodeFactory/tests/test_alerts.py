"""Alerts: a parked job and an idle factory leave a line in alerts.log and (on macOS, outside CI) a notification.
A permission refusal names the refused command and the allowlist entry that fixes it. No test shows a notification."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from cf import alerts, paths, state  # noqa: E402
from test_factory import Base  # noqa: E402

BLOCKED = """STATUS: BLOCKED

## Blocked
- **Test verification is impossible for the agent: `factory/test.sh` is refused by the permission gate** ("This command requires approval"), in three forms.
- Also `git merge origin/main` was not allowed.
"""


class Refusals(unittest.TestCase):
    def test_finds_the_refused_commands(self):
        self.assertEqual(alerts.refused_commands(BLOCKED), ["factory/test.sh", "git merge origin/main"])

    def test_ignores_rules_and_prose(self):
        self.assertEqual(alerts.refused_commands("`Bash(git:*)` is not allowed, so `the` thing was denied"), [])

    def test_allowlist_entries(self):
        e = alerts.allowlist_entry
        self.assertEqual(e("factory/test.sh -only-testing:X"), "Bash(factory/test.sh:*)")
        self.assertEqual(e("bash factory/test.sh"), "Bash(bash factory/test.sh:*)")
        self.assertEqual(e("git merge origin/main"), "Bash(git merge:*)")
        self.assertEqual(e("FOO=1 swift test"), "Bash(swift test:*)")
        self.assertEqual(e("xcodebuild test -scheme A"), "Bash(xcodebuild:*)")
        self.assertEqual(e("make verify"), "Bash(make:*)")


class Parking(Base):
    def setUp(self):
        super().setUp()
        self.sent = []
        self.patches = [mock.patch.object(alerts, "can_notify", lambda: True),
                        mock.patch.object(alerts, "notify_macos", lambda t, b: self.sent.append((t, b)) or True)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        super().tearDown()

    def job(self, to_state="BUILD"):
        st = state.new_state("issue-5", 5, "Fix the thing", "u", ["factory"], self.cfg_now(), 1)
        st["state"] = to_state
        state.save_state(st)
        return st

    def lines(self):
        p = alerts.log_path()
        return p.read_text().splitlines() if p.exists() else []

    def test_needs_human_alerts_log_and_notification(self):
        st = self.job()
        state.set_state(st, "NEEDS_HUMAN", "gate failed in round 5, the last allowed round")
        self.assertEqual(len(self.lines()), 1)
        self.assertIn("issue-5 needs a human", self.lines()[0])
        self.assertEqual(self.sent[0][0], "Factory: issue-5 needs a human")

    def test_permission_refusal_names_command_and_fix(self):
        st = self.job()
        self.write("issue-5", "build.md", BLOCKED)
        state.set_state(st, "NEEDS_HUMAN", "builder blocked by the session (a human must allow the command): Test verification")
        body = self.sent[0][1]
        self.assertIn("refused `factory/test.sh`, `git merge origin/main`", body)
        self.assertIn("`Bash(factory/test.sh:*)`", body)
        self.assertIn("`Bash(git merge:*)`", body)
        self.assertIn("--allowedTools", body)

    def test_merge_pending_and_split_review_alert(self):
        state.set_state(self.job("REVIEW"), "MERGE_PENDING", "all reviews PASS")
        state.set_state(self.job("BUILD"), "SPLIT_REVIEW", "builder proposed 3 sub-issues")
        self.assertEqual(len(self.lines()), 2)
        self.assertIn("ready to merge", self.lines()[0])
        self.assertIn("factory merge issue-5", self.sent[0][1])

    def test_ordinary_moves_do_not_alert(self):
        state.set_state(self.job("INTAKE"), "SPEC", "accepted")
        self.assertEqual(self.lines(), [])

    def test_disabled_writes_nothing(self):
        alerts.alert({"alerts": {"enabled": False}}, "t", "b")
        self.assertEqual(self.lines(), [])

    def test_macos_off_still_logs(self):
        alerts.alert({"alerts": {"macos": False}}, "t", "b")
        self.assertEqual(len(self.lines()), 1)
        self.assertEqual(self.sent, [])

    def test_idle_alerts_once_per_distinct_leftovers(self):
        alerts.idle({}, ["issue-1 is NEEDS_HUMAN: x"])
        alerts.idle({}, ["issue-1 is NEEDS_HUMAN: x"])
        self.assertEqual(len(self.lines()), 1)
        alerts.idle({}, [])
        alerts.idle({}, ["issue-1 is NEEDS_HUMAN: x"])
        self.assertEqual(len(self.lines()), 2)
        self.assertIn("Factory idle: 1 job(s) need you", self.lines()[0])


class Delivery(unittest.TestCase):
    def test_no_notification_in_ci_or_when_silenced(self):
        with mock.patch.object(alerts.sys, "platform", "darwin"), mock.patch.object(alerts.shutil, "which", lambda n: "/x"):
            with mock.patch.dict("os.environ", {"CI": "true"}, clear=True):
                self.assertFalse(alerts.can_notify())
            with mock.patch.dict("os.environ", {"CODEFACTORY_NO_NOTIFY": "1"}, clear=True):
                self.assertFalse(alerts.can_notify())
            with mock.patch.dict("os.environ", {}, clear=True):
                self.assertTrue(alerts.can_notify())

    def test_osascript_command_is_escaped(self):
        with mock.patch.object(alerts.subprocess, "run") as run:
            alerts.notify_macos('Factory: "x"', 'a "quoted"\nline \\ done')
        script = run.call_args[0][0][2]
        self.assertEqual(run.call_args[0][0][:2], ["osascript", "-e"])
        self.assertEqual(script, 'display notification "a \\"quoted\\" line \\\\ done" with title "Factory: \\"x\\""')


if __name__ == "__main__":
    unittest.main()
