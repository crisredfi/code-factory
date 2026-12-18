"""End to end: a job goes from QUEUED to COMPLETE through the real controller (the `factory.py` command line), with a
fake `claude` (the config's runner.command) and a fake `gh` on PATH. The project is a temporary git repo with a bare
origin; nothing here calls the real runner, the network, xcodebuild or LM Studio, and nothing outside the temp folder
is touched.

Stages covered: sync, QUEUED -> INTAKE -> SPEC -> BUILD (plan, subtask wave, integrate, the real gate with the project's
checks.sh) -> REVIEW (three reviewers) -> MERGE_PENDING (push, PR) -> COMPLETE (auto-merge through gh).
Cases: a merge whose local branch delete fails still ends COMPLETE; a killed factory leaves no agent running.
"""
import json
import os
os.environ.setdefault("CODEFACTORY_NO_NOTIFY", "1")  # tests never pop notifications
import signal
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

REAL = Path(__file__).resolve().parent.parent
ENTRY = REAL / "scripts" / "factory.py"
GIT = ["git", "-c", "user.email=t@example.com", "-c", "user.name=t"]

FAKE_CLAUDE = textwrap.dedent('''\
    #!{python}
    """A stand-in for `claude -p`: reads the prompt, writes the file the stage expects, commits when a builder would."""
    import os, re, subprocess, sys, time
    from pathlib import Path
    prompt = sys.stdin.read()
    out = Path(re.search(r"^- Write your output to: (.+)$", prompt, re.M).group(1).strip())
    jd = Path(re.search(r"^- Job folder: (.+?)/?$", prompt, re.M).group(1))
    wt = re.search(r"^- Worktree: (.+)$", prompt, re.M).group(1).strip()
    rel = str(out.relative_to(jd))
    if os.environ.get("FAKE_CLAUDE_HANG"):
        Path(os.environ["FAKE_CLAUDE_HANG"]).write_text(str(os.getpid()))
        time.sleep(120)
    out.parent.mkdir(parents=True, exist_ok=True)
    if rel == "intake.md":
        out.write_text("DECISION: ACCEPT\\nRISK: LOW\\nSCOPE: small\\n\\n## Summary\\nA tiny change.\\n")
    elif rel == "spec.md":
        out.write_text("# Spec\\n\\n## Acceptance criteria\\n- [ ] AC-1: feature.txt exists\\n")
    elif rel == "build/plan.json":
        out.write_text('{{"mode": "single", "subtasks": [{{"id": "s1", "specialist": "os-engineer", '
                       '"covers": ["AC-1"], "depends_on": []}}]}}')
    elif rel == "build/subtasks/s1.md":
        Path(wt, "feature.txt").write_text("done\\n")
        out.write_text("STATUS: DONE\\nRED: test_feature fails, feature.txt is missing\\nGREEN: test_feature passes\\n")
    elif rel == "build.md":
        git = ["git", "-c", "user.email=t@example.com", "-c", "user.name=t", "-C", wt]
        subprocess.run([*git, "add", "feature.txt"], check=True)
        subprocess.run([*git, "commit", "-qm", "Add feature.txt"], check=True)
        out.write_text("STATUS: READY\\n\\n## Acceptance criteria\\n- AC-1: met\\n")
    elif re.fullmatch(r"round-\\d+/review-\\w+\\.md", rel):
        out.write_text("VERDICT: PASS\\nRISK: LOW\\n\\nLooks fine.\\n")
    else:
        sys.exit("fake claude: no behaviour for " + rel)
''')

FAKE_GH = textwrap.dedent('''\
    #!/bin/sh
    # A stand-in for the gh CLI. Records every call; pr view reports the state kept in $FAKE_GH_DIR/state.
    echo "$@" >> "$FAKE_GH_DIR/calls.log"
    case "$1 $2" in
      "pr create") echo "https://github.com/example/project/pull/7" ;;
      "pr view") cat "$FAKE_GH_DIR/state" ;;
      "pr merge")
        echo MERGED > "$FAKE_GH_DIR/state"
        if [ -n "$FAKE_GH_MERGE_CLEANUP_FAILS" ]; then
          echo "failed to delete local branch factory/issue-1: it is checked out in a worktree" >&2
          exit 1
        fi ;;
    esac
    exit 0
''')


def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


