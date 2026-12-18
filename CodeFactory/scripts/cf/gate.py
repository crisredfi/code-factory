"""Worktrees and the deterministic gate. The gate decides, not an agent."""
from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from . import config, state, util
from .util import FactoryError


# Scratch output that agents write while they work (command logs). It is never part of a change, so the gate
# ignores it even when the config's local_state_paths does not list it.
SCRATCH_PATTERNS = ["build-*.txt", "build-*.log", ".factory-logs/"]


def is_local_state(path: str, patterns: list[str]) -> bool:
    """True for files a tool writes into the checkout (agent memory, build output, Finder metadata, scratch logs).
    A pattern ending in "/" matches a folder anywhere in the path; any other pattern matches a file name
    (`*` and `?` work as wildcards)."""
    name = path.rsplit("/", 1)[-1]
    for p in [*patterns, *SCRATCH_PATTERNS]:
        if p.endswith("/"):
            if f"/{p}" in f"/{path}":
                return True
        elif fnmatch.fnmatchcase(name, p) or path == p:
            return True
    return False


def warnings_in(output: str) -> list[str]:
    """Advisory lines from the checks output (a `WARN:` line, or a `warning:` line in the verify summary).
    They are shown on the card and in checks.md; they never fail the gate."""
    out = []
    for line in output.splitlines():
        s = line.strip()
        if s.startswith("WARN:"):
            out.append(s[len("WARN:"):].strip())
        elif s.startswith("verify:") and "warning:" in s:
            out.append(s.split("warning:", 1)[1].strip())
    return out


# Test-runner summaries that report zero tests executed: XCTest / swift test, unittest, pytest, TAP.
ZERO_TESTS = re.compile(
    r"Executed 0 tests|Test run with 0 tests|\bRan 0 tests\b|\bno tests ran\b|\bcollected 0 items\b|^# tests 0$",
    re.IGNORECASE | re.MULTILINE)


def zero_tests_ran(output: str) -> bool:
    """True when the checks output shows a test runner that executed no tests. A green run like that proves
    nothing: the suite may be skipped, filtered out, or not registered. Silent skips are the common trap in
    fresh worktrees (missing fixtures, switches set in the environment)."""
    return bool(ZERO_TESTS.search(output))


FAILURE_LINE = re.compile(r"\berror\b|\bfail(ed|ure|ures|s)?\b|\bnot ok\b|\u2717|\u2718", re.IGNORECASE)
ZERO_FAILURES = re.compile(r"\b0 (failures?|errors?)\b", re.IGNORECASE)


def failure_signature(output: str, wt: str) -> list[str]:
    """The failing lines of a checks run: sorted, unique, with the checkout path replaced, so the same failure on
    two checkouts gives the same signature. Summaries such as `0 failures` are not failures."""
    lines = set()
    for line in output.splitlines():
        s = " ".join(line.replace(wt, "<wt>").split())
        if s and FAILURE_LINE.search(s) and not ZERO_FAILURES.search(s):
            lines.add(s)
    return sorted(lines)


def is_preexisting(base: dict, signature: list[str]) -> bool:
    """True only when the base failed with exactly this non-empty failure signature (conservative)."""
    return bool(not base["passed"] and signature and base["signature"] == signature)


def cwd_warning(output: str, wt: str) -> str | None:
    """The checks script may print `FACTORY_CHECKS_CWD=<path>`. When it does and the path is not the job's
    checkout, the checks ran against the wrong tree. No such line means nothing to compare."""
    m = re.search(r"^FACTORY_CHECKS_CWD=(.+)$", output, re.M)
    if m and os.path.realpath(m.group(1).strip()) != os.path.realpath(wt):
        return f"checks ran in {m.group(1).strip()}, not in the job's worktree {wt}"
    return None


def run_checks(cwd: Path, script: Path, base_branch: str, timeout: int) -> tuple[int | None, str]:
    """Run the checks script in `cwd`. Returns (exit code, output); the code is None on timeout."""
    env = {**os.environ, "FACTORY_BASE": base_branch, "FACTORY_WORKTREE": str(cwd), "FACTORY_CHECKS_CWD": str(cwd)}
    try:
        res = subprocess.run(["bash", str(script)], cwd=str(cwd), capture_output=True, text=True,
                             timeout=timeout, env=env)
        return res.returncode, res.stdout + res.stderr
    except subprocess.TimeoutExpired:
        return None, "checks timed out"


