"""The knowledge clone: clone once, fast-forward after that, and point agents at the reference folder."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from cf import knowledge, paths  # noqa: E402
from cf.util import FactoryError  # noqa: E402


def git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@t", "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"})


class KnowledgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cf-knowledge-"))
        self.remote = self.tmp / "ios-knowledge-database.git"
        work = self.tmp / "work"
        work.mkdir()
        git("init", "-q", "-b", "hermes/nightly", cwd=work)
        (work / "ios-reference").mkdir()
        (work / "ios-reference" / "README.md").write_text("v1")
        git("add", "-A", cwd=work)
        git("commit", "-q", "-m", "first", cwd=work)
        subprocess.run(["git", "clone", "-q", "--bare", str(work), str(self.remote)], check=True)
        self.work = work
        self.state = self.tmp / "state"
        self.patch = mock.patch.object(paths, "STATE", self.state)
        self.patch.start()
        self.cfg = {"knowledge": {"enabled": True, "repo": str(self.remote), "branch": "hermes/nightly",
                                  "subpath": "ios-reference"}}

    def tearDown(self):
        self.patch.stop()

    def test_disabled_or_incomplete_config_is_off(self):
        self.assertIsNone(knowledge.settings({}))
        self.assertIsNone(knowledge.settings({"knowledge": {"enabled": False, "repo": "x"}}))
        self.assertIsNone(knowledge.settings({"knowledge": {"enabled": True}}))
        self.assertEqual(knowledge.note({}), "")
        self.assertIsNone(knowledge.reference_dir({}))

    def test_pull_clones_then_fast_forwards(self):
        self.assertIsNone(knowledge.reference_dir(self.cfg))  # not pulled yet
        first = knowledge.pull(self.cfg)
        self.assertIn("cloned", first)
        ref = knowledge.reference_dir(self.cfg)
        self.assertEqual(ref.name, "ios-reference")
        self.assertEqual((ref / "README.md").read_text(), "v1")

        self.assertIn("up to date", knowledge.pull(self.cfg))

        (self.work / "ios-reference" / "README.md").write_text("v2")
        git("commit", "-q", "-am", "nightly", cwd=self.work)
        git("push", "-q", str(self.remote), "hermes/nightly", cwd=self.work)
        self.assertIn("updated", knowledge.pull(self.cfg))
        self.assertEqual((ref / "README.md").read_text(), "v2")

    def test_pull_refuses_when_clone_diverged(self):
        knowledge.pull(self.cfg)
        clone = knowledge.clone_dir(self.cfg)
        git("commit", "-q", "--allow-empty", "-m", "local edit", cwd=clone)
        (self.work / "ios-reference" / "README.md").write_text("v3")
        git("commit", "-q", "-am", "remote", cwd=self.work)
        git("push", "-q", str(self.remote), "hermes/nightly", cwd=self.work)
        with self.assertRaises(FactoryError):
            knowledge.pull(self.cfg)

    def test_note_points_agents_at_the_reference(self):
        knowledge.pull(self.cfg)
        text = knowledge.note(self.cfg)
        self.assertIn(str(knowledge.reference_dir(self.cfg)), text)
        self.assertIn("README.md", text)


if __name__ == "__main__":
    unittest.main()
