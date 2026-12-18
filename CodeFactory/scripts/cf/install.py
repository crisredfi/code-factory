"""Onboard a project to the CodeFactory.

    python3 CodeFactory/scripts/install.py <project> [--stack S] [--dry-run] [--force] [--github-labels]

It detects the project's stack from its files (Xcode iOS or macOS, Swift package, Android, Node, Python, Go,
Rust) and generates, in the project:

  factory/factory.config.json   the project's settings, filled from the stack and the git remote (commit it)
  factory/checks.sh             the gate, from templates/checks for that stack only (commit it)
  factory/bin/factory           runs this project's controller from anywhere (commit it)
  factory/README.md             what the folder is and how to use it (commit it)
  factory/.gitignore            keeps factory/.state/ (queues, jobs, locks) out of git

It appends .worktrees/ to the project's .gitignore, and links the factory's agents and the code-factory skill
into the project's .claude/ folder (absolute links, not for committing). Existing factory/ files are kept unless
--force is given; the bin/factory wrapper is always regenerated because it is derived.
"""
from __future__ import annotations

import json
import re
import shlex
import stat
import subprocess
import sys
from pathlib import Path

from . import config

FACTORY_HOME = Path(__file__).resolve().parents[2]  # CodeFactory/
TEMPLATES = FACTORY_HOME / "templates"

# Per stack: which checks template, the folders a build writes (never part of a change), the lint config the
# builder must not touch, and the command-line tools the agents may run.
STACKS: dict[str, dict] = {
    "ios": {"checks": "ios.sh", "local": [".build/", "DerivedData/", ".swiftpm/", "xcuserdata/"],
            "protected": [".swiftlint.yml"], "tools": ["xcodebuild", "xcrun", "swiftlint", "swift"]},
    "macos": {"checks": "macos.sh", "local": [".build/", "DerivedData/", ".swiftpm/", "xcuserdata/"],
              "protected": [".swiftlint.yml"], "tools": ["xcodebuild", "xcrun", "swiftlint", "swift"]},
    "swift": {"checks": "swift.sh", "local": [".build/", ".swiftpm/"],
              "protected": [".swiftlint.yml"], "tools": ["swift", "swiftlint"]},
    "android": {"checks": "android.sh", "local": [".gradle/", ".idea/", "build/", "local.properties"],
                "protected": [], "tools": ["./gradlew"]},
    "node": {"checks": "node.sh", "local": ["node_modules/"], "protected": [], "tools": ["npm", "npx", "node"]},
    "python": {"checks": "python.sh", "local": ["__pycache__/", ".pytest_cache/", ".venv/", ".mypy_cache/", ".ruff_cache/"],
               "protected": [], "tools": ["python3", "pytest", "ruff", "mypy"]},
    "go": {"checks": "go.sh", "local": [], "protected": [], "tools": ["go"]},
    "rust": {"checks": "rust.sh", "local": ["target/"], "protected": [], "tools": ["cargo"]},
    "generic": {"checks": "generic.sh", "local": [], "protected": [], "tools": []},
}


class InstallError(Exception):
    pass


