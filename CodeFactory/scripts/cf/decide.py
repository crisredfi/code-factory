"""The gates: each stage's output file says what happened, and these functions decide the next state.

A decider mutates the in-memory state and returns (next_state, note). It never saves; steps.apply() does.
Deciders may write files (worktrees, gate results), and they raise FactoryError to refuse a move.
"""
from __future__ import annotations

import time

import re
from pathlib import Path

from . import gate, reviewers, state, util
from .model import MODES, REVIEW_VERDICTS, RISKS
from .util import FactoryError, field, first_word, names_in, section


def decide_intake(st: dict, cfg: dict) -> tuple[str, str]:
    doc = state.read_doc(st["job_id"], "intake.md")
    decision = first_word(field(doc, "DECISION"))
    if decision not in {"ACCEPT", "NEEDS-INFO", "REJECT"}:
        raise FactoryError("intake.md needs 'DECISION: ACCEPT | NEEDS-INFO | REJECT'")
    risk = first_word(field(doc, "RISK"))
    if risk not in RISKS:
        raise FactoryError("intake.md needs 'RISK: LOW | MEDIUM | HIGH'")
    difficulty = first_word(field(doc, "DIFFICULTY")) or "NORMAL"
    if difficulty not in {"NORMAL", "HARD"}:
        raise FactoryError("intake.md needs 'DIFFICULTY: NORMAL | HARD' (or no DIFFICULTY line)")
    st["difficulty"] = difficulty
    add, drop = names_in(field(doc, "REVIEWERS_ADD")), names_in(field(doc, "REVIEWERS_DROP"))
    catalog = cfg["reviewers"]["catalog"]
    bad = [n for n in add + drop if n not in catalog]
    if bad:
        raise FactoryError(f"intake.md names unknown reviewers: {', '.join(bad)}")
    st.update(risk=risk, scope=field(doc, "SCOPE").lower() or None, intake_add=add, intake_drop=drop)
    st["reviewers"] = reviewers.review_names(st, cfg)
    if decision == "NEEDS-INFO":
        return "NEEDS_INFO", "intake needs more information from the issue author"
    if decision == "REJECT":
        delivered = field(doc, "ALREADY_DELIVERED")
        if delivered and delivered.lower() not in {"none", "no", "n/a"}:
            if not re.search(r"(?:#\d+|\b[0-9a-f]{7,40}\b)", delivered):
                raise FactoryError("intake.md rejects as already delivered but ALREADY_DELIVERED cites no merged PR (#n) "
                                   "or commit; verify it with git/grep, or do not reject")
            st["superseded"], st["superseded_note"] = True, delivered
            return "REJECTED", f"intake rejected: already delivered ({delivered[:100]})"
        return "REJECTED", "intake rejected"
    if risk == "HIGH" and cfg.get("intake", {}).get("high_risk_needs_human", True):
        return "NEEDS_HUMAN", "accepted but risk HIGH: a human approves before the spec"
    gate.ensure_worktree(st, cfg)
    st["phase"] = "plan"
    return "SPEC", f"accepted, scope={st['scope'] or 'n/a'}, risk={risk}, reviewers={', '.join(st['reviewers'])}"


def decide_spec(st: dict, cfg: dict) -> tuple[str, str]:
    doc = state.read_doc(st["job_id"], "spec.md")
    criteria = re.findall(r"^\s*-\s\[\s\]\s+\S", doc, re.MULTILINE)
    if not criteria:
        raise FactoryError("spec.md needs at least one '- [ ]' acceptance criterion")
    from . import autosplit  # local import: autosplit uses queue, which uses lifecycle, which uses this module
    if autosplit.needs_split(st, cfg, doc):
        return "WAITING_CHILDREN", autosplit.split(st, cfg, doc)
    archived = _archive_stale_build(st)
    st["round"], st["round_limit"], st["phase"] = 1, cfg["max_rounds"], "plan"
    note = f"spec has {len(criteria)} acceptance criteria"
    return "BUILD", note + (f"; kept the earlier build in {archived}/" if archived else "")


