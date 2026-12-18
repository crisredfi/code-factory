"""Watch one agent run and decide whether it is really stuck.

An agent counts as making progress when any of these moves: the CPU time of its process tree (tests and
builds it runs are work), its git worktree (HEAD or changed files), or its job folder (the files it writes).
If none moves for `stuck_after_s` (`local_stuck_after_s` for a local model), the watchdog marks the run
SUSPECT. It becomes STUCK only if the silence lasts another `confirm_s`, so one quiet poll is not enough.
For a local model the LM Studio server is also checked: if it no longer answers, the run is stuck for sure.
A run that exceeds `max_run_s` is stuck whatever it is doing. A stuck run is killed and its process group
is cleaned up. The caller decides whether to retry.

Two more rules came from a night of hangs where the agent never produced a thing (no CPU, no output, no file):
- A run that has used almost no CPU and changed nothing `launch_grace_s` after it started never got going (it
  was blocked at launch, for example by a permission prompt nobody answered). It is stuck at once, instead of
  after the full silence limit. Off when `launch_grace_s` is 0 or absent. A run that used any real CPU, or
  changed a file, is never judged by this rule.
- A shell tool call that hangs is killed on its own. An agent ran `test.sh | tail -20`; an orphaned `sleep` kept the
  pipe open, the tool call never returned, and the agent sat at 0% CPU for 15 minutes. The agent's tree still had
  a live child, so nothing looked wrong. After `tool_stuck_after_s` (default 300) of silence, if the only live
  descendants are shell tool calls (and the processes sharing their process group), the watchdog kills the
  process group of that tool call, not the agent. The agent sees the call return and carries on. After
  `max_tool_kills` (default 2) such kills, or when there is no tool call to kill, the normal SUSPECT -> STUCK
  path applies and the agent is restarted.
- When a run turns SUSPECT, and again just before it is killed, a snapshot of its process tree is saved next
  to its log (`<log>.snapshot.txt`): process states, network connections and a short stack sample. The next
  hang then leaves evidence of what it was waiting on.
"""
from __future__ import annotations

import hashlib
import os
import re
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

from . import util
from .util import FactoryError


class Stuck(Exception):
    """Raised inside the agent runner when the watchdog killed the run. The reason says why."""


class FailFast(FactoryError):
    """The builder ran a check (test, lint, build) that failed, and the fail-fast hook ended the run.
    The job goes back to the coder with the failing output, as a blocked build does; a human is asked only
    after max_stuck_rounds of these in a row."""


class StuckAgent(FactoryError):
    """An agent stayed stuck through every retry. The stage cannot finish without a human."""


CPU_EPSILON_S = 0.5
_CPU_TIME = re.compile(r"^(?:(\d+)-)?(?:(\d+):)?(\d+):(\d+(?:\.\d+)?)$")


def parse_cputime(text: str) -> float:
    """`ps` TIME values: [[dd-]hh:]mm:ss[.ff]. Returns seconds."""
    m = _CPU_TIME.match(text.strip())
    if not m:
        return 0.0
    days, hours, minutes, seconds = m.groups()
    return float(seconds) + 60 * int(minutes) + 3600 * int(hours or 0) + 86400 * int(days or 0)


def tree_cpu(pid: int) -> float:
    """Total CPU seconds used by a process and all its descendants."""
    res = subprocess.run(["ps", "-axo", "pid=,ppid=,time="], capture_output=True, text=True)
    children: dict[int, list[int]] = {}
    cpu: dict[int, float] = {}
    for line in res.stdout.splitlines():
        parts = line.split(None, 2)
        if len(parts) < 3:
            continue
        p, parent = int(parts[0]), int(parts[1])
        cpu[p] = parse_cputime(parts[2])
        children.setdefault(parent, []).append(p)
    total, stack, seen = 0.0, [pid], set()
    while stack:
        p = stack.pop()
        if p in seen:
            continue
        seen.add(p)
        total += cpu.get(p, 0.0)
        stack.extend(children.get(p, []))
    return total


