"""Load, validate and edit factory.config.json."""
from __future__ import annotations

from . import paths, util
from .model import RISKS
from .util import FactoryError

# key -> type. Only these can be changed from the CLI or dashboard.
EDITABLE = {
    "max_parallel_jobs": int,
    "max_parallel_subtasks": int,
    "max_rounds": int,
    "reviewers.defaults": list,
    "auto_merge.enabled": bool,
    "auto_merge.max_risk": str,
    "github.comments": bool,
    "self_heal.enabled": bool,
    "self_heal.stuck_after_s": int,
    "self_heal.fallback_model": str,
    "fail_fast.enabled": bool,
    "scheduler.enabled": bool,
    "scheduler.interval_s": int,
}


CLAUDE_PARALLEL_SUBTASKS = 3
LOCAL_PARALLEL_SUBTASKS = 1  # one local model serves one request at a time


def default_parallel_subtasks(cfg: dict) -> int:
    """1 when build or the specialists run on a local model (stage model, specialist model or local: key), else 3."""
    specs = [cfg.get("stages", {}).get(s, {}).get("model", "") for s in ("build", "specialists")]
    specs += [a.get("model", "") for a in cfg.get("agents", {}).get("catalog", {}).values()]
    if any(str(m).startswith("local:") for m in specs):
        return LOCAL_PARALLEL_SUBTASKS
    return CLAUDE_PARALLEL_SUBTASKS


def load() -> dict:
    cfg = util.read_json(paths.CONFIG, None)
    if cfg is None:
        raise FactoryError(f"missing config: {paths.CONFIG}")
    if "max_parallel_subtasks" not in cfg:
        cfg["max_parallel_subtasks"] = default_parallel_subtasks(cfg)
    return cfg


def target_repo(cfg: dict) -> str:
    """The repository the factory builds in. In project mode that is the project that holds factory/, so the
    project config never stores an absolute path. In legacy mode it is target_repo from the config."""
    if paths.PROJECT is not None:
        return str(paths.PROJECT)
    return cfg.get("target_repo", "") or ""


def save(cfg: dict) -> None:
    util.write_json(paths.CONFIG, cfg)


def set_value(cfg: dict, key: str, value) -> dict:
    """Validate and store one editable setting, then save the file."""
    if key not in EDITABLE:
        raise FactoryError(f"not editable: {key} (editable: {', '.join(EDITABLE)})")
    kind = EDITABLE[key]
    if kind is list:
        value = util.names_in(",".join(value)) if isinstance(value, list) else util.names_in(str(value))
        unknown = [v for v in value if v not in cfg["reviewers"]["catalog"]]
        if unknown:
            raise FactoryError(f"unknown reviewers: {', '.join(unknown)}")
    elif kind is bool:
        value = value in (True, "true", "yes", "on", "1", 1)
    elif kind is int:
        value = int(value)
        if value < 1:
            raise FactoryError(f"{key} must be at least 1")
    elif key == "auto_merge.max_risk" and value not in RISKS:
        raise FactoryError(f"max_risk must be one of {RISKS}")
    elif key == "self_heal.fallback_model":
        value = str(value or "").strip()
        known = cfg.get("models", {}).get("claude", [])
        if value and value not in known and not value.startswith("local:"):
            raise FactoryError(f"fallback_model must be empty, a Claude model ({', '.join(known)}) or local:<key>")
    head, _, tail = key.partition(".")
    if tail:
        cfg[head][tail] = value
    else:
        cfg[key] = value
    save(cfg)
    return cfg