def _archive_stale_build(st: dict) -> str | None:
    """A spec that passes starts a fresh build. A job that came back to SPEC (a human approved it before the
    spec, or sent it back) still holds the earlier build's run markers and files. Left in place, the new
    build skips every step as already done and reads the old build.md, so a BLOCKED build is read as the
    new result and the job is parked again in the same second. Forget the markers and move the files aside."""
    d = state.job_dir(st["job_id"])
    st["done"] = [k for k in st.get("done", []) if not k.startswith("BUILD|")]
    stale = [p for p in [d / "build.md", d / "build", *sorted(d.glob("round-*"))] if p.exists()]
    if not stale:
        return None
    name = f"archive-{util.stamp()}"
    (d / name).mkdir()
    for p in stale:
        p.rename(d / name / p.name)
    return name


def validate_plan(job_id: str, cfg: dict) -> dict:
    plan = util.read_json(state.job_dir(job_id) / "build" / "plan.json", None)
    if plan is None:
        raise FactoryError("build/plan.json is missing")
    mode = plan.get("mode")
    if mode not in MODES:
        raise FactoryError(f"plan.json mode must be one of {sorted(MODES)}")
    catalog = cfg["agents"]["catalog"]
    subtasks = plan.get("subtasks", [])
    for s in subtasks:
        if s.get("specialist") not in catalog:
            raise FactoryError(f"plan.json picks unknown specialist {s.get('specialist')!r}; "
                               f"catalog: {', '.join(catalog)}")
    if mode in {"single", "subtasks"} and not subtasks:
        raise FactoryError(f"plan.json mode {mode} needs at least one subtask")
    if mode == "single" and len(subtasks) != 1:
        raise FactoryError("plan.json mode single needs exactly one subtask")
    if mode != "split":
        # Every acceptance criterion must be covered by a subtask or listed as unassigned, so none is dropped.
        acs = re.findall(r"^- \[ \] (AC-\d+):", state.read_doc(job_id, "spec.md"), re.M)
        covered = {c for s in subtasks for c in s.get("covers", [])}
        covered |= {u.get("criterion") for u in plan.get("unassigned", [])}
        missing = [a for a in acs if a not in covered]
        if missing:
            raise FactoryError(f"plan.json leaves {', '.join(missing)} with no subtask and not unassigned")
    util.waves(subtasks)
    return plan


def validate_split(job_id: str) -> list[dict]:
    split = util.read_json(state.job_dir(job_id) / "build" / "split.json", None)
    issues = (split or {}).get("issues", [])
    if len(issues) < 2:
        raise FactoryError("build/split.json needs at least two issues")
    for i in issues:
        if not i.get("title") or not i.get("body") or not i.get("id"):
            raise FactoryError("every split issue needs id, title and body")
    util.waves(issues)
    return issues


ENVIRONMENT_BLOCK = re.compile(r"requires approval|not allowed|permission|denied|sandbox|non-interactive|"
                               r"could not run|cannot run|command .* refused", re.IGNORECASE)


def is_environment_block(text: str) -> bool:
    """True when the block is the session's permissions or tools, which a coder cannot fix."""
    return bool(ENVIRONMENT_BLOCK.search(text))


def _revision_budget(st: dict, cfg: dict, stuck: bool) -> str | None:
    """Why the job must stop instead of going back to build, or None. Stops a job after
    `max_stuck_rounds` blocked or failed builds in a row, and every job after `max_revisions_per_day`
    builder rounds in one UTC day (a runaway retry loop used the whole session budget on 2026-11-25)."""
    if stuck and st.get("stuck_streak", 0) >= cfg.get("max_stuck_rounds", 2):
        return f"stopped after {st.get('stuck_streak', 0)} blocked or failed builds in a row: a human decides"
    today = time.strftime("%Y-%m-%d", time.gmtime())
    used = 0
    for other in state.all_states():
        for h in other.get("history", []):
            if str(h.get("at", "")).startswith(today) and any(k in h.get("note", "") for k in REVISION_NOTES):
                used += 1
    if used >= cfg.get("max_revisions_per_day", 25):
        return f"daily revision limit reached ({used} builder rounds today): stopped until tomorrow or a human decides"
    return None