def tree_pids(pid: int) -> list[int]:
    """A process and all its descendants."""
    res = subprocess.run(["ps", "-axo", "pid=,ppid="], capture_output=True, text=True)
    children: dict[int, list[int]] = {}
    for line in res.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2:
            children.setdefault(int(parts[1]), []).append(int(parts[0]))
    out, stack, seen = [], [pid], set()
    while stack:
        p = stack.pop()
        if p in seen:
            continue
        seen.add(p)
        out.append(p)
        stack.extend(children.get(p, []))
    return out


def _capture(cmd: list[str], timeout: int, max_lines: int = 80) -> str:
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        lines = (res.stdout + res.stderr).splitlines()
        text = "\n".join(lines[:max_lines])
        return text + (f"\n... ({len(lines) - max_lines} more lines)" if len(lines) > max_lines else "")
    except (OSError, subprocess.SubprocessError) as e:
        return f"({cmd[0]} failed: {e})"


def snapshot(pid: int, why: str) -> str:
    """What an agent's process tree is doing right now: states, network connections, a short stack sample of the
    root process. Never raises, and never runs longer than about 30 seconds."""
    pids = tree_pids(pid)
    plist = ",".join(str(p) for p in pids)
    parts = [f"=== snapshot {time.strftime('%Y-%m-%d %H:%M:%S')}: {why}",
             "--- processes (pid ppid stat etime cputime command)",
             _capture(["ps", "-o", "pid=,ppid=,stat=,etime=,time=,command=", "-p", plist], 5),
             "--- network and socket connections (lsof)",
             _capture(["lsof", "-nP", "-a", "-i", "-p", plist], 10),
             "--- stack sample of the root process (2 s)",
             _capture(["sample", str(pid), "2", "-mayDie"], 20, max_lines=60)]
    return "\n".join(parts) + "\n"


def fingerprint(worktree: str | None, job_dir: Path) -> str:
    """A hash that changes when the worktree or the job's files change. Logs are left out."""
    h = hashlib.sha256()
    if worktree and Path(worktree).exists():
        h.update(util.git(worktree, "rev-parse", "HEAD", check=False).encode())
        h.update(util.git(worktree, "status", "--porcelain", check=False).encode())
    if job_dir.exists():
        for p in sorted(job_dir.rglob("*")):
            if p.is_file() and "logs" not in p.relative_to(job_dir).parts:
                st = p.stat()
                h.update(f"{p.relative_to(job_dir)}:{st.st_mtime_ns}:{st.st_size}".encode())
    return h.hexdigest()


def transcript_dir(cwd) -> Path | None:
    """Where Claude Code writes the session transcripts of an agent started in `cwd`."""
    if not cwd:
        return None
    return Path.home() / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(Path(cwd).resolve()))


def transcript_stamp(folder: Path | None) -> str:
    """Changes whenever an agent session in `folder` writes a line. A model that is reading and thinking
    (one request after another, no edit yet) uses no CPU of its own and changes no file, but its transcript
    grows with every tool call and reply, so this is what tells working from hung."""
    if folder is None or not folder.exists():
        return ""
    try:
        return ";".join(f"{f.name}:{st.st_mtime_ns}:{st.st_size}"
                        for f in sorted(folder.glob("*.jsonl")) for st in [f.stat()])
    except OSError:
        return ""


SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish"}


def process_table() -> list[tuple[int, int, int, float, str]]:
    """(pid, ppid, pgid, cpu seconds, command name) for every process."""
    res = subprocess.run(["ps", "-axo", "pid=,ppid=,pgid=,time=,comm="], capture_output=True, text=True)
    rows = []
    for line in res.stdout.splitlines():
        parts = line.split(None, 4)
        if len(parts) < 5:
            continue
        try:
            rows.append((int(parts[0]), int(parts[1]), int(parts[2]), parse_cputime(parts[3]),
                         os.path.basename(parts[4])))
        except ValueError:
            continue
    return rows


