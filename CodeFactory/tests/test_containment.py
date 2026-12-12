"""Agents are contained: their state is ignored, their Claude config can be separate, xcrun is read-only.

Run: python3 -m unittest discover -s CodeFactory/tests -v
"""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from cf import agents, gate, install  # noqa: E402


class Containment(unittest.TestCase):
    def test_exclude_is_added_once(self):
        with tempfile.TemporaryDirectory() as d:
            subprocess.run(["git", "init", "-q", d], check=True)
            gate.exclude_agent_state(Path(d))
            gate.exclude_agent_state(Path(d))
            lines = (Path(d) / ".git/info/exclude").read_text().splitlines()
            for p in gate.AGENT_STATE_EXCLUDES:
                self.assertEqual(lines.count(p), 1, p)
            self.assertIn(".claude/ce-memory.db", lines)
            self.assertIn("DerivedData/", lines)

    def test_config_dir_is_exported_only_when_set(self):
        self.assertNotIn("CLAUDE_CONFIG_DIR", agents.runner_env({"runner": {}}, {}))
        out = agents.runner_env({"runner": {"config_dir": "/tmp/agent-claude"}}, {"CLAUDE_CONFIG_DIR": "/x"})
        self.assertEqual(out["CLAUDE_CONFIG_DIR"], "/tmp/agent-claude")

    def test_xcrun_is_read_only(self):
        args = install.with_tools(["--allowedTools", "--disallowedTools"], ["xcodebuild", "xcrun"])
        self.assertNotIn("Bash(xcrun:*)", args)
        self.assertIn("Bash(xcrun simctl list:*)", args)
        self.assertIn("Bash(xcrun --find:*)", args)
        self.assertIn("Bash(xcodebuild:*)", args)


if __name__ == "__main__":
    unittest.main()