REVISION_NOTES = ("builder resumed", "sent back to the coder", "gate FAIL")


def _blocked(st: dict, cfg: dict, reason: str) -> tuple[str, str]:
    """A BLOCKED build. Environment problems need a human. Anything else becomes findings for the next coder round,
    written to round-N/checks.md, so the coder reads the block the same way it reads a failed gate."""
    reason = " ".join(reason.split())
    if is_environment_block(reason):
        return "NEEDS_HUMAN", "builder blocked by the session (a human must allow the command): " + reason[:200]
    if st["round"] >= st["round_limit"]:
        return "NEEDS_HUMAN", "builder blocked in the last allowed round: " + reason[:200]
    st["stuck_streak"] = st.get("stuck_streak", 0) + 1
    stop = _revision_budget(st, cfg, stuck=True)
    if stop:
        return "NEEDS_HUMAN", stop + ". Last block: " + reason[:160]
    rd = state.job_dir(st["job_id"]) / f"round-{st['round']}"
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "checks.md").write_text(f"GATE: FAIL\n\n## Summary\n- builder blocked: {reason[:800]}\n")
    st["round"] += 1
    st["phase"] = "revise"
    return "BUILD", f"builder blocked, sent back to the coder as round {st['round']}: {reason[:120]}"


def fail_fast_outcome(st: dict, cfg: dict, reason: str) -> tuple[str, str]:
    """A check the builder ran failed and ended its run (fail-fast). A real failure and a flaky one look the same
    here, so it gets the same treatment as a blocked build: the failing output goes to the next coder round, and the
    job waits for a human only once max_stuck_rounds is spent. Parking it at once lost jobs to a flaky test."""
    return _blocked(st, cfg, "a check failed and ended the run: " + reason)


def pending_subtasks(st: dict, plan: dict) -> list[str]:
    """Ids of the plan's subtasks that have no success record in any round of this job."""
    done = st.get("done", [])
    return [sub["id"] for sub in plan.get("subtasks", [])
            if not any(k.rsplit("|", 1)[-1] == f"sub-{sub['id']}" for k in done)]


def decide_build(st: dict, cfg: dict) -> tuple[str, str]:
    job = st["job_id"]
    if st.get("phase") in (None, "plan"):
        plan = validate_plan(job, cfg)
        if plan["mode"] == "split":
            issues = validate_split(job)
            return "SPLIT_REVIEW", f"builder proposed {len(issues)} sub-issues: review the drafts"
        st["phase"] = "subtasks"
        return "BUILD", f"plan accepted ({plan['mode']}, {len(plan['subtasks'])} subtasks)"
    if st["phase"] == "subtasks":
        raise FactoryError("subtasks have not run yet; use `step`")
    # Local tool state comes out of the branch first, whatever the builder said: it is never product work.
    # An error here is left for the gate to report; it must not clear this stage's agent runs.
    if st.get("worktree") and Path(st["worktree"]).exists():
        try:
            gate.drop_local_state(Path(st["worktree"]), cfg["github"]["base_branch"], cfg.get("local_state_paths", []))
        except FactoryError:
            pass
    doc = state.read_doc(job, "build.md")
    status = first_word(field(doc, "STATUS"))
    if status == "BLOCKED":
        return _blocked(st, cfg, section(doc, "Blocked") or "see build.md")
    if status != "READY":
        raise FactoryError("build.md needs 'STATUS: READY | BLOCKED'")
    # A build is not done while planned subtasks have not run successfully. The subtask waves stop at the first
    # failed check, so a later wave may never have run; the gate must not see that partial work.
    plan_file = state.job_dir(job) / "build" / "plan.json"
    missing = pending_subtasks(st, validate_plan(job, cfg)) if plan_file.exists() else []
    if missing:
        st["phase"] = "subtasks"
        return "BUILD", f"{len(missing)} subtask(s) have not run yet ({', '.join(missing)}): running them before the gate"
    named = (field(doc, "DRAFT_PR").split() or [""])[0]  # first word, case kept: it is a URL
    if named.startswith("https://"):  # anything else is prose, not a link
        st["pr_url"] = named
    verdict = gate.run_gate(st, cfg)
    st["gate"] = verdict
    if verdict == "PASS":
        st["phase"] = None
        st["stuck_streak"] = 0
        return "REVIEW", f"gate PASS in round {st['round']}"
    if st["round"] >= st["round_limit"]:
        return "NEEDS_HUMAN", f"gate failed in round {st['round']}, the last allowed round"
    st["stuck_streak"] = st.get("stuck_streak", 0) + 1
    stop = _revision_budget(st, cfg, stuck=True)
    if stop:
        return "NEEDS_HUMAN", stop
    st["round"] += 1
    st["phase"] = "revise"
    return "BUILD", f"gate FAIL: builder resumed for round {st['round']}"


