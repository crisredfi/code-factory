"""Every call to GitHub goes through here, through the gh CLI. Nothing else touches the network."""
from __future__ import annotations

import json
from pathlib import Path

from . import util

# The GitHub repo the factory works on (`github.repo` in the config, "owner/name"). Set once by the CLI.
# Issue numbers are only meaningful inside this repo, so every issue call passes it with -R. When it is
# empty, gh uses the repo of the current directory, which is the factory's own repo, not the target.
REPO = ""


def set_repo(cfg: dict) -> None:
    global REPO
    REPO = cfg["github"].get("repo", "") or ""


def _in_repo() -> list[str]:
    return ["-R", REPO] if REPO else []


def fetch_issues(cfg: dict) -> list[dict]:
    cmd = ["issue", "list", "--state", "open", "--label", cfg["github"]["queue_label"],
           "--limit", "200", "--json", "number,title,body,labels,url,author,comments", *_in_repo()]
    return json.loads(util.gh(*cmd))


def create_issue(cfg: dict, title: str, body: str, labels: list[str] | None = None) -> int:
    flags = [x for label in (labels or [cfg["github"]["queue_label"]]) for x in ("--label", label)]
    url = util.gh("issue", "create", "--title", title, "--body", body, *flags, *_in_repo()).strip()
    return int(url.rstrip("/").split("/")[-1])


def create_pr(cfg: dict, branch: str, base: str, title: str, body_file: Path, draft: bool = False) -> str:
    """Open a PR from the job's branch and return its URL. A draft shows the work on GitHub while reviews run;
    it cannot be merged until `mark_ready`. Without `draft`, the PR is ready for review at once."""
    flags = ["--draft"] if draft else []
    out = util.gh("pr", "create", *_in_repo(), "--base", base, "--head", branch,
                  "--title", title, "--body-file", str(body_file), *flags)
    return out.strip().splitlines()[-1]


def edit_pr_body(pr_url: str, body_file: Path) -> None:
    util.gh("pr", "edit", pr_url, "--body-file", str(body_file))


def mark_ready(pr_url: str) -> None:
    util.gh("pr", "ready", pr_url)


def pr_state(pr_url: str) -> str:
    return util.gh("pr", "view", pr_url, "--json", "state", "--jq", ".state").strip()


def merge_pr(pr_url: str, method: str) -> None:
    """Squash-merge the PR. gh merges on GitHub first and then deletes the local branch, which fails
    while a job worktree has it checked out. The merge already happened by then, so ask GitHub: a
    PR that is MERGED is a success, whatever the cleanup said."""
    try:
        util.gh("pr", "merge", pr_url, f"--{method}", "--delete-branch")
    except util.FactoryError:
        if pr_state(pr_url) != "MERGED":
            raise


MARKER = "<!-- factory -->"


def post_comment(kind: str, target, body: str) -> None:
    """Post a comment on an issue (target = number) or a PR (target = url). Body already has the marker."""
    if not body.startswith(MARKER):
        raise ValueError("factory comments must start with the marker")
    if kind == "issue":
        cmd = ["issue", "comment", str(target), "--body", body, *_in_repo()]
    elif kind == "pr":
        cmd = ["pr", "comment", str(target), "--body", body]
    else:
        raise ValueError(f"unknown comment target {kind}")
    util.gh(*cmd)


def close_pr(pr_url: str) -> None:
    util.gh("pr", "close", pr_url)


def merge_command(pr_url: str, method: str) -> list[str]:
    """The command a dry run prints, so a human can see what would run."""
    return ["gh", "pr", "merge", pr_url, f"--{method}", "--delete-branch"]
