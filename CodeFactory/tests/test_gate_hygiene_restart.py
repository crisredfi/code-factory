"""Gate hygiene (incident C) and restart from BUILD (incident F)."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from cf import gate, lifecycle, state, steps, util  # noqa: E402
from test_factory import Base, GIT_ID, issue  # noqa: E402


def git(root, *args):
    return subprocess.run(["git", *GIT_ID, "-C", str(root), *args], check=True, capture_output=True, text=True).stdout


class Restore(unittest.TestCase):
    def repo(self, d):
        git(d, "init", "-q", "-b", "main")
        (d / ".claude").mkdir()
        (d / ".claude" / "plugin-state.json").write_text("{}\n")
        (d / "code.txt").write_text("a\n")
        git(d, "add", "-A")
        git(d, "commit", "-qm", "init")
        return d

    def test_tracked_plugin_state_is_restored_other_work_is_not(self):
        with tempfile.TemporaryDirectory() as d:
            d = self.repo(Path(d))
            (d / ".claude" / "plugin-state.json").write_text('{"touched": 1}\n')
            (d / "code.txt").write_text("changed\n")
            restored = gate.restore_local_state(d, [".claude/"])
            self.assertEqual(restored, [".claude/plugin-state.json"])
            self.assertEqual((d / ".claude" / "plugin-state.json").read_text(), "{}\n")
            self.assertEqual((d / "code.txt").read_text(), "changed\n")  # the agent's work stays

    def test_staged_and_deleted_state_files_are_restored_too(self):
        with tempfile.TemporaryDirectory() as d:
            d = self.repo(Path(d))
            (d / ".claude" / "plugin-state.json").unlink()
            self.assertEqual(gate.restore_local_state(d, [".claude/"]), [".claude/plugin-state.json"])
            self.assertTrue((d / ".claude" / "plugin-state.json").exists())

    def test_advice_names_files_and_commands(self):
        text = gate.dirty_advice([" M src/a.swift", "?? notes.txt"])
        self.assertIn("git add src/a.swift notes.txt", text)
        self.assertIn("git checkout HEAD -- src/a.swift", text)
        self.assertIn("rm notes.txt", text)


class GateAndRestart(Base):
    def setUp(self):
        super().setUp()
        self.work = self.make_repo()
        self.sync([issue(7, "Add a thing", ["factory", "priority:P1"])])
        from cf import queue
        queue.next_jobs(self.cfg_now())
        self.write("issue-7", "intake.md", "DECISION: ACCEPT\nRISK: LOW\nSCOPE: small\n")
        steps.apply("issue-7", self.cfg_now())
        self.write("issue-7", "spec.md", "- [ ] AC-1: x\n")
        steps.apply("issue-7", self.cfg_now())
        self.commit_in_worktree("issue-7")

    def set_state(self, name, **kw):
        st = state.load_state("issue-7")
        st["state"] = name
        st.update(kw)
        state.save_state(st)
        return st

    def test_gate_no_longer_fails_on_a_rewritten_tracked_state_file(self):
        st = state.load_state("issue-7")
        wt = Path(st["worktree"])
        cfg = self.cfg_now()
        cfg["local_state_paths"] = [".claude/"]
        # the file is tracked on main (plugin state the project committed); the job's branch picks it up by merging
        (self.work / ".claude").mkdir(exist_ok=True)
        (self.work / ".claude" / "p.json").write_text("{}\n")
        git(self.work, "add", "-f", ".claude/p.json")
        git(self.work, "commit", "-qm", "track state on main")
        git(self.work, "push", "-q", "origin", "main")
        git(wt, "fetch", "-q", "origin")
        git(wt, "merge", "-q", "--no-edit", "origin/main")
        (wt / ".claude" / "p.json").write_text('{"hook": "rewrote me"}\n')
        gate.run_gate(st, cfg)
        out = (state.round_dir(st) / "checks.md").read_text()
        self.assertNotIn("uncommitted changes", out)
        self.assertEqual((wt / ".claude" / "p.json").read_text(), "{}\n")

    def test_gate_message_for_real_dirty_work_says_how_to_clear_it(self):
        st = state.load_state("issue-7")
        wt = Path(st["worktree"])
        (wt / "feature.txt").write_text("edited\n")
        gate.run_gate(st, self.cfg_now())
        out = (state.round_dir(st) / "checks.md").read_text()
        self.assertIn("uncommitted changes: feature.txt", out)
        self.assertIn("git checkout HEAD -- feature.txt", out)

    def test_restart_from_build_starts_a_new_round(self):
        st = self.set_state("BUILD", round=1, round_limit=3, error_streak=2, last_error="boom")
        lifecycle.restart_job(st, self.cfg_now())
        st = state.load_state("issue-7")
        self.assertEqual((st["state"], st["round"], st["phase"]), ("BUILD", 2, "revise"))
        self.assertEqual(st["error_streak"], 0)
        self.assertIn("Restart", (state.job_dir("issue-7") / "feedback-1.md").read_text())

    def test_feedback_from_review_and_failed(self):
        for name in ("REVIEW", "FAILED"):
            st = self.set_state(name)
            lifecycle.feedback_job(st, self.cfg_now(), "fix it")
            self.assertEqual(state.load_state("issue-7")["state"], "BUILD", name)

    def test_refused_while_an_agent_is_running(self):
        import os
        st = self.set_state("BUILD")
        pidfile = state.job_dir("issue-7") / ".agent.pid"
        pidfile.write_text(str(os.getpid()))
        with self.assertRaises(util.FactoryError) as cm:
            lifecycle.restart_job(st, self.cfg_now())
        self.assertIn("agent running", str(cm.exception))
        self.assertEqual(state.load_state("issue-7")["state"], "BUILD")
        pidfile.unlink()

    def test_stale_pid_does_not_block_a_restart(self):
        st = self.set_state("BUILD")
        (state.job_dir("issue-7") / ".agent.pid").write_text("99999")
        before = st["round"]
        lifecycle.restart_job(st, self.cfg_now())
        self.assertEqual(state.load_state("issue-7")["round"], before + 1)

    def test_other_states_still_refuse(self):
        st = self.set_state("MERGE_PENDING")
        with self.assertRaises(util.FactoryError):
            lifecycle.feedback_job(st, self.cfg_now(), "x")


if __name__ == "__main__":
    unittest.main()
