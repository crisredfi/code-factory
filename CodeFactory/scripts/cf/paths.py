"""Where things live.

The factory's code (agents, templates, dashboard, controller) is generic and stays in CodeFactory/.
Each project that uses the factory has its own factory/ folder, made by scripts/install.py:

  <project>/factory/factory.config.json   the project's settings (committed)
  <project>/factory/checks.sh            the gate for this project's stack (committed)
  <project>/factory/bin/factory          runs this project's controller (committed)
  <project>/factory/.state/              queue, jobs, board, locks (not committed)

The project is taken from $CODEFACTORY_PROJECT, or else found by walking up from the working directory to the
first folder that has factory/factory.config.json. With no project found, the factory runs in legacy mode
from CodeFactory/ itself (its own factory.config.json and state), as it did before projects had their own folder.

Tests point these at a temporary copy; nothing else hard-codes a path.
"""
import os
from pathlib import Path


def _find_project() -> Path | None:
    env = os.environ.get("CODEFACTORY_PROJECT")
    if env:
        return Path(env).expanduser().resolve()
    here = Path.cwd().resolve()
    for folder in [here, *here.parents]:
        if (folder / "factory" / "factory.config.json").exists():
            return folder
    return None


FACTORY_HOME = Path(__file__).resolve().parents[2]  # CodeFactory/: the generic code
PROJECT = _find_project()  # the project root, or None in legacy mode

if PROJECT is not None:
    os.environ["CODEFACTORY_PROJECT"] = str(PROJECT)  # child processes (agents, dashboard) inherit the project
    CONFIG_DIR = PROJECT / "factory"
    STATE = CONFIG_DIR / ".state"
else:
    CONFIG_DIR = FACTORY_HOME
    STATE = FACTORY_HOME

CONFIG = CONFIG_DIR / "factory.config.json"
INDEX = STATE / "queue" / "queue.json"
PROFILE = STATE / "queue" / "run-profile.json"  # the models chosen for the current run
LMSTUDIO_LOCK = STATE / "queue" / "lmstudio.lock"  # one local model is loaded at a time
JOBS = STATE / "jobs"
ARCHIVE = STATE / "archive"  # pruned jobs are moved here, never deleted
BOARD = STATE / "BOARD.md"

ROOT = FACTORY_HOME
AGENTS = FACTORY_HOME / "agents"
DASHBOARD = FACTORY_HOME / "dashboard" / "index.html"
TEMPLATES = FACTORY_HOME / "templates"
ENTRY = FACTORY_HOME / "scripts" / "factory.py"
