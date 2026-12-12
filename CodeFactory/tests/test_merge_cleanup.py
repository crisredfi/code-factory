import sys, unittest
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from cf import github, util


class MergeCleanup(unittest.TestCase):
    def test_merged_pr_counts_when_local_branch_delete_fails(self):
        def fake(*a):
            if a[:2] == ("pr", "merge"):
                raise util.FactoryError("gh pr merge failed: failed to delete local branch")
            return "MERGED\n"
        with mock.patch.object(util, "gh", fake):
            github.merge_pr("https://x/pull/1", "squash")

    def test_real_merge_failure_still_raises(self):
        def fake(*a):
            if a[:2] == ("pr", "merge"):
                raise util.FactoryError("gh pr merge failed: not mergeable")
            return "OPEN\n"
        with mock.patch.object(util, "gh", fake):
            with self.assertRaises(util.FactoryError):
                github.merge_pr("https://x/pull/1", "squash")


if __name__ == "__main__":
    unittest.main()