def tool_calls(rows: list[tuple[int, int, int, float, str]], root: int) -> list[dict]:
    """The shell tool calls running under the agent `root`: shells whose parent is not itself a shell in the
    tree. Each is {"pgid", "cpu", "pids"}: its process group (which includes orphans that were reparented to
    init but still hold the call's pipes), and the CPU and pids of the whole group plus the shell's subtree.
    Returns [] when something other than a shell tool call is running under the agent (an MCP server, a
    language server, ...): the watchdog then cannot tell a hung call from a quiet helper, and does not guess."""
    kids: dict[int, list[int]] = {}
    info = {r[0]: r for r in rows}
    for pid, ppid, *_ in rows:
        kids.setdefault(ppid, []).append(pid)
    below, stack = [], list(kids.get(root, []))
    while stack:
        pid = stack.pop()
        below.append(pid)
        stack.extend(kids.get(pid, []))
    top = [pid for pid in kids.get(root, []) if info[pid][4] in SHELLS]
    if not top or len(top) != len(kids.get(root, [])):
        return []
    calls = []
    for shell in top:
        members, stack = set(), [shell]
        while stack:
            pid = stack.pop()
            if pid not in members:
                members.add(pid)
                stack.extend(kids.get(pid, []))
        pgid = info[shell][2]
        members |= {r[0] for r in rows if r[2] == pgid and pgid not in (0, 1, info[root][2])}
        calls.append({"pgid": pgid, "pids": sorted(members),
                      "cpu": sum(info[p][3] for p in members if p in info)})
    return calls


def kill_tool_group(call: dict, root_pgid: int) -> list[int]:
    """Kill one hung tool call: its process group, then any member that was left in another group. Never the
    agent's own group. Returns the pids that were signalled."""
    pgid, hit = call["pgid"], []
    if pgid > 1 and pgid != root_pgid:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(pgid, sig)
                hit.append(pgid)
            except (ProcessLookupError, PermissionError):
                break
            time.sleep(0.5)
    for pid in call["pids"]:
        try:
            os.kill(pid, signal.SIGKILL)
            hit.append(pid)
        except (ProcessLookupError, PermissionError):
            pass
    return hit


