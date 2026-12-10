#!/usr/bin/env python3
"""Claude Code hook (PostToolUse and PostToolUseFailure on Bash): stop the builder at the first red check.

The factory adds this hook to every agent it spawns (see agents.run_agent). It reads the hook JSON on stdin.
When a verification command (swift test, make lint, make verify, xcodebuild, swiftlint) failed, it writes
the failing command and its failing lines to the file named by CF_FAILFAST_FILE and answers
{"continue": false, "stopReason": ...}, which ends the agent run. The controller then parks the job in
NEEDS_HUMAN with that reason, so a human (or the operator) gives feedback and a fresh round starts.

A run is NOT stopped when its command names a log or label that contains "red" (for example
`> .factory-logs/s1-red.log`): test-first work must see a test fail once before it writes the fix.
Anything this script cannot parse is let through, so a bug here never blocks a healthy run.
"""
import json
import os
import re
import sys

VERIFY = re.compile(r"(?:^|[;&|(]\s*|&&\s*)(?:swift\s+(?:test|build)|make\s+(?:lint|verify|test|build)|xcodebuild|swiftlint)\b")
RED_OK = re.compile(r"(?:^|[-_./ ])red(?:[-_.\s]|$)", re.I)
EXIT_ECHO = re.compile(r"(?:^|\n)[^\n]*?\bexit(?:\s+code)?\s*[=:]\s*(\d+)", re.I)
FAIL_LINE = re.compile(r"(✘|error:|\bfailed\b|BUILD FAILED|\bTest run with \d+ tests? .*failed|Violation)", re.I)


LINT = re.compile(r"(?:^|[;&|(]\s*|&&\s*)(?:swiftlint|make\s+lint)\b")
LINT_FREE_TRIES = 1  # a failed lint run is fixed in the same run once; the next lint failure stops it


# The full verify belongs to the gate, which runs it once on the final commit. An agent that runs it too
# doubles the suite time for the same code, so it is refused before it starts.
FULL_VERIFY = re.compile(r"(?:^|[;&|(]\s*|&&\s*)(?:make\s+verify|(?:python3?\s+(?:-\w+\s+)*)?(?:\./)?tools/run-verify\.py)\b")
FULL_VERIFY_REASON = ("The full verify is run once by the factory gate, after your round. Do not run it. "
                      "Run only narrow checks: swift test --filter, xcodebuild -only-testing, swiftlint on the files you touched.")


def response_text(resp) -> str:
    if isinstance(resp, str):
        return resp
    if isinstance(resp, dict):
        return "\n".join(str(resp.get(k, "")) for k in ("stdout", "stderr", "output", "error") if resp.get(k))
    return json.dumps(resp) if resp is not None else ""


COMPILE_FAILED = re.compile(r"SwiftCompile|BUILD FAILED|Build failed|has no member|cannot find .* in scope|"
                            r"unresolved identifier", re.I)


def verdict(command: str, text: str, is_error: bool):
    """Return None when the run is fine or exempt, else a short failure report.

    A red run (its log or label contains "red") is exempt only when the test compiled and failed on an assertion.
    A red run that did not compile is a broken test, not a red test, and it stops the run like any failed check."""
    if not VERIFY.search(command):
        return None
    if RED_OK.search(command):
        if not COMPILE_FAILED.search(text):
            return None
        lines = [ln.strip()[:220] for ln in text.splitlines() if FAIL_LINE.search(ln)]
        return ("A red run must compile and fail on an assertion. This one did not compile, so it shows nothing about "
                "the behaviour. Stub the missing types or members first, then run the test red again.\n"
                + "\n".join(lines[:12]))
    codes = [int(c) for c in EXIT_ECHO.findall(text)]
    failed = is_error or any(c != 0 for c in codes)
    if not failed and not codes:
        # No exit code was echoed and the tool did not flag an error: fall back to the failure markers.
        failed = bool(re.search(r"✘ Test run|BUILD FAILED|\*\*\* \[\w+\] Error", text))
    if not failed:
        return None
    lines = [ln.strip()[:220] for ln in text.splitlines() if FAIL_LINE.search(ln)]
    return "\n".join(lines[:12]) or text.strip()[-600:] or "the command failed"


REDIRECT = re.compile(r">\s*([^\s;&|<>]+\.(?:log|txt))")


def log_lines(command: str, cwd: str) -> list[str]:
    """The builder sends test and lint output to a log file. Pull the failing lines from the last one named."""
    for name in reversed(REDIRECT.findall(command)):
        path = name if os.path.isabs(name) else os.path.join(cwd or ".", name)
        try:
            with open(path, errors="replace") as fh:
                lines = [ln.strip()[:220] for ln in fh if FAIL_LINE.search(ln)]
        except OSError:
            continue
        if lines:
            return lines[:12]
    return []


def main() -> int:
    try:
        data = json.load(sys.stdin)
    except Exception:
        return 0
    if data.get("tool_name") != "Bash":
        return 0
    cmd = str((data.get("tool_input") or {}).get("command", ""))
    if data.get("hook_event_name") == "PreToolUse":
        if FULL_VERIFY.search(cmd):
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                      "permissionDecisionReason": FULL_VERIFY_REASON}}))
        return 0
    resp = data.get("tool_response")
    is_error = data.get("hook_event_name") == "PostToolUseFailure" or bool(isinstance(resp, dict) and resp.get("is_error"))
    report = verdict(cmd, response_text(resp) + "\n" + str(data.get("error", "")), is_error)
    strikes = (os.environ.get("CF_FAILFAST_FILE") or "") + ".lint"
    if LINT.search(cmd) and not RED_OK.search(cmd) and os.environ.get("CF_FAILFAST_FILE"):
        # Lint errors are cheap to fix (a newline, a file length). Let the builder fix them once before the
        # run is stopped; a lint run that passes clears the count.
        if report is None:
            if os.path.exists(strikes):
                os.remove(strikes)
        else:
            n = int(open(strikes).read() or 0) if os.path.exists(strikes) else 0
            if n < LINT_FREE_TRIES:
                with open(strikes, "w") as fh:
                    fh.write(str(n + 1))
                return 0
    if report is None:
        return 0
    extra = log_lines(cmd, str(data.get("cwd") or ""))
    if extra:
        report = "\n".join(extra)
    target = os.environ.get("CF_FAILFAST_FILE")
    if target:
        with open(target, "w") as fh:
            json.dump({"command": cmd[:400], "report": report}, fh)
    print(json.dumps({"continue": False,
                      "stopReason": f"fail-fast: a check failed, so the run is stopped: {cmd[:120]}"}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
