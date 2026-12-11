#!/usr/bin/env python3
"""Onboard a project to the CodeFactory. See cf/install.py for what it generates.

    python3 CodeFactory/scripts/install.py <project> [--stack S] [--dry-run] [--force] [--github-labels]
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from cf.install import STACKS, InstallError, install  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Generate a project's factory/ folder and link the factory into it.")
    p.add_argument("project", help="the project's root folder (a git repository)")
    p.add_argument("--stack", choices=sorted(STACKS), help="override the detected stack")
    p.add_argument("--dry-run", action="store_true", help="show what would be written; write nothing")
    p.add_argument("--force", action="store_true", help="regenerate factory/ files that already exist")
    p.add_argument("--github-labels", action="store_true", help="create the factory and priority labels with gh")
    args = p.parse_args(argv)
    try:
        print(install(args.project, args.stack, args.dry_run, args.force, args.github_labels))
    except InstallError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