def git(root: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    return done.stdout.strip() if done.returncode == 0 else ""


def apple_platform(xcodeproj: Path) -> str:
    text = (xcodeproj / "project.pbxproj").read_text(errors="replace") if (xcodeproj / "project.pbxproj").exists() else ""
    if "iphoneos" in text or "iphonesimulator" in text:
        return "ios"
    if "macosx" in text:
        return "macos"
    return "ios"


def detect(root: Path) -> tuple[str, dict]:
    """The stack and the facts its checks need. The first match wins; --stack overrides it."""
    top = {p.name for p in root.iterdir()}
    projects = sorted(root.glob("*.xcodeproj"))
    if projects:
        proj = projects[0]
        stack = apple_platform(proj)
        return stack, apple_facts(root, proj)
    if "Package.swift" in top:
        return "swift", {}
    if "gradlew" in top and ({"settings.gradle", "settings.gradle.kts"} & top):
        return "android", {}
    if "package.json" in top:
        return "node", {}
    if top & {"pyproject.toml", "setup.py", "setup.cfg", "requirements.txt"}:
        return "python", {}
    if "go.mod" in top:
        return "go", {}
    if "Cargo.toml" in top:
        return "rust", {}
    return "generic", {}


def apple_facts(root: Path, proj: Path) -> dict:
    facts: dict = {"project": proj.name}
    schemes = sorted(p.stem for p in (proj / "xcshareddata" / "xcschemes").glob("*.xcscheme"))
    # The scheme named after the project wins; otherwise the first shared scheme; Xcode's default name last.
    facts["scheme"] = proj.stem if (proj.stem in schemes or not schemes) else schemes[0]
    pbx = proj / "project.pbxproj"
    text = pbx.read_text(errors="replace") if pbx.exists() else ""
    # Xcode 16+ synchronized folders are built without a file list; only explicit references need registering.
    if "PBXFileSystemSynchronizedRootGroup" in text:
        facts["test_registration"] = []
    else:
        tests = [d.name for d in sorted(root.iterdir())
                 if d.is_dir() and d.name.endswith("Tests") and not d.name.endswith("UITests")
                 and any(d.glob("*.swift"))]
        facts["test_registration"] = [{"files": f"{d}/*.swift", "project": f"{proj.name}/project.pbxproj"}
                                      for d in tests]
    return facts


def github_repo(url: str) -> str:
    m = re.search(r"github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?/?$", url)
    return m.group(1) if m else ""


def has_branch(root: Path, name: str) -> bool:
    return bool(git(root, "show-ref", "--verify", f"refs/heads/{name}")
                or git(root, "show-ref", "--verify", f"refs/remotes/origin/{name}"))


def base_branch(root: Path) -> str:
    """The branch PRs target. `develop` wins when the project has one (a common git-flow convention); otherwise the
    remote's HEAD, then main or master. origin/HEAD alone is not trusted: in a clone it is whatever is checked out."""
    if has_branch(root, "develop"):
        return "develop"
    head = git(root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if head.startswith("origin/"):
        return head.split("/", 1)[1]
    for name in ["main", "master"]:
        if has_branch(root, name):
            return name
    return git(root, "rev-parse", "--abbrev-ref", "HEAD") or "main"


# `xcrun` can create and delete simulators, so only its read-only forms are allowed.
READ_ONLY_TOOLS = {"xcrun": ["Bash(xcrun simctl list:*)", "Bash(xcrun --find:*)"]}


def with_tools(extra_args: list[str], tools: list[str]) -> list[str]:
    allowed = [a for t in tools for a in READ_ONLY_TOOLS.get(t, [f"Bash({t}:*)"])]
    cut = extra_args.index("--disallowedTools")
    return extra_args[:cut] + allowed + extra_args[cut:]


def build_config(root: Path, stack: str, facts: dict) -> dict:
    cfg = json.loads((TEMPLATES / "project-config.json").read_text())
    info = STACKS[stack]
    cfg["stack"] = stack
    cfg["max_parallel_subtasks"] = config.default_parallel_subtasks(cfg)
    cfg["github"]["repo"] = github_repo(git(root, "remote", "get-url", "origin"))
    cfg["github"]["base_branch"] = base_branch(root)
    cfg["local_state_paths"] = [".claude/", ".DS_Store", *info["local"]]
    cfg["protected_paths"] = cfg["protected_paths"] + info["protected"]
    cfg["test_registration"] = facts.get("test_registration", [])
    cfg["runner"]["extra_args"] = with_tools(cfg["runner"]["extra_args"], info["tools"])
    # The project's own test entry point (named in CLAUDE.md/AGENTS.md, or factory/test.sh) must be runnable by the
    # headless builder, or the first job parks in NEEDS_HUMAN. doctor checks the same thing.
    from . import preflight
    test, _ = preflight.mandated_test_command({}, root)
    if test:
        cfg["test_command"] = test
        args = cfg["runner"]["extra_args"]
        cut = args.index("--disallowedTools")
        add = [r for r in (f"Bash({test}:*)", f"Bash(bash {test}:*)") if r not in args]
        cfg["runner"]["extra_args"] = args[:cut] + add + args[cut:]
    return cfg


def render_checks(stack: str, facts: dict) -> str:
    text = (TEMPLATES / "checks" / STACKS[stack]["checks"]).read_text()
    values = {
        "__SCHEME__": facts.get("scheme", ""),
        "__PROJECT__": facts.get("project", ""),
    }
    for key, value in values.items():
        text = text.replace(key, value)
    return text


def render_wrapper() -> str:
    entry = FACTORY_HOME / "scripts" / "factory.py"
    return ('#!/usr/bin/env bash\n'
            '# This project\'s CodeFactory controller. Generated by CodeFactory/scripts/install.py; run it from anywhere.\n'
            'set -euo pipefail\n'
            'export CODEFACTORY_PROJECT="$(cd "$(dirname "$0")/../.." && pwd)"\n'
            f'exec python3 "{entry}" "$@"\n')


def render_readme(stack: str) -> str:
    return f"""# Factory

This folder connects this project to the CodeFactory ({FACTORY_HOME}). Stack: **{stack}**.

- `factory.config.json`: this project's settings. Commit it.
- `checks.sh`: the gate. Every change the factory builds must pass it. Commit it.
- `bin/factory`: runs the controller for this project, from any folder. Commit it.
- `.state/`: queue, jobs, board and locks. Local to this machine; git-ignored.

Start with:

    factory/bin/factory doctor
    factory/bin/factory sync
    factory/bin/factory status

Issues labelled `factory` in the GitHub repo named in `github.repo` are the queue.
"""


def plan(root: Path, stack: str, facts: dict, force: bool) -> dict[Path, tuple[str, str, bool]]:
    """Each generated file: path -> (content, action, executable). The action says what will happen."""
    out: dict[Path, tuple[str, str, bool]] = {}
    fdir = root / "factory"

    def put(path: Path, content: str, executable: bool = False, always: bool = False):
        if path.exists() and not always and not force:
            action = "keep"
        elif path.exists():
            action = "update"
        else:
            action = "create"
        out[path] = (content, action, executable)

    put(fdir / "factory.config.json", json.dumps(build_config(root, stack, facts), indent=2) + "\n")
    put(fdir / "checks.sh", render_checks(stack, facts), executable=True)
    put(fdir / "bin" / "factory", render_wrapper(), executable=True, always=True)
    put(fdir / "README.md", render_readme(stack))
    put(fdir / ".gitignore", ".state/\n")
    return out


def link_into_claude(root: Path, dry_run: bool) -> list[str]:
    """Link the factory's skill and agents into the project's .claude folder. Never replaces a file that is there."""
    lines = []
    links = [(root / ".claude" / "skills" / "code-factory", FACTORY_HOME / "skills" / "code-factory")]
    links += [(root / ".claude" / "agents" / f.name, f) for f in sorted((FACTORY_HOME / "agents").glob("*.md"))]
    for link, target in links:
        if link.is_symlink() and link.resolve() == target.resolve():
            lines.append(f"  keep   {link.relative_to(root)} -> {target}")
            continue
        if link.exists() or link.is_symlink():
            lines.append(f"  skip   {link.relative_to(root)} exists and is not this factory's link")
            continue
        lines.append(f"  link   {link.relative_to(root)} -> {target}")
        if not dry_run:
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(target)
    return lines


def ensure_worktrees_ignored(root: Path, dry_run: bool) -> str:
    gi = root / ".gitignore"
    lines = gi.read_text().splitlines() if gi.exists() else []
    if ".worktrees/" in lines:
        return "  keep   .gitignore already ignores .worktrees/"
    if not dry_run:
        text = gi.read_text() if gi.exists() else ""
        gi.write_text(text + ("" if not text or text.endswith("\n") else "\n") + ".worktrees/\n")
    return "  update .gitignore: added .worktrees/"


def label_commands(repo: str) -> list[list[str]]:
    """The gh commands that create the queue label and the priority labels. Argument lists, never a shell string."""
    labels = [("factory", "0E8A16", "Queued for the CodeFactory")]
    labels += [(f"priority:{p}", c, f"CodeFactory priority {p}") for p, c in
               [("P0", "B60205"), ("P1", "D93F0B"), ("P2", "FBCA04"), ("P3", "C2E0C6")]]
    return [["gh", "label", "create", name, "--repo", repo, "--color", color, "--description", desc, "--force"]
            for name, color, desc in labels]


def install(project: str, stack: str | None = None, dry_run: bool = False, force: bool = False,
            github_labels: bool = False) -> str:
    root = Path(project).expanduser().resolve()
    if not root.is_dir():
        raise InstallError(f"not a folder: {root}")
    if git(root, "rev-parse", "--is-inside-work-tree") != "true":
        raise InstallError(f"{root} is not a git repository. The factory needs one with an origin remote.")
    detected, facts = detect(root)
    stack = stack or detected
    if stack not in STACKS:
        raise InstallError(f"unknown stack {stack!r}; one of: {', '.join(STACKS)}")
    files = plan(root, stack, facts, force)
    cfg = json.loads(files[root / "factory" / "factory.config.json"][0])

    lines = [f"project: {root}",
             f"stack:   {stack}" + ("" if stack == detected else f"  (detected {detected})"),
             f"repo:    {cfg['github']['repo'] or 'no GitHub origin found: set github.repo'}",
             f"base:    {cfg['github']['base_branch']}",
             "files:"]
    for path, (_, action, _) in files.items():
        lines.append(f"  {action:<6} {path.relative_to(root)}")
    lines.extend(link_into_claude(root, dry_run))
    lines.append(ensure_worktrees_ignored(root, dry_run))

    if not dry_run:
        for path, (content, action, executable) in files.items():
            if action == "keep":
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
            if executable:
                path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        (root / "factory" / ".state").mkdir(exist_ok=True)

    if github_labels and cfg["github"]["repo"]:
        for argv in label_commands(cfg["github"]["repo"]):
            lines.append("  label  " + shlex.join(argv))
            if not dry_run:
                subprocess.run(argv, check=False)
    elif github_labels:
        lines.append("  label  skipped: no GitHub repo to label")
    lines += ["", "next:",
              "  1. read factory/factory.config.json and factory/checks.sh; adjust what the project needs",
              "  2. commit factory/ and .gitignore to the base branch (the gate rejects changes to them)",
              "  3. factory/bin/factory doctor",
              "  4. create the GitHub labels, if you did not pass --github-labels: " +
              (shlex.join(label_commands(cfg["github"]["repo"])[0]) if cfg["github"]["repo"] else "set github.repo first")]
    if dry_run:
        lines.insert(0, "dry run: nothing was written")
    return "\n".join(lines)
