"""An agent must not outlive the factory process that started it, and a second step must not start one more."""
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

SCRIPTS = str(Path(__file__).resolve().parent.parent / "scripts")
sys.path.insert(0, SCRIPTS)
from cf import watchdog  # noqa: E402
from cf.util import FactoryError  # noqa: E402


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


class Claim(unittest.TestCase):
    def test_refuses_while_an_earlier_agent_runs(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / ".agent.pid").write_text(str(os.getpid()))  # a live pid
            with self.assertRaises(FactoryError):
                watchdog._claim_job(Path(d))

    def test_a_dead_pid_is_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            p = subprocess.Popen(["true"])
            p.wait()
            (Path(d) / ".agent.pid").write_text(str(p.pid))
            watchdog._claim_job(Path(d))


class Terminate(unittest.TestCase):
    def test_sigterm_stops_the_agent(self):
        with tempfile.TemporaryDirectory() as d:
            job = Path(d) / "job"
            script = textwrap.dedent(f"""
                import sys, pathlib
                sys.path.insert(0, {SCRIPTS!r})
                from cf import watchdog
                watchdog.install_exit_guard()
                heal = {{"poll_s": 0.2, "confirm_s": 60, "stuck_after_s": 900,
                         "local_stuck_after_s": 1800, "max_run_s": 5400}}
                watchdog.run_watched(["sleep", "60"], "", {d!r}, dict(), pathlib.Path({d!r}) / "log", heal,
                                     worktree=None, job_dir=pathlib.Path({str(job)!r}))
            """)
            factory = subprocess.Popen([sys.executable, "-c", script])
            pidfile = job / ".agent.pid"
            for _ in range(50):
                if pidfile.exists():
                    break
                time.sleep(0.1)
            agent = int(pidfile.read_text())
            self.assertTrue(alive(agent))
            factory.send_signal(signal.SIGTERM)
            factory.wait(timeout=15)
            time.sleep(0.5)
            self.assertFalse(alive(agent), "the agent outlived the factory")


if __name__ == "__main__":
    unittest.main()
