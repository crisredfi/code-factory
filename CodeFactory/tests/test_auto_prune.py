"""The tick archives finished jobs older than `prune_after`, so the board keeps only recent work. Nothing is deleted.

Run: python3 -m unittest discover -s CodeFactory/tests -v
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from cf import queue  # noqa: E402

ROWS = ["issue-1: archived (2026-12-01T00:00:00Z) old thing",
        "issue-2: kept, an unfinished job refers to it",
        "issue-3: would archive (2026-12-01T00:00:00Z) other"]


class AutoPrune(unittest.TestCase):
    def test_no_setting_means_no_prune(self):
        with mock.patch.object(queue.lifecycle, "prune_jobs") as prune:
            self.assertEqual(queue.auto_prune({}, False, print), [])
        prune.assert_not_called()

    def test_dry_run_never_archives(self):
        with mock.patch.object(queue.lifecycle, "prune_jobs") as prune:
            self.assertEqual(queue.auto_prune({"prune_after": "2d"}, True, print), [])
        prune.assert_not_called()

    def test_only_archived_lines_are_reported_and_logged(self):
        logged = []
        with mock.patch.object(queue.lifecycle, "prune_jobs", return_value=ROWS) as prune:
            out = queue.auto_prune({"prune_after": "2d"}, False, logged.append)
        prune.assert_called_once_with("2d", False)
        self.assertEqual(out, [ROWS[0]])
        self.assertEqual(logged, [f"board: {ROWS[0]}"])


if __name__ == "__main__":
    unittest.main()
