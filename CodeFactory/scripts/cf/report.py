"""Read-only views for the terminal: status, one job, subtask waves, and the health check."""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

from . import config, models, queue, state
from .model import ACTIVE, COLUMNS
from .util import waves


def status(cfg: dict) -> str:
    rows = queue.load_rows()
    by_issue = {r["issue"]: r for r in rows}
    active = sum(1 for r in rows if r["state"] in ACTIVE)
    out = [f"capacity: {active}/{cfg['max_parallel_jobs']} active jobs", ""]
    for col in COLUMNS:
        cards = state.newest_first([r for r in rows if r["state"] == col])
        if not cards and col in {"REJECTED", "FAILED"}:
            continue
        out.append(f"{col} ({len(cards)})")
        for r in cards:
            out.append(f"  [{r['priority']}] {r['job_id']}  {r['title']}")
            if col == "QUEUED" and (why := queue.blockers(r, by_issue)):
                out.append("      blocked: " + ", ".join(why))
    state.render_board()
    return "\n".join(out)


def models_list(cfg: dict) -> str:
    out = ["Claude models (models.claude in the config):"]
    out += [f"  {m}" for m in cfg["models"]["claude"]]
    out += ["", "Local models (LM Studio, `lms ls`):"]
    try:
        lm = models.LMStudio(cfg)
        loaded = {m.get("modelKey") for m in lm.loaded()} | {m.get("identifier") for m in lm.loaded()}
        out += [f"  local:{k}" + ("   (loaded now)" if k in loaded else "") for k in lm.installed()]
    except FactoryError as e:
        out.append(f"  unavailable: {e}")
    out += ["", "Set them for a run:  factory.py profile set build=local:<key> review=<claude-model> ..."]
    return "\n".join(out)


def profile(cfg: dict) -> str:
    prof = models.load_profile()
    if not prof.get("stages"):
        head = "no run profile: every stage uses the models in the config"
    else:
        head = f"run profile (set {prof.get('updated_at', '?')}):"
    out = [head, ""]
    out += [f"  {stage:<20} {spec}" for stage, spec in models.table(prof, cfg)]
    return "\n".join(out)


NEXT_STEP = {
    "INTAKE": "step (intake)", "SPEC": "step (spec-writer)", "BUILD": "step (builder)",
    "REVIEW": "step (reviewers)", "SPLIT_REVIEW": "split approve | split cancel",
    "NEEDS_HUMAN": "feedback | reject | set", "NEEDS_INFO": "answer on the issue; sync picks it up",
    "MERGE_PENDING": "merge", "WAITING_CHILDREN": "wait for sub-issues",
}


def fmt_secs(n: float) -> str:
    n = int(n)
    return f"{n // 3600}h{n % 3600 // 60:02d}m" if n >= 3600 else f"{n // 60}m{n % 60:02d}s"


def show(job_id: str) -> str:
    st = state.load_state(job_id)
    shown = {k: v for k, v in st.items() if k not in ("history", "stages")}
    out = [f"round {st.get('round', 0)} of {st.get('round_limit')}", "", json.dumps(shown, indent=2), ""]
    rows = state.stage_timing(st)
    if rows:
        out.append(f"{'stage':<12}{'wall':>9}{'agent':>9}{'idle':>9}")
        out += [f"{r['stage']:<12}{fmt_secs(r['wall_s']):>9}{fmt_secs(r['agent_s']):>9}{fmt_secs(r['idle_s']):>9}"
                for r in rows]
        out.append("")
    out.append("history (last 5):")
    out += [f"  {h['at']}  {h['from']} -> {h['to']}  {h['note']}" for h in st["history"][-5:]]
    if st["state"] in NEXT_STEP:
        out.append(f"\nnext: {NEXT_STEP[st['state']]}")
    return "\n".join(out)


def plan(job_id: str, cfg: dict) -> str:
    from .decide import validate_plan
    p = validate_plan(job_id, cfg)
    return "\n".join(f"wave {n}: " + ", ".join(f"{s['id']} ({s['specialist']})" for s in w)
                     for n, w in enumerate(waves(p["subtasks"]), 1))


def doctor_gate(cfg: dict) -> str:
    """Run the checks script on a clean temporary worktree of the base branch and report pass or fail."""
    from . import gate
    res = gate.run_on_base(gate.target(cfg), cfg["github"]["base_branch"], cfg["checks_command"],
                           cfg.get("checks_timeout_s", 1800))
    tail = "\n".join(res["output"].splitlines()[-30:])
    return (f"[{'ok' if res['passed'] else 'FAIL'}] checks on clean {cfg['github']['base_branch']} "
            f"({res['sha'][:10]})\n\n{tail}")


def doctor(cfg: dict) -> str:
    from . import paths
    out, ok = [], True

    def check(label, good, detail=""):
        nonlocal ok
        ok = ok and good
        out.append(f"[{'ok' if good else 'FAIL'}] {label}{' — ' + detail if detail else ''}")

    check("config loads", True, str(paths.CONFIG))
    for key, st in cfg["stages"].items():
        check(f"agent for stage {key}", (paths.AGENTS / f"{st['agent']}.md").exists(), st["agent"])
    for name, rv in cfg["reviewers"]["catalog"].items():
        check(f"reviewer {name}", (paths.AGENTS / f"{rv['agent']}.md").exists(), rv["agent"])
    for name in cfg["agents"]["catalog"]:
        check(f"specialist {name}", (paths.AGENTS / f"{name}.md").exists())
    check("gh on PATH", shutil.which("gh") is not None)
    chosen = [s for s in models.load_profile().get("stages", {}).values() if models.is_local(s)]
    if chosen:
        lm = models.LMStudio(cfg)
        if not lm.external:
            check("lms on PATH (run profile uses local models)", shutil.which(cfg["models"]["local"]["command"]) is not None)
        check("local model server answers", lm.healthy(), lm.base)
    check("runner on PATH", shutil.which(cfg["runner"]["command"]) is not None, cfg["runner"]["command"])
    target = config.target_repo(cfg)
    check("target repository set", bool(target), target or "empty")
    if target:
        checks = Path(target) / cfg["checks_command"]
        check("checks script present", checks.exists(), str(checks))
        check("checks script is executable", checks.exists() and os.access(checks, os.X_OK), str(checks))
        check("checks script is not the placeholder", checks.exists() and "PLACEHOLDER" not in checks.read_text(),
              "run install.py on this project to generate it from templates/checks/")
    out.append("\nall checks passed" if ok else "\nsome checks failed")
    return "\n".join(out)


def launchd_plist() -> str:
    """A LaunchAgent that keeps `factory drain --watch` running for this project (see docs/DRIVER.md)."""
    from . import paths
    wrapper = paths.CONFIG_DIR / "bin" / "factory"
    label = "com.codefactory." + paths.PROJECT.name.lower().replace(" ", "-") if paths.PROJECT else "com.codefactory.driver"
    log = paths.STATE / "driver.log"
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>{label}</string>
  <key>ProgramArguments</key><array>
    <string>{wrapper}</string><string>drain</string><string>--watch</string>
  </array>
  <key>WorkingDirectory</key><string>{paths.PROJECT}</string>
  <key>EnvironmentVariables</key><dict>
    <key>PATH</key><string>/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin:{Path.home()}/.local/bin</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardOutPath</key><string>{log}</string>
  <key>StandardErrorPath</key><string>{log}</string>
</dict></plist>
"""