def _base_sha(repo: Path, base: str) -> str:
    remote = util.git(repo, "rev-parse", "--verify", "-q", f"refs/remotes/origin/{base}", check=False).strip()
    return util.git(repo, "rev-parse", f"origin/{base}" if remote else base).strip()


def run_on_base(repo: Path, base: str, checks_rel: str, timeout: int) -> dict:
    """Run the checks script in a clean temporary worktree of the base branch, then remove the worktree."""
    sha = _base_sha(repo, base)
    tmp = Path(tempfile.mkdtemp(prefix="factory-baseline-")) / "wt"
    util.git(repo, "worktree", "add", "--detach", str(tmp), sha)
    try:
        script = tmp / checks_rel
        if not script.exists():
            script = repo / checks_rel
        code, output = run_checks(tmp, script, base, timeout)
    finally:
        util.git(repo, "worktree", "remove", "--force", str(tmp), check=False)
    return {"sha": sha, "passed": code == 0, "code": code, "output": output,
            "signature": failure_signature(output, str(tmp))}


def baseline(repo: Path, base: str, checks_rel: str, cache: Path, timeout: int) -> dict:
    """The checks result on the base commit, cached in `cache` (the job's baseline.md) per base sha."""
    sha = _base_sha(repo, base)
    if cache.exists():
        try:
            data = json.loads(cache.read_text().split("```json\n", 1)[1].split("\n```", 1)[0])
            if data.get("sha") == sha:
                return data
        except (IndexError, ValueError):
            pass
    res = run_on_base(repo, base, checks_rel, timeout)
    data = {k: res[k] for k in ("sha", "passed", "code", "signature")}
    tail = "\n".join(res["output"].splitlines()[-40:])
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(f"BASELINE: {'PASS' if data['passed'] else 'FAIL'}\nBASE: {sha}\n\n```json\n"
                     f"{json.dumps(data)}\n```\n\n## Output (tail)\n```\n{tail}\n```\n")
    return data


def target(cfg: dict) -> Path:
    path = config.target_repo(cfg)
    if not path:
        raise FactoryError("set target_repo in factory.config.json first")
    return Path(path)


def worktree_path(st: dict, cfg: dict) -> Path:
    return target(cfg) / cfg["worktree_dir"] / st["job_id"]


def repoint_worktree(st: dict, cfg: dict) -> bool:
    """When worktree_dir changed (or the checkout was moved), point the job at its checkout in the configured folder.
    Does nothing when the saved path still exists or the configured one does not. Returns True when it changed."""
    saved = st.get("worktree")
    if not saved or Path(saved).exists():
        return False
    wt = worktree_path(st, cfg)
    if not wt.exists():
        return False
    st["worktree"] = str(wt)
    return True


AGENT_STATE_EXCLUDES = [".claude/ce-memory.db", ".claude/memory/", ".claude/ce-activity.jsonl",
                        ".claude/ce-evidence.json", ".factory-logs/", "DerivedData/"]


def exclude_agent_state(repo: Path) -> None:
    """Add the agent-state ignores to the repo's shared info/exclude (idempotent), so the dirty-tree check
    needs no per-file exceptions. Worktrees share the common dir's exclude file."""
    common = Path(util.git(repo, "rev-parse", "--git-common-dir").strip())
    if not common.is_absolute():
        common = repo / common
    f = common / "info" / "exclude"
    have = f.read_text().splitlines() if f.exists() else []
    missing = [p for p in AGENT_STATE_EXCLUDES if p not in have]
    if missing:
        f.parent.mkdir(parents=True, exist_ok=True)
        text = f.read_text() if f.exists() else ""
        f.write_text(text + ("" if not text or text.endswith("\n") else "\n") + "\n".join(missing) + "\n")