VERDICT_ALIASES = {"CHANGES_REQUESTED": "CHANGES", "REQUEST_CHANGES": "CHANGES"}


def decide_review(st: dict, cfg: dict) -> tuple[str, str]:
    verdicts = {}
    for name in reviewers.review_names(st, cfg):
        doc = state.read_doc(st["job_id"], f"round-{st['round']}/review-{name}.md")
        if not doc:
            raise FactoryError(f"missing round-{st['round']}/review-{name}.md")
        v, r = first_word(field(doc, "VERDICT")), first_word(field(doc, "RISK"))
        v = VERDICT_ALIASES.get(v, v)  # reviewer prompts say CHANGES_REQUESTED; the state machine uses CHANGES
        if v not in REVIEW_VERDICTS or r not in RISKS:
            raise FactoryError(f"review-{name}.md needs 'VERDICT: PASS | CHANGES | BLOCK' and 'RISK: LOW | MEDIUM | HIGH'")
        verdicts[name] = (v, r)
    st["awaiting_merge_approval"] = False
    worst = max(RISKS.index(r) for _, r in verdicts.values())
    st["risk"] = RISKS[max(worst, RISKS.index(st["risk"]) if st.get("risk") in RISKS else 0)]
    # Only BLOCK stops the loop for a human. HIGH risk is a property of the change (for example, it touches
    # personal data), not a defect, so it must not stop every round. It is still checked against
    # auto_merge.max_risk once every reviewer passes, so a HIGH change never merges without a human.
    if any(v == "BLOCK" for v, _ in verdicts.values()):
        return "NEEDS_HUMAN", "a reviewer blocked"
    changes = [n for n, (v, _) in verdicts.items() if v == "CHANGES"]
    if changes:
        if st["round"] >= st["round_limit"]:
            return "NEEDS_HUMAN", f"review rounds exhausted; outstanding CHANGES: {', '.join(changes)}"
        stop = _revision_budget(st, cfg, stuck=False)
        if stop:
            return "NEEDS_HUMAN", stop
        st["round"] += 1
        st["phase"] = "revise"
        return "BUILD", f"changes requested by {', '.join(changes)}: builder resumed for round {st['round']}"
    limit = RISKS.index(cfg["auto_merge"]["max_risk"])
    if RISKS.index(st["risk"]) <= limit:
        return "MERGE_PENDING", f"all reviews PASS, risk {st['risk']}"
    st["awaiting_merge_approval"] = True  # every review passed: the job is done, only the merge needs a human
    return "NEEDS_HUMAN", f"risk {st['risk']} is above auto_merge.max_risk {cfg['auto_merge']['max_risk']}"


DECIDERS = {"INTAKE": decide_intake, "SPEC": decide_spec, "BUILD": decide_build, "REVIEW": decide_review}
