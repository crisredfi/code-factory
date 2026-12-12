"""The gate compares failing checks with a baseline run on the base commit, so only regressions fail a job.

Why: iBTT #179 spent 4 hours and 5 rounds on failures that already existed on the base branch.
Tests use fake checks scripts in a throwaway git repo, never xcodebuild.

Run: python3 -m unittest discover -s CodeFactory/tests -v
"""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from cf import gate  # noqa: E402


def make_repo(script: str) -> Path:
    repo = Path(tempfile.mkdtemp()) / "repo"
    repo.mkdir()
    for args in (["init", "-q", "-b", "main"], ["config", "user.email", "t@t"], ["config", "user.name", "t"]):
        subprocess.run(["git", *args], cwd=repo, check=True)
    (repo / "checks.sh").write_text(script)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=repo, check=True)
    return repo


class Signature(unittest.TestCase):
    def test_same_failing_lines_give_the_same_signature(self):
        a = "ok\nerror: Foo.swift:3 bad\nFAIL: testX\n"
        b = "noise\nFAIL: testX\nerror: Foo.swift:3 bad\n"
        self.assertEqual(gate.failure_signature(a, "/w/1"), gate.failure_signature(b, "/w/2"))

    def test_worktree_path_is_ignored(self):
        self.assertEqual(gate.failure_signature("error: /w/1/Foo.swift bad", "/w/1"),
                         gate.failure_signature("error: /w/2/Foo.swift bad", "/w/2"))

    def test_a_new_failure_changes_the_signature(self):
        self.assertNotEqual(gate.failure_signature("FAIL: a", "/w"), gate.failure_signature("FAIL: a\nFAIL: b", "/w"))

    def test_zero_failure_summaries_are_not_failures(self):
        self.assertEqual(gate.failure_signature("Executed 12 tests, with 0 failures", "/w"), [])


class Baseline(unittest.TestCase):
    def test_baseline_runs_in_a_clean_worktree_and_is_cached(self):
        repo = make_repo("#!/bin/bash\necho 'FAIL: testOld'\necho FACTORY_CHECKS_CWD=$PWD\nexit 1\n")
        cache = Path(tempfile.mkdtemp()) / "baseline.md"
        b = gate.baseline(repo, "main", "checks.sh", cache, 60)
        self.assertFalse(b["passed"])
        self.assertEqual(b["signature"], ["FAIL: testOld"])
        self.assertTrue(cache.exists())
        sha = subprocess.run(["git", "rev-parse", "main"], cwd=repo, capture_output=True, text=True).stdout.strip()
        self.assertEqual(b["sha"], sha)
        # second call is served from the cache (the script is not run again)
        (repo / "checks.sh").write_text("exit 0\n")
        again = gate.baseline(repo, "main", "checks.sh", cache, 60)
        self.assertEqual(again["signature"], ["FAIL: testOld"])
        self.assertEqual(subprocess.run(["git", "worktree", "list"], cwd=repo, capture_output=True,
                                        text=True).stdout.count("\n"), 1)

    def test_a_passing_base_is_recorded_as_passed(self):
        repo = make_repo("#!/bin/bash\necho fine\n")
        b = gate.baseline(repo, "main", "checks.sh", Path(tempfile.mkdtemp()) / "baseline.md", 60)
        self.assertTrue(b["passed"])


class PreExisting(unittest.TestCase):
    base = {"passed": False, "signature": ["FAIL: a"]}

    def test_identical_signature_is_pre_existing(self):
        self.assertTrue(gate.is_preexisting(self.base, ["FAIL: a"]))

    def test_different_signature_is_a_regression(self):
        self.assertFalse(gate.is_preexisting(self.base, ["FAIL: a", "FAIL: b"]))

    def test_passing_base_or_empty_signature_never_skips(self):
        self.assertFalse(gate.is_preexisting({"passed": True, "signature": []}, []))
        self.assertFalse(gate.is_preexisting({"passed": False, "signature": []}, []))


class ChecksCwd(unittest.TestCase):
    def test_absent_line_gives_no_warning(self):
        self.assertIsNone(gate.cwd_warning("all good", "/w/1"))

    def test_matching_line_gives_no_warning(self):
        self.assertIsNone(gate.cwd_warning("FACTORY_CHECKS_CWD=/w/1\n", "/w/1"))

    def test_other_directory_warns(self):
        w = gate.cwd_warning("x\nFACTORY_CHECKS_CWD=/elsewhere\n", "/w/1")
        self.assertIn("/elsewhere", w)


if __name__ == "__main__":
    unittest.main()
