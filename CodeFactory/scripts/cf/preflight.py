"""Doctor preflight: can the headless builder actually run the project's own commands?

A job once sat 8.5 hours in NEEDS_HUMAN because `runner.extra_args --allowedTools` did not include the project's
mandated test entry point (`factory/test.sh`) nor `git merge`; the builder wrote STATUS: BLOCKED and nothing noticed.
These checks read the allowlist the way Claude Code does (`Bash(prefix:*)`, `Bash(exact)`, `Bash`) and fail `doctor`
before a job starts, naming the entry to add.
"""
from __future__ import annotations

import re
from pathlib import Path

# Commands every build needs: the merge of the base branch into the job's branch, and bringing it up to date.
REQUIRED_GIT = ["git merge origin/main", "git fetch origin", "git pull"]
_TEST_CMD = re.compile(r"`((?:bash |sh )?[\w./-]*test[\w-]*\.sh)(?: [^`]*)?`")
DOC_FILES = ["CLAUDE.md", "AGENTS.md"]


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





def tool_lists(extra_args: list[str]) -> tuple[list[str], list[str]]:
    """(allowed, disallowed) tool rules from the runner arguments. Values may be separate arguments or comma/space joined."""
    out = {"--allowedTools": [], "--disallowedTools": [], "--allowed-tools": [], "--disallowed-tools": []}
    current = None
    for a in extra_args:
        if a in out:
            current = a
        elif a.startswith("--"):
            current = None
        elif current:
            out[current].append(a)
    allowed = out["--allowedTools"] + out["--allowed-tools"]
    denied = out["--disallowedTools"] + out["--disallowed-tools"]
    return allowed, denied


def rule_matches(rule: str, command: str) -> bool:
    """Does one `Bash(...)` rule cover this shell command?"""
    rule = rule.strip()
    if rule == "Bash":
        return True
    m = re.fullmatch(r"Bash\((.*)\)", rule)
    if not m:
        return False
    body = m.group(1).strip()
    if body in {"*", ":*"}:
        return True
    if body.endswith(":*"):
        prefix = body[:-2].strip()
        return command == prefix or command.startswith(prefix + " ")
    if body.endswith("*"):
        return command.startswith(body[:-1])
    return command == body


def permitted(extra_args: list[str], command: str) -> bool:
    allowed, denied = tool_lists(extra_args)
    if any(rule_matches(r, command) for r in denied):
        return False
    return any(rule_matches(r, command) for r in allowed)


def mandated_test_command(cfg: dict, project: Path | None) -> tuple[str | None, str]:
    """The project's test entry point and where it came from: `test_command` in the config, else the first
    `.../test.sh` command named in CLAUDE.md or AGENTS.md, else an executable factory/test.sh. (None, "") if none."""
    if cfg.get("test_command"):
        return cfg["test_command"], "test_command in factory.config.json"
    if project is None:
        return None, ""
    for name in DOC_FILES:
        f = project / name
        if f.exists():
            m = _TEST_CMD.search(f.read_text(errors="replace"))
            if m:
                return m.group(1), name
    if (project / "factory" / "test.sh").exists():
        return "factory/test.sh", "factory/test.sh exists"
    return None, ""


def problems(cfg: dict, project: Path | None) -> list[tuple[str, bool, str]]:
    """(label, ok, detail) for each preflight check."""
    args = cfg.get("runner", {}).get("extra_args", [])
    rows = []
    test, source = mandated_test_command(cfg, project)
    if test:
        forms = [test, test + " -only-testing:Suite"]
        if not test.startswith(("bash ", "sh ")):
            forms.append("bash " + test)
        missing = [f for f in forms if not permitted(args, f)]
        entries = sorted({allowlist_entry(f) for f in missing})
        rows.append((f"runner allowlist permits the test command `{test}` (from {source})", not missing,
                     "" if not missing else "the builder would be refused; add to runner.extra_args after "
                     f"--allowedTools: {', '.join(entries)}"))
    else:
        rows.append(("test command known (set `test_command` in factory.config.json)", False,
                     "no test_command in the config and none found in CLAUDE.md, AGENTS.md or factory/test.sh"))
    for cmd in REQUIRED_GIT:
        ok = permitted(args, cmd)
        rows.append((f"runner allowlist permits `{cmd}`", ok, "" if ok else f"add {allowlist_entry(cmd)}"))
    return rows