class Watch:
    """Judges one running agent. `check()` is called on every poll and returns ("ACTIVE" | "SUSPECT" | "STUCK", reason)."""

    def __init__(self, pid: int, worktree: str | None, job_dir: Path, heal: dict, local: bool,
                 local_up: Callable[[], bool] | None = None, clock: Callable[[], float] = time.monotonic,
                 transcripts: Path | None = None):
        self.transcripts, self.tx = transcripts, transcript_stamp(transcripts)
        self.pid, self.worktree, self.job_dir = pid, worktree, job_dir
        self.heal, self.local, self.local_up, self.clock = heal, local, local_up, clock
        self.started = self.last_active = clock()
        self.cpu = tree_cpu(pid)
        self.fp = fingerprint(worktree, job_dir)
        self.suspect_since: float | None = None
        self.cpu0, self.fp0 = self.cpu, self.fp
        self.got_going = False  # becomes True once the run used real CPU or changed a file
        self.tool_kills = 0
        self.tool_cpu: dict[int, float] = {}  # pgid -> group CPU at the last look
        self.tool_idle_since: dict[int, float] = {}
        self.table = process_table

    def check(self) -> tuple[str, str]:
        now = self.clock()
        cpu, fp = tree_cpu(self.pid), fingerprint(self.worktree, self.job_dir)
        tx = transcript_stamp(self.transcripts)
        if cpu - self.cpu > CPU_EPSILON_S or fp != self.fp or tx != self.tx:
            self.last_active = now
            self.suspect_since = None
        self.cpu, self.fp, self.tx = cpu, fp, tx
        if cpu - self.cpu0 >= self.heal.get("launch_min_cpu_s", 0.3) or fp != self.fp0:
            self.got_going = True

        elapsed, idle = now - self.started, now - self.last_active
        grace = self.heal.get("launch_grace_s", 0)
        if grace and not self.got_going and elapsed >= grace:
            return "STUCK", (f"never got going: after {int(elapsed)}s the agent had used almost no CPU "
                             "and changed nothing (blocked at launch?)")
        if elapsed >= self.heal["max_run_s"]:
            return "STUCK", f"ran {int(elapsed)}s, over max_run_s={self.heal['max_run_s']}"
        hung = self.hung_tool_call(now, idle)
        if hung:
            return "TOOL_STUCK", hung
        limit = self.heal["local_stuck_after_s" if self.local else "stuck_after_s"]
        if idle < limit:
            return "ACTIVE", f"idle {int(idle)}s"
        if self.local and self.local_up is not None and not self.local_up():
            return "STUCK", f"no progress for {int(idle)}s and the LM Studio server is not answering"
        if self.suspect_since is None:
            self.suspect_since = now
            return "SUSPECT", f"no progress for {int(idle)}s, checking again"
        if now - self.suspect_since < self.heal["confirm_s"]:
            return "SUSPECT", f"no progress for {int(idle)}s, still checking"
        return "STUCK", (f"no progress for {int(idle)}s: no CPU in the agent's processes, "
                         "no change in the worktree, the job folder or the session transcript")

    def hung_tool_call(self, now: float, idle: float) -> str | None:
        """A reason string when a shell tool call has done nothing for `tool_stuck_after_s` while the whole
        agent was quiet, else None. Sets `self.hung` to the calls to kill."""
        after = self.heal.get("tool_stuck_after_s", 300)
        self.hung: list[dict] = []
        if not after or self.tool_kills >= self.heal.get("max_tool_kills", 2):
            return None
        try:
            rows = self.table()
        except OSError:
            return None
        calls = tool_calls(rows, self.pid)
        seen = set()
        for call in calls:
            g = call["pgid"]
            seen.add(g)
            if g in self.tool_cpu and abs(call["cpu"] - self.tool_cpu[g]) > CPU_EPSILON_S:
                self.tool_idle_since[g] = now
            self.tool_cpu[g] = call["cpu"]
            if now - self.tool_idle_since.setdefault(g, now - idle) >= after:
                self.hung.append(call)
        for g in list(self.tool_cpu):
            if g not in seen:
                self.tool_cpu.pop(g, None)
                self.tool_idle_since.pop(g, None)
        if not self.hung or idle < after:
            self.hung = []
            return None
        return (f"a tool call has been idle for {int(idle)}s with no CPU (process group "
                f"{', '.join(str(c['pgid']) for c in self.hung)}); killing the call, not the agent")

    def tool_killed(self) -> list[int]:
        """Kill the hung tool calls found by the last check and let the agent start its idle clock again."""
        root_pgid = self.root_pgid()
        hit = [p for call in self.hung for p in kill_tool_group(call, root_pgid)]
        self.tool_kills += 1
        self.last_active = self.clock()
        self.suspect_since = None
        self.tool_cpu.clear()
        self.tool_idle_since.clear()
        return hit

    def root_pgid(self) -> int:
        try:
            return os.getpgid(self.pid)
        except OSError:
            return self.pid


# Agents run in their own session, so killing the factory process (a SIGTERM from `timeout`, a closed terminal)
# does not stop them. Without these two guards they became orphans, and the next tick started a second agent
# for the same step. Every live agent is registered here; a SIGTERM/SIGINT handler stops them before the
# factory exits, and a pid file in the job folder makes the next step refuse while an earlier agent still runs.
_LIVE: set[int] = set()
_LIVE_LOCK = threading.Lock()


def _stop_live_agents() -> None:
    with _LIVE_LOCK:
        pids = list(_LIVE)
    for pid in pids:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(pid, sig)
            except ProcessLookupError:
                break
            time.sleep(1)