def ensure_worktree(st: dict, cfg: dict) -> Path:
    """Create (or reuse) the job's checkout on its own branch, from the base branch."""
    wt = worktree_path(st, cfg)
    if wt.exists():
        st["worktree"] = str(wt)
        return wt
    base = cfg["github"]["base_branch"]
    util.git(target(cfg), "fetch", "origin", base)
    wt.parent.mkdir(parents=True, exist_ok=True)
    repo = target(cfg)
    if util.git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{st['branch']}", check=False).strip():
        # A branch from an earlier run is left over (its worktree was removed). Keep it under another name,
        # so the new run starts from the base branch and no earlier work is lost.
        util.git(repo, "branch", "-m", st["branch"], f"{st['branch']}-old-{util.stamp()}")
    util.git(repo, "worktree", "add", "-b", st["branch"], str(wt), f"origin/{base}")
    exclude_agent_state(repo)
    st["worktree"] = str(wt)
    return wt


def restore_local_state(wt: Path, patterns: list[str]) -> list[str]:
    """Undo changes to TRACKED local-state files (plugin state a hook rewrites during the session, for example)
    with `git checkout HEAD -- <file>`. These are never the agent's work, and a finished, passing job was once
    failed with "the worktree has uncommitted changes" because of them. Untracked files are left to the dirty check,
    which already ignores local state. Returns the restored paths."""
    out = util.git(wt, "status", "--porcelain").splitlines()
    paths = [l[3:].strip().strip('"') for l in out
             if not l.startswith("??") and " -> " not in l and is_local_state(l[3:].strip().strip('"'), patterns)]
    if paths:
        util.git(wt, "checkout", "HEAD", "--", *paths)
    return paths


def dirty_advice(lines: list[str]) -> str:
    """The exact files and the commands that clear them, for the builder to act on."""
    files = [l[3:].strip().strip('"') for l in lines]
    untracked = [f for l, f in zip(lines, files) if l.startswith("??")]
    tracked = [f for l, f in zip(lines, files) if not l.startswith("??")]
    steps = []
    if tracked or untracked:
        steps.append("if they are part of the work: `git add " + " ".join(files[:8]) + "` then `git commit`")
    if tracked:
        steps.append("if they are not: `git checkout HEAD -- " + " ".join(tracked[:8]) + "`")
    if untracked:
        steps.append("untracked files you do not want: `rm " + " ".join(untracked[:8]) + "`")
    return "; ".join(steps)


def drop_local_state(wt: Path, base: str, patterns: list[str]) -> list[str]:
    """Take local tool state out of the job's branch with one new commit. The files stay on disk.

    The factory does this itself, because the local builder models did not do it when told to. It only
    commits when the staged change is exactly the removal of local-state paths, so no other work is swept in.
    Returns the paths it removed (empty when there were none). Raises FactoryError if it cannot do so safely.
    """
    git = util.git
    changed = git(wt, "diff", "--name-only", f"origin/{base}...HEAD").split()
    paths = [f for f in changed if is_local_state(f, patterns)]
    if not paths:
        return []
    if git(wt, "diff", "--cached", "--name-only").strip():
        raise FactoryError("cannot remove local tool state: the worktree already has staged changes")
    git(wt, "rm", "-r", "-q", "--cached", "--ignore-unmatch", "--", *paths)
    staged = git(wt, "diff", "--cached", "--name-only").split()
    if not staged or any(not is_local_state(f, patterns) for f in staged):
        git(wt, "reset", "-q")
        raise FactoryError(f"cannot remove local tool state safely; staged: {', '.join(staged) or 'nothing'}")
    git(wt, "commit", "-q", "-m", "Remove local tool state from the branch")
    return sorted(set(paths))


def unregistered_test_files(wt: Path, base: str, changed: list[str], rules: list[dict]) -> list[str]:
    """Test files the branch adds that the build never compiles.

    Some projects (Xcode with explicit file references) only build files listed in a project file, so a new test
    file that is not listed passes the gate while it never runs. Each rule is {"files": glob, "project": path}:
    every file the branch adds that matches the glob must appear by name in the project file.
    """
    import fnmatch
    out = []
    added = set(util.git(wt, "diff", "--name-only", "--diff-filter=A", f"origin/{base}...HEAD").split())
    for rule in rules:
        proj = wt / rule["project"]
        text = proj.read_text(errors="replace") if proj.exists() else ""
        for f in sorted(added):
            if fnmatch.fnmatch(f, rule["files"]) and Path(f).name not in text:
                out.append(f"{f} is a new test file that is not in {rule['project']}, so it is never built or run")
    return out


