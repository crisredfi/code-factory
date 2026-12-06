"""Cleanup of finished work: orphaned Xcode build folders, and re-pointing a job to a moved worktree."""
import plistlib
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from cf import gate, lifecycle  # noqa: E402


def derived(root: Path, name: str, workspace: Path) -> Path:
    d = root / name
    d.mkdir(parents=True)
    (d / "info.plist").write_bytes(plistlib.dumps({"WorkspacePath": str(workspace)}))
    (d / "Build").mkdir()
    (d / "Build" / "x").write_text("x")
    return d


class OrphanDerivedData(unittest.TestCase):
    def test_only_folders_whose_project_is_gone_are_removed(self):
        tmp = Path(tempfile.mkdtemp())
        root = tmp / "DerivedData"
        alive = tmp / "alive" / "App.xcodeproj"
        alive.mkdir(parents=True)
        keep = derived(root, "App-alive", alive)
        gone = derived(root, "App-gone", tmp / "deleted" / "App.xcodeproj")
        (root / "ModuleCache").mkdir()  # no info.plist: not ours to judge
        rows = lifecycle.orphan_derived_data(dry=True, root=root)
        self.assertEqual(len(rows), 1)
        self.assertIn("App-gone: would remove", rows[0])
        self.assertTrue(gone.exists())  # a dry run deletes nothing
        rows = lifecycle.orphan_derived_data(dry=False, root=root)
        self.assertEqual(len(rows), 1)
        self.assertFalse(gone.exists())
        self.assertTrue(keep.exists())
        self.assertTrue((root / "ModuleCache").exists())

    def test_missing_root_is_fine(self):
        self.assertEqual(lifecycle.orphan_derived_data(dry=False, root=Path(tempfile.mkdtemp()) / "none"), [])


class RepointWorktree(unittest.TestCase):
    def cfg(self, tmp: Path, wt_dir: Path) -> dict:
        return {"target_repo": str(tmp), "worktree_dir": str(wt_dir)}

    def test_follows_a_moved_checkout(self):
        tmp = Path(tempfile.mkdtemp())
        new = tmp / "moved"
        (new / "issue-1").mkdir(parents=True)
        st = {"job_id": "issue-1", "worktree": str(tmp / "old" / "issue-1")}
        self.assertTrue(gate.repoint_worktree(st, self.cfg(tmp, new)))
        self.assertEqual(st["worktree"], str(new / "issue-1"))

    def test_leaves_an_existing_path_and_missing_targets_alone(self):
        tmp = Path(tempfile.mkdtemp())
        here = tmp / "here"
        here.mkdir()
        st = {"job_id": "issue-1", "worktree": str(here)}
        self.assertFalse(gate.repoint_worktree(st, self.cfg(tmp, tmp / "elsewhere")))
        self.assertEqual(st["worktree"], str(here))
        st = {"job_id": "issue-1", "worktree": str(tmp / "gone")}
        self.assertFalse(gate.repoint_worktree(st, self.cfg(tmp, tmp / "elsewhere")))  # nothing to point at
        self.assertEqual(st["worktree"], str(tmp / "gone"))
        self.assertFalse(gate.repoint_worktree({"job_id": "issue-1"}, self.cfg(tmp, tmp)))


if __name__ == "__main__":
    unittest.main()
