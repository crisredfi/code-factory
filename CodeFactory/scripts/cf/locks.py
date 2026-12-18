"""Stale lock cleanup. A lock file must never need hand deletion.

Two kinds of lock live in a job folder:
- `.lock` is a flock(2) lock (state.job_lock). The kernel drops it when its holder dies, so the file itself
  never blocks anything; it is only clutter. It is removed when nobody holds it and it is a minute old.
- `.agent.pid` names the agent process that runs for the job (watchdog._claim_job). It goes stale when that
  process is gone, or when the pid was reused by an unrelated process started after the file was written.
"""
from __future__ import annotations

import fcntl
import os
import time
from pathlib import Path

from . import paths
from .watchdog import agent_pid_is_stale

LOCK_MIN_AGE_S = 60


def lock_is_stale(path: Path, now: float | None = None) -> bool:
    """True when nobody holds the flock on `path` and the file is at least LOCK_MIN_AGE_S old."""
    if (now or time.time()) - path.stat().st_mtime < LOCK_MIN_AGE_S:
        return False
    with open(path, "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        fcntl.flock(fh, fcntl.LOCK_UN)
    return True


def clear_stale(out=print, jobs_dir: Path | None = None) -> list[str]:
    """Remove stale lock files from every job folder. Each removal is reported through `out`."""
    jobs_dir = jobs_dir or paths.JOBS
    cleared = []
    if not jobs_dir.exists():
        return cleared
    for d in sorted(p for p in jobs_dir.iterdir() if p.is_dir()):
        pidfile = d / ".agent.pid"
        if pidfile.exists():
            why = agent_pid_is_stale(pidfile)
            if why:
                pidfile.unlink(missing_ok=True)
                cleared.append(f"cleared stale {d.name}/.agent.pid: {why}")
        lock = d / ".lock"
        if lock.exists():
            try:
                if lock_is_stale(lock):
                    lock.unlink(missing_ok=True)
                    cleared.append(f"cleared stale {d.name}/.lock: no process holds it")
            except OSError:
                pass
    for line in cleared:
        out(line)
    return cleared
