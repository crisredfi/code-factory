"""Watchdog: a hung shell tool call is killed on its own; the agent is not (incident D: `test.sh | tail` hung 15 min)."""
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from cf import watchdog  # noqa: E402

AGENT, SHELL, SLEEP, ORPHAN_GROUP = 100, 101, 102, 103
#            pid    ppid   pgid  cpu  comm
def row(pid, ppid, pgid, cpu=0.0, comm="x"):
    return (pid, ppid, pgid, cpu, comm)

AGENT_ROW = row(AGENT, 1, AGENT, 5.0, "claude")


class ToolCalls(unittest.TestCase):
    def test_finds_a_shell_and_its_group_including_orphans(self):
        rows = [AGENT_ROW, row(SHELL, AGENT, 200, comm="zsh"), row(SLEEP, SHELL, 200, comm="tail"),
                row(ORPHAN_GROUP, 1, 200, comm="sleep")]  # orphan: reparented to launchd, same group
        calls = watchdog.tool_calls(rows, AGENT)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["pgid"], 200)
        self.assertEqual(set(calls[0]["pids"]), {SHELL, SLEEP, ORPHAN_GROUP})

    def test_no_tool_call_when_a_non_shell_helper_runs(self):
        rows = [AGENT_ROW, row(SHELL, AGENT, 200, comm="zsh"), row(150, AGENT, 150, comm="node")]
        self.assertEqual(watchdog.tool_calls(rows, AGENT), [])

    def test_agent_alone_has_no_tool_call(self):
        self.assertEqual(watchdog.tool_calls([AGENT_ROW], AGENT), [])

    def test_never_targets_the_agents_own_group(self):
        rows = [AGENT_ROW, row(SHELL, AGENT, AGENT, comm="zsh")]
        call = watchdog.tool_calls(rows, AGENT)[0]
        killed = []
        orig = os.killpg
        os.killpg = lambda *a: killed.append(a)
        try:
            ks, os.kill = os.kill, lambda *a: None
            try:
                watchdog.kill_tool_group(call, AGENT)
            finally:
                os.kill = ks
        finally:
            os.killpg = orig
        self.assertEqual(killed, [])


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


class Judging(unittest.TestCase):
    def watch(self, table, **heal):
        h = {"max_run_s": 99999, "stuck_after_s": 900, "local_stuck_after_s": 900, "confirm_s": 60,
             "tool_stuck_after_s": 300, "max_tool_kills": 2, "launch_grace_s": 0}
        h.update(heal)
        clock = Clock()
        watchdog.fingerprint = lambda *a: "x"
        watchdog.tree_cpu = lambda pid: 1.0
        w = watchdog.Watch(os.getpid(), None, Path(tempfile.gettempdir()), h, False, clock=clock)
        w.table = table
        return w, clock

    def setUp(self):
        self._fp, self._cpu = watchdog.fingerprint, watchdog.tree_cpu

    def tearDown(self):
        watchdog.fingerprint, watchdog.tree_cpu = self._fp, self._cpu

    def make(self, rows, **heal):
        w, clock = self.watch(lambda: rows, **heal)
        w.pid = AGENT
        return w, clock

    def test_idle_tool_call_is_flagged_after_the_limit_not_before(self):
        rows = [AGENT_ROW, row(SHELL, AGENT, 200, comm="zsh"), row(SLEEP, SHELL, 200, comm="sleep")]
        w, clock = self.make(rows)
        clock.t = 299
        self.assertEqual(w.check()[0], "ACTIVE")
        clock.t = 301
        verdict, why = w.check()
        self.assertEqual(verdict, "TOOL_STUCK", why)
        self.assertIn("200", why)

    def test_a_tool_call_that_uses_cpu_is_left_alone(self):
        state = {"cpu": 0.0}

        def table():
            state["cpu"] += 5
            return [AGENT_ROW, row(SHELL, AGENT, 200, state["cpu"], "zsh")]
        w, clock = self.watch(table)
        w.pid = AGENT
        for t in (100, 200, 301, 400):
            clock.t = t
            self.assertNotEqual(w.check()[0], "TOOL_STUCK", t)

    def test_after_max_kills_the_normal_path_takes_over(self):
        rows = [AGENT_ROW, row(SHELL, AGENT, 200, comm="zsh")]
        w, clock = self.make(rows, max_tool_kills=1)
        w.tool_kills = 1
        clock.t = 1000
        self.assertEqual(w.check()[0], "SUSPECT")
        clock.t = 1100
        self.assertEqual(w.check()[0], "STUCK")

    def test_without_a_tool_call_it_is_suspect_then_stuck_as_before(self):
        w, clock = self.make([AGENT_ROW])
        clock.t = 950
        self.assertEqual(w.check()[0], "SUSPECT")


class RealHang(unittest.TestCase):
    def test_kills_the_stuck_tool_call_and_the_agent_carries_on(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            script = d / "agent.py"
            marker = d / "marker"
            script.write_text(textwrap.dedent(f"""
                import subprocess, sys, time
                # a "tool call": a shell in its own process group running a pipeline that never ends
                tool = subprocess.Popen(["sh", "-c", "sleep 600 | cat"], start_new_session=True)
                tool.wait()
                open({str(marker)!r}, "w").write("tool returned " + str(tool.returncode))
                print("agent finished")
            """))
            heal = {"poll_s": 0.5, "confirm_s": 60, "stuck_after_s": 900, "local_stuck_after_s": 900,
                    "max_run_s": 120, "tool_stuck_after_s": 2, "max_tool_kills": 2, "launch_grace_s": 0}
            started = time.time()
            code, out = watchdog.run_watched([sys.executable, str(script)], "", str(d), dict(os.environ),
                                             d / "log", heal, worktree=None, job_dir=d / "job")
            self.assertEqual(code, 0, out)
            self.assertLess(time.time() - started, 60)
            self.assertTrue(marker.read_text().startswith("tool returned"))
            self.assertIn("agent finished", out)
            text = (d / "log").read_text()
            self.assertIn("killed hung tool call", text)
            self.assertTrue((d / "log.snapshot.txt").exists())
            time.sleep(1)
            left = subprocess.run(["pgrep", "-f", "sleep 600"], capture_output=True, text=True).stdout.split()
            mine = [p for p in left if int(p) != os.getpid()]
            self.assertEqual(mine, [], "the hung sleep must be gone")


if __name__ == "__main__":
    unittest.main()
