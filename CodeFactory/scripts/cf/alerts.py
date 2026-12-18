"""Tell the human when a job parks or the factory goes idle with work left, so nothing sits unnoticed for hours.

Every alert is one line in `<state>/alerts.log`. On macOS it is also a notification (`osascript`). Both are on by
default and configurable:

  "alerts": {"enabled": true, "macos": true}

No notification is sent in CI (the `CI` variable is set), off macOS, or when `CODEFACTORY_NO_NOTIFY` is set; the
log line is still written. An alert never raises: a failing notification must not stop the factory.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from . import paths, state, util

PARK_STATES = {"NEEDS_HUMAN", "SPLIT_REVIEW", "MERGE_PENDING", "FAILED"}
HEADLINE = {
    "NEEDS_HUMAN": "needs a human",
    "SPLIT_REVIEW": "needs a split decision",
    "MERGE_PENDING": "is ready to merge",
    "FAILED": "failed",
}
REFUSAL = re.compile(r"refus|requires? approval|not allowed|permission|denied|not permitted|blocked by the session",
                     re.IGNORECASE)
_TICKS = re.compile(r"`([^`\n]{2,120})`")
_CMD_START = re.compile(r"^(?:[\w./~-]+(?:/[\w./-]+)*)(?:\s|$)")


def config_of(cfg: dict | None) -> dict:
    return {"enabled": True, "macos": True, **((cfg or {}).get("alerts") or {})}


def log_path() -> Path:
    return paths.INDEX.parent.parent / "alerts.log"


def refused_commands(text: str) -> list[str]:
    """Commands an agent says the permission gate refused: backticked shell commands in a sentence that talks about
    refusal, approval or permission. `Bash(...)` rule names and plain words are not commands."""
    found: list[str] = []
    for line in re.split(r"(?<=[.;:])\s+|\n", text):
        if not REFUSAL.search(line):
            continue
        for m in _TICKS.finditer(line):
            cmd = m.group(1).strip()
            if cmd.startswith("Bash(") or not _CMD_START.match(cmd) or not re.search(r"[\s/.]", cmd) or cmd in found:
                continue
            found.append(cmd)
    return found


def allowlist_entry(cmd: str) -> str:
    """The --allowedTools entry that permits a command: its program (and subcommand for git/gh/xcrun-style tools)."""
    words = cmd.replace("&&", " ").split()
    while words and "=" in words[0] and not words[0].startswith("-"):
        words.pop(0)  # leading VAR=value assignments
    if words and words[0] in {"bash", "sh", "zsh"} and len(words) > 1:
        words = words[:2]  # `bash factory/test.sh`: the script is what is run
    elif words and words[0] in {"git", "gh", "xcrun", "swift", "xcodebuild"} and len(words) > 1 and not words[1].startswith("-"):
        words = words[:2] if words[0] != "xcodebuild" else words[:1]
    else:
        words = words[:1]
    return f"Bash({' '.join(words)}:*)"


def describe(st: dict, to: str, note: str) -> tuple[str, str]:
    """(title, body) for a job that just parked in `to`."""
    job = st["job_id"]
    title = f"Factory: {job} {HEADLINE[to]}"
    body = f"{st.get('title', '')}: {note}".strip(": ")
    if to == "NEEDS_HUMAN":
        blocked = util.section(state.read_doc(job, "build.md"), "Blocked") or note
        cmds = refused_commands(blocked + "\n" + note) if REFUSAL.search(note + blocked) else []
        if cmds:
            entries = ", ".join(f"`{allowlist_entry(c)}`" for c in cmds)
            body = (f"{job}: the agent was refused `{'`, `'.join(cmds)}`. Add {entries} to runner.extra_args "
                    f"(after --allowedTools) in factory.config.json, then send `factory feedback {job}`.")
    elif to == "MERGE_PENDING":
        body += f". Run `factory merge {job}` when you are ready."
    return title, body


def notify_macos(title: str, body: str) -> bool:
    def esc(s: str) -> str:
        return s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")
    script = f'display notification "{esc(body)[:240]}" with title "{esc(title)}"'
    try:
        subprocess.run(["osascript", "-e", script], capture_output=True, timeout=10, check=True)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def can_notify() -> bool:
    return (sys.platform == "darwin" and not os.environ.get("CI") and not os.environ.get("CODEFACTORY_NO_NOTIFY")
            and shutil.which("osascript") is not None)


def alert(cfg: dict | None, title: str, body: str) -> None:
    """Write the alert line and, when allowed, show the macOS notification. Never raises."""
    try:
        conf = config_of(cfg)
        if not conf["enabled"]:
            return
        p = log_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a") as f:
            f.write(f"{util.now()} {title} | {body}\n")
        if conf["macos"] and can_notify():
            notify_macos(title, body)
    except Exception:
        pass


def parked(st: dict, frm: str, to: str, note: str) -> None:
    """Called from state.set_state on every move: alert when a job lands in a state that needs a person."""
    if to not in PARK_STATES or to == frm:
        return
    from . import config
    try:
        cfg = config.load()
    except Exception:
        cfg = None
    title, body = describe(st, to, note)
    alert(cfg, title, body)


def idle(cfg: dict, left: list[str]) -> None:
    """The factory has nothing it can do and `left` still needs a person. Alerts once per distinct set of leftovers."""
    marker = log_path().with_name("alerts.idle")
    signature = "\n".join(sorted(left))
    if marker.exists() and marker.read_text() == signature:
        return
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(signature)
    if left:
        alert(cfg, f"Factory idle: {len(left)} job(s) need you", "; ".join(left)[:400])
