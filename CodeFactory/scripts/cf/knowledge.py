"""Platform knowledge the agents read: a dedicated, fast-forward-only clone of a knowledge repo.

The factory never reads a working copy that a person edits. `knowledge pull` keeps its own clone under the
project's state folder, fast-forwarding it to the configured branch, so a nightly job can refresh it.

Config (per project, in factory.config.json):
    "knowledge": {"enabled": true, "repo": "<git url>", "branch": "hermes/nightly", "subpath": "ios-reference"}
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from . import paths
from .util import FactoryError


def settings(cfg: dict) -> dict | None:
    """The knowledge block when it is enabled and complete, else None."""
    k = cfg.get("knowledge") or {}
    if not k.get("enabled") or not k.get("repo"):
        return None
    return {"repo": k["repo"], "branch": k.get("branch", "main"), "subpath": k.get("subpath", "")}


def clone_dir(cfg: dict) -> Path:
    name = settings(cfg)["repo"].rstrip("/").rsplit("/", 1)[-1].removesuffix(".git") if settings(cfg) else "knowledge"
    return paths.STATE / "knowledge" / name


def reference_dir(cfg: dict) -> Path | None:
    """The folder agents may read (the subpath inside the clone), or None when knowledge is off or not pulled yet."""
    s = settings(cfg)
    if s is None:
        return None
    d = clone_dir(cfg) / s["subpath"] if s["subpath"] else clone_dir(cfg)
    return d if d.is_dir() else None


def _git(args: list[str], cwd: Path | None = None) -> str:
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if r.returncode != 0:
        raise FactoryError(f"git {' '.join(args[:2])} failed: {(r.stderr or r.stdout).strip()[-300:]}")
    return r.stdout.strip()


def pull(cfg: dict) -> str:
    """Clone the knowledge repo on first use, then fast-forward it. Returns a one-line summary."""
    s = settings(cfg)
    if s is None:
        raise FactoryError("knowledge is not enabled: set knowledge.enabled and knowledge.repo in factory.config.json")
    d = clone_dir(cfg)
    if not (d / ".git").exists():
        d.parent.mkdir(parents=True, exist_ok=True)
        _git(["clone", "--single-branch", "--branch", s["branch"], s["repo"], str(d)])
        action = "cloned"
    else:
        _git(["fetch", "origin", s["branch"]], cwd=d)
        before = _git(["rev-parse", "HEAD"], cwd=d)
        try:
            _git(["merge", "--ff-only", f"origin/{s['branch']}"], cwd=d)
        except FactoryError as e:
            raise FactoryError(f"knowledge clone cannot fast-forward ({e}); delete {d} to re-clone") from None
        action = "up to date" if before == _git(["rev-parse", "HEAD"], cwd=d) else "updated"
    sha = _git(["rev-parse", "--short", "HEAD"], cwd=d)
    subject = _git(["log", "-1", "--format=%s"], cwd=d)
    return f"knowledge {action}: {s['branch']} at {sha} ({subject}) in {d}"


def note(cfg: dict) -> str:
    """One paragraph prepended to an agent's prompt, pointing it at the reference folder."""
    ref = reference_dir(cfg)
    if ref is None:
        return ""
    return (
        f"Platform reference (read-only, refreshed nightly): {ref}\n"
        f"Start with its README.md; it has a table of which note to read for each framework. "
        f"Read only the notes your task needs, and list the notes you read in your output.\n\n"
    )