def install_exit_guard() -> None:
    """Stop every live agent when the factory is terminated. Call once, from the main thread."""
    def handler(signum, _frame):
        _stop_live_agents()
        raise SystemExit(128 + signum)
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, handler)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _claim_job(job_dir: Path) -> Path:
    """Refuse to start an agent while one from an earlier step still runs for this job."""
    pidfile = job_dir / ".agent.pid"
    if pidfile.exists():
        try:
            old = int(pidfile.read_text().strip())
        except ValueError:
            old = 0
        if old and _alive(old):
            raise FactoryError(f"an agent from an earlier step is still running for this job (pid {old}); "
                               "wait for it, or let the watchdog stop it")
    return pidfile


def _kill_group(proc: subprocess.Popen) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return
        try:
            proc.wait(timeout=5)
            return
        except subprocess.TimeoutExpired:
            continue


def run_watched(cmd: list[str], prompt: str, cwd, env: dict, log: Path, heal: dict, *,
                worktree: str | None, job_dir: Path, local: bool = False,
                local_up: Callable[[], bool] | None = None, stop_file: Path | None = None) -> tuple[int, str]:
    """Run an agent process and watch it. Returns (exit code, output) or raises Stuck after killing it.

    stop_file is the fail-fast marker: the hook creates it when the agent's check failed. The run is killed
    within a couple of seconds of it appearing, and the caller reads the marker to see why."""
    pidfile = _claim_job(job_dir)
    proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, start_new_session=True)
    with _LIVE_LOCK:
        _LIVE.add(proc.pid)
    job_dir.mkdir(parents=True, exist_ok=True)
    pidfile.write_text(str(proc.pid))
    result: dict[str, str] = {}

    def talk():
        result["out"], result["err"] = proc.communicate(prompt)

    reader = threading.Thread(target=talk, daemon=True)
    reader.start()
    watch = Watch(proc.pid, worktree, job_dir, heal, local, local_up, transcripts=transcript_dir(cwd))
    reason = ""
    snap_log = log.with_name(log.name + ".snapshot.txt")
    suspect_saved = False

    def save_snapshot(text: str) -> None:
        snap_log.parent.mkdir(parents=True, exist_ok=True)
        with open(snap_log, "a") as fh:
            fh.write(text)

    last_check = 0.0
    tool_kills: list[str] = []
    while reader.is_alive():
        reader.join(min(2.0, heal["poll_s"]) if stop_file else heal["poll_s"])
        if not reader.is_alive():
            break
        if stop_file is not None and stop_file.exists():
            _kill_group(proc)
            reader.join(10)
            break
        if stop_file is not None and time.monotonic() - last_check < heal["poll_s"]:
            continue
        last_check = time.monotonic()
        verdict, why = watch.check()
        if verdict == "TOOL_STUCK":
            save_snapshot(snapshot(proc.pid, f"tool call hung: {why}"))
            hit = watch.tool_killed()
            save_snapshot(f"\nkilled hung tool call {watch.tool_kills} of "
                          f"{heal.get('max_tool_kills', 2)}: signalled {hit}\n")
            tool_kills.append(why)
            continue
        if verdict == "SUSPECT" and not suspect_saved:
            suspect_saved = True
            save_snapshot(snapshot(proc.pid, f"suspect: {why}"))
        if verdict == "STUCK":
            save_snapshot(snapshot(proc.pid, f"stuck, about to kill: {why}"))
            _kill_group(proc)
            reader.join(10)
            reason = why
            break
    reader.join(10)
    with _LIVE_LOCK:
        _LIVE.discard(proc.pid)
    pidfile.unlink(missing_ok=True)
    stdout, stderr = result.get("out", ""), result.get("err", "")
    log.parent.mkdir(parents=True, exist_ok=True)
    head = f"$ {' '.join(cmd)}\n" + "".join(f"killed hung tool call: {t}\n" for t in tool_kills) + (f"killed by watchdog: {reason}\n" if reason else f"exit={proc.returncode}\n")
    log.write_text(f"{head}--- stdout ---\n{stdout}\n--- stderr ---\n{stderr}\n")
    if reason:
        raise Stuck(reason)
    return proc.returncode, stdout