AC_LINE = re.compile(r"^- \[ \] \**(AC-\d+)\b", re.M)
VERDICT_LINE = re.compile(r"^-\s*\**(AC-\d+)\**:\s*(not met|met)\b", re.M | re.I)


def criteria_problems(spec: str, build: str) -> list[str]:
    """Every acceptance criterion in the spec needs a `met` verdict in the builder's build.md.

    A criterion that is left out, or marked `not met`, fails the gate here, before any check runs. Issue 602 went
    to review with criteria its builder had deferred, and review sent it back five times."""
    out = []
    verdicts = {m.group(1): m.group(2).lower() for m in VERDICT_LINE.finditer(build)}
    for ac in AC_LINE.findall(spec):
        verdict = verdicts.get(ac)
        if verdict is None:
            out.append(f"{ac} has no verdict in build.md: write `- {ac}: met` or `- {ac}: not met`")
        elif verdict == "not met":
            out.append(f"{ac} is not met in build.md: finish it, or the job cannot pass the gate")
    return out


RED_LINE = re.compile(r"^RED:\s*\S", re.M)
GREEN_LINE = re.compile(r"^GREEN:\s*\S", re.M)


def tdd_problems(plan: dict, reports: dict[str, str]) -> list[str]:
    """Test-first evidence. Every subtask that covers a criterion must record a RED line in its report: the failing
    test and its assertion. An implementation subtask also records a GREEN line. A test that was never seen to fail
    proves nothing, and neither does one that failed to compile (the hook refuses those runs as red).
    `reports` maps subtask id to the text of build/subtasks/<id>.md."""
    out = []
    for sub in plan.get("subtasks", []):
        if not sub.get("covers"):
            continue
        doc = reports.get(sub["id"], "")
        if not RED_LINE.search(doc):
            out.append(f"{sub['id']} has no RED line in build/subtasks/{sub['id']}.md: name the failing test and its "
                       "assertion, from a run that compiled")
        if sub.get("specialist") != "test-engineer" and not GREEN_LINE.search(doc):
            out.append(f"{sub['id']} has no GREEN line in build/subtasks/{sub['id']}.md: name the same test and its "
                       "passing result")
    return out


def _plan(job_id: str) -> dict:
    try:
        return json.loads(state.read_doc(job_id, "build/plan.json") or "{}")
    except ValueError:
        return {}


def extra_checks(changed: list[str], rules: list[dict]) -> list[dict]:
    """The rules whose `when` globs match a changed file. The base checks script runs for every branch; a rule adds
    a check that only some changes need (DooMail: the App target's tests, which the base script only compiles)."""
    return [r for r in rules if any(fnmatch.fnmatch(f, pat) for f in changed for pat in r.get("when", []))]


def run_extra_checks(wt: Path, rules: list[dict], timeout: int) -> tuple[list[str], str]:
    """Run each rule's command in the worktree. `{worktree}` in a command is replaced by the worktree path.
    Returns (problems, output); a failing or timed-out rule is a problem."""
    problems, output = [], ""
    for rule in rules:
        cmd = [a.replace("{worktree}", str(wt)) for a in rule["command"]]
        try:
            res = subprocess.run(cmd, cwd=str(wt), capture_output=True, text=True, timeout=timeout)
            output += f"\n== {rule['name']} (exit {res.returncode})\n" + res.stdout + res.stderr
            if res.returncode != 0:
                problems.append(f"{rule['name']} failed (exit {res.returncode})")
        except subprocess.TimeoutExpired:
            problems.append(f"{rule['name']} timed out")
    return problems, output


