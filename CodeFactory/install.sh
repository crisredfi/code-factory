#!/usr/bin/env bash
# Onboard a project: install.sh <project-folder> [--stack S] [--dry-run] [--force] [--github-labels]
set -euo pipefail
exec python3 "$(cd "$(dirname "$0")" && pwd)/scripts/install.py" "$@"
