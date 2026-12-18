"""Doctor preflight: the runner allowlist must permit the project's test command and git merge/fetch/pull."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from cf import install, preflight, report  # noqa: E402

TEMPLATE = json.loads((Path(__file__).resolve().parent.parent / "templates" / "project-config.json").read_text())
ARGS = ["--permission-mode", "acceptEdits", "--allowedTools", "Bash(git status:*)", "Bash(git commit:*)",
        "--disallowedTools", "Bash(git push --force:*)"]


class Rules(unittest.TestCase):
    def test_prefix_exact_and_wildcard(self):
        m = preflight.rule_matches
        self.assertTrue(m("Bash(git status:*)", "git status"))
        self.assertTrue(m("Bash(git status:*)", "git status -s"))
        self.assertFalse(m("Bash(git status:*)", "git statusx"))
        self.assertTrue(m("Bash(git:*)", "git merge origin/main"))
        self.assertTrue(m("Bash(factory/test.sh)", "factory/test.sh"))
        self.assertFalse(m("Bash(factory/test.sh)", "factory/test.sh -only-testing:X"))
        self.assertTrue(m("Bash", "anything"))
        self.assertFalse(m("Read(/x/**)", "ls"))

    def test_denied_wins(self):
        args = ARGS[:3] + ["Bash(git:*)"] + ARGS[4:]
        self.assertTrue(preflight.permitted(args, "git merge x"))
        self.assertFalse(preflight.permitted(args, "git push --force origin x"))

    def test_incident_config_fails(self):
        # the allowlist of the night: no factory/test.sh, no git merge
        probs = preflight.problems({"test_command": "factory/test.sh", "runner": {"extra_args": ARGS}}, None)
        bad = {label: detail for label, ok, detail in probs if not ok}
        self.assertEqual(len(bad), 4, probs)
        self.assertIn("Bash(factory/test.sh:*)", next(d for l, d in bad.items() if "factory/test.sh" in l))
        self.assertTrue(any("git merge" in l for l in bad))

    def test_fixed_config_passes(self):
        args = ARGS[:3] + ["Bash(factory/test.sh:*)", "Bash(bash factory/test.sh:*)", "Bash(git merge:*)",
                           "Bash(git fetch:*)", "Bash(git pull:*)"] + ARGS[3:]
        probs = preflight.problems({"test_command": "factory/test.sh", "runner": {"extra_args": args}}, None)
        self.assertTrue(all(ok for _, ok, _ in probs), probs)


class Discovery(unittest.TestCase):
    def test_reads_claude_md_then_agents_md_then_the_script(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self.assertEqual(preflight.mandated_test_command({}, root), (None, ""))
            (root / "factory").mkdir()
            (root / "factory" / "test.sh").write_text("#!/bin/sh\n")
            self.assertEqual(preflight.mandated_test_command({}, root)[0], "factory/test.sh")
            (root / "AGENTS.md").write_text("Run tests with `scripts/run-test.sh --fast`.")
            self.assertEqual(preflight.mandated_test_command({}, root), ("scripts/run-test.sh", "AGENTS.md"))
            (root / "CLAUDE.md").write_text("**Run tests with `factory/test.sh`, never xcodebuild.**")
            self.assertEqual(preflight.mandated_test_command({}, root), ("factory/test.sh", "CLAUDE.md"))
            self.assertEqual(preflight.mandated_test_command({"test_command": "make t"}, root)[0], "make t")


class DoctorAndInstall(unittest.TestCase):
    def test_template_allows_git_merge_fetch_pull(self):
        for cmd in preflight.REQUIRED_GIT:
            self.assertTrue(preflight.permitted(TEMPLATE["runner"]["extra_args"], cmd), cmd)

    def test_install_adds_the_test_command_to_the_allowlist(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            (root / "factory").mkdir()
            (root / "factory" / "test.sh").write_text("#!/bin/sh\n")
            cfg = install.build_config(root, "python", {})
            self.assertEqual(cfg["test_command"], "factory/test.sh")
            self.assertTrue(preflight.permitted(cfg["runner"]["extra_args"], "factory/test.sh -only-testing:X"))
            self.assertTrue(preflight.permitted(cfg["runner"]["extra_args"], "bash factory/test.sh"))

    def test_doctor_reports_fail_lines(self):
        from cf import paths
        cfg = json.loads(json.dumps(TEMPLATE))
        cfg["test_command"] = "factory/test.sh"
        cfg["runner"]["extra_args"] = ARGS
        text = report.doctor(cfg)
        self.assertIn("[FAIL] runner allowlist permits the test command `factory/test.sh`", text)
        self.assertIn("Bash(factory/test.sh:*)", text)
        self.assertIn("[FAIL] runner allowlist permits `git merge origin/main`", text)
        self.assertIn("some checks failed", text)


if __name__ == "__main__":
    unittest.main()