def run_gate(st: dict, cfg: dict) -> str:
    """Branch hygiene, protected paths, then the base checkout's checks script. Writes round-N/checks.md."""
    base = cfg["github"]["base_branch"]
    wt = Path(st["worktree"]) if st.get("worktree") else None
    if wt is None or not wt.exists():
        raise FactoryError("no worktree for this job")
    rd = state.round_dir(st)
    rd.mkdir(parents=True, exist_ok=True)
    problems: list[str] = []
    notes: list[str] = []
    git = util.git
    removed = []
    try:
        removed = drop_local_state(wt, base, cfg.get("local_state_paths", []))
    except FactoryError as e:
        problems.append(str(e))
    try:
        restored = restore_local_state(wt, cfg.get("local_state_paths", []))
        if restored:
            notes.append("restored tracked local tool state the session had rewritten: " + ", ".join(restored))
    except FactoryError as e:
        problems.append(str(e))
    head = git(wt, "rev-parse", "HEAD").strip()
    # Untracked local tool state (agent memory, Xcode workspace) is not uncommitted work: it is never committed.
    patterns = cfg.get("local_state_paths", [])
    dirty = [l for l in git(wt, "status", "--porcelain").splitlines()
             if not (l.startswith("?? ") and is_local_state(l[3:].strip(), patterns))]
    if dirty:
        problems.append("the worktree has uncommitted changes: " + "; ".join(l[3:] for l in dirty[:5])
                        + ". To clear them: " + dirty_advice(dirty[:5]))
    ahead = int(git(wt, "rev-list", "--count", f"origin/{base}..HEAD").strip() or 0)
    if ahead == 0:
        problems.append(f"{st['branch']} has no commits on top of origin/{base}")
    changed = git(wt, "diff", "--name-only", f"origin/{base}...HEAD").split()
    touched = [f for f in changed
               if any(f == p or f.startswith(p.rstrip("/") + "/") for p in cfg["protected_paths"])]
    if touched:
        problems.append("touches protected paths: " + ", ".join(touched))
    local_state = [f for f in changed if is_local_state(f, cfg.get("local_state_paths", []))]
    if local_state:
        problems.append("commits local tool state: " + ", ".join(local_state) + ". The factory removes "
                        "these before the gate. Do not run git rm yourself.")
    problems.extend(unregistered_test_files(wt, base, changed, cfg.get("test_registration", [])))
    problems.extend(criteria_problems(state.read_doc(st["job_id"], "spec.md"),
                                      state.read_doc(st["job_id"], "build.md")))
    plan = _plan(st["job_id"])
    reports = {sub["id"]: state.read_doc(st["job_id"], f"build/subtasks/{sub['id']}.md")
               for sub in plan.get("subtasks", [])}
    problems.extend(tdd_problems(plan, reports))
    checks = target(cfg) / cfg["checks_command"]
    output = ""
    timeout = cfg.get("checks_timeout_s", 1800)
    if not checks.exists():
        problems.append(f"checks script missing: {checks}")
    elif not problems:
        code, output = run_checks(wt, checks, base, timeout)
        if code is None:
            problems.append("checks timed out")
        elif code != 0:
            sig = failure_signature(output, str(wt))
            try:
                known = baseline(target(cfg), base, cfg["checks_command"],
                                 state.job_dir(st["job_id"]) / "baseline.md", timeout)
            except FactoryError:
                known = {"passed": True, "signature": []}
            if is_preexisting(known, sig):
                notes.append("pre-existing failure, not caused by this branch: the base commit "
                             f"{known['sha'][:10]} fails the checks the same way ({len(sig)} failing line(s))")
            else:
                problems.append(f"checks exited {code}")
        elif cfg.get("zero_tests_fails", True) and zero_tests_ran(output):
            problems.append("checks passed but ran zero tests: a green run with no tests proves nothing")
        wrong = cwd_warning(output, str(wt))
        if wrong:
            notes.append(wrong)
        if not problems:
            extra_problems, extra_output = run_extra_checks(
                wt, extra_checks(changed, cfg.get("extra_checks", [])), timeout)
            problems.extend(extra_problems)
            output += extra_output
    verdict = "FAIL" if problems else "PASS"
    (rd / "checks.log").write_text(output)
    tail = "\n".join(output.splitlines()[-60:])
    warns = warnings_in(output)
    summary = "".join(f"- {p}\n" for p in problems)
    summary += "".join(f"- warning: {w}\n" for w in warns)
    summary += "".join(f"- note: {n}\n" for n in notes)
    if removed:
        summary += f"- removed local tool state from the branch (kept on disk): {', '.join(removed)}\n"
    summary = summary or "- checks passed\n"
    (rd / "checks.md").write_text(f"GATE: {verdict}\nCOMMIT: {head}\n\n## Summary\n{summary}\n"
                                  f"## Output (tail)\n```\n{tail}\n```\n")
    return verdict