class E2E(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.gh_dir = self.tmp / "gh"
        self.gh_dir.mkdir()
        (self.gh_dir / "state").write_text("OPEN\n")
        self._script(self.bin / "claude", FAKE_CLAUDE.format(python=sys.executable))
        self._script(self.bin / "gh", FAKE_GH)
        self.project = self._make_project()
        self.env = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}", "CODEFACTORY_PROJECT": str(self.project),
                    "FAKE_GH_DIR": str(self.gh_dir)}
        self.env.pop("FAKE_GH_MERGE_CLEANUP_FAILS", None)
        self.env.pop("FAKE_CLAUDE_HANG", None)

    def _script(self, path, text):
        path.write_text(text)
        path.chmod(path.stat().st_mode | stat.S_IEXEC)

    def _make_project(self):
        origin, work = self.tmp / "origin.git", self.tmp / "project"
        run(["git", "init", "-q", "--bare", "-b", "main", str(origin)]).check_returncode()
        run(["git", "clone", "-q", str(origin), str(work)]).check_returncode()
        (work / "factory").mkdir()
        (work / "factory" / "checks.sh").write_text("#!/usr/bin/env bash\nset -e\ntest -f feature.txt\necho checks ok\n")
        (work / "README.md").write_text("hi\n")
        run([*GIT, "-C", str(work), "add", "-A"]).check_returncode()
        run([*GIT, "-C", str(work), "commit", "-qm", "init"]).check_returncode()
        run(["git", "-C", str(work), "branch", "-M", "main"]).check_returncode()
        run(["git", "-C", str(work), "push", "-q", "-u", "origin", "main"]).check_returncode()
        cfg = json.loads((REAL / "factory.config.json").read_text())
        cfg["github"].update(repo="example/project", comments=False)
        cfg.pop("target_repo", None)
        cfg["worktree_dir"] = ".worktrees"
        cfg["runner"] = {"command": "claude", "extra_args": [], "env": {}}
        cfg["models"]["local"] = {}
        cfg["extra_checks"], cfg["test_registration"] = [], []
        cfg["fail_fast"] = {"enabled": False}
        cfg["auto_split"] = {"enabled": False}
        cfg["auto_merge"] = {"enabled": True, "max_risk": "MEDIUM"}
        cfg["intake"] = {"high_risk_needs_human": True}
        cfg["prune_after"] = ""
        cfg["max_parallel_subtasks"] = 1
        cfg["self_heal"].update(enabled=False, poll_s=1, launch_grace_s=0)
        (work / "factory" / "factory.config.json").write_text(json.dumps(cfg, indent=2))
        return work

    def factory(self, *args, env=None):
        return run([sys.executable, str(ENTRY), *args], env=env or self.env, cwd=str(self.tmp), timeout=120)

    def sync_issue(self):
        f = self.tmp / "issues.json"
        f.write_text(json.dumps([{"number": 1, "title": "Add feature", "body": "Add feature.txt", "url": "https://x/issues/1",
                                  "labels": [{"name": "factory"}]}]))
        res = self.factory("sync", "--from-file", str(f))
        self.assertEqual(res.returncode, 0, res.stderr)

    def job_state(self):
        return json.loads((self.project / "factory" / ".state" / "jobs" / "issue-1" / "state.json").read_text())

    def drive_to_end(self, max_ticks=12):
        seen = []
        for _ in range(max_ticks):
            res = self.factory("tick")
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            seen.append(self.job_state()["state"])
            if seen[-1] in ("COMPLETE", "NEEDS_HUMAN", "FAILED", "REJECTED"):
                break
        return seen

    def test_a_job_runs_from_queued_to_complete(self):
        self.sync_issue()
        self.assertEqual(self.job_state()["state"], "QUEUED")
        seen = self.drive_to_end()
        st = self.job_state()
        self.assertEqual(st["state"], "COMPLETE", f"states seen {seen}; history {[h['note'] for h in st['history']]}")
        walked = [h["to"] for h in st["history"]]
        for stage in ["INTAKE", "SPEC", "BUILD", "REVIEW", "MERGE_PENDING", "COMPLETE"]:
            self.assertIn(stage, walked)
        jd = self.project / "factory" / ".state" / "jobs" / "issue-1"
        self.assertIn("GATE: PASS", (jd / "round-1" / "checks.md").read_text())
        for name in ["architecture", "code", "security"]:
            self.assertTrue((jd / "round-1" / f"review-{name}.md").exists(), name)
        calls = (self.gh_dir / "calls.log").read_text()
        self.assertIn("pr create", calls)
        self.assertIn("pr ready", calls)
        self.assertIn("pr merge", calls)
        remote = run(["git", "--git-dir", str(self.tmp / "origin.git"), "log", "--oneline", "factory/issue-1"]).stdout
        self.assertIn("Add feature.txt", remote, "the branch was pushed to origin")
        self.assertFalse(Path(st["worktree"]).exists(), "the merged job's checkout is removed")

    def test_a_merge_whose_local_branch_delete_fails_still_ends_complete(self):
        self.env["FAKE_GH_MERGE_CLEANUP_FAILS"] = "1"
        self.sync_issue()
        seen = self.drive_to_end()
        st = self.job_state()
        self.assertEqual(st["state"], "COMPLETE", f"states seen {seen}; history {[h['note'] for h in st['history']]}")
        self.assertIn("pr view", (self.gh_dir / "calls.log").read_text(), "the controller asked GitHub for the PR state")

    def test_a_killed_factory_leaves_no_agent_running(self):
        self.sync_issue()
        self.assertEqual(self.factory("next").returncode, 0)
        pidfile = self.tmp / "agent.pid"
        self.env["FAKE_CLAUDE_HANG"] = str(pidfile)
        factory = subprocess.Popen([sys.executable, str(ENTRY), "step", "issue-1"], env=self.env, cwd=str(self.tmp),
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            for _ in range(100):
                if pidfile.exists() and pidfile.read_text().strip():
                    break
                time.sleep(0.1)
            self.assertTrue(pidfile.exists(), "the fake agent never started")
            agent = int(pidfile.read_text())
            os.kill(agent, 0)  # alive
            factory.send_signal(signal.SIGTERM)
            factory.wait(timeout=20)
            time.sleep(0.5)
            with self.assertRaises(ProcessLookupError):
                os.kill(agent, 0)
        finally:
            if factory.poll() is None:
                factory.kill()
            factory.communicate()
            if pidfile.exists():  # never leave the fake agent behind, whatever the assertions said
                try:
                    os.kill(int(pidfile.read_text()), signal.SIGKILL)
                except (ProcessLookupError, ValueError):
                    pass


if __name__ == "__main__":
    unittest.main()
