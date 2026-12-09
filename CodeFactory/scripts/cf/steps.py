"""Run a job's stage: call its agents, then apply the gate. This is what `step` and `tick` use."""
from __future__ import annotations

import datetime as dt

from . import agents, decide, gate, lifecycle, reviewers, state, watchdog
from .decide import validate_plan
from . import util
from .util import FactoryError, waves

RUNNER_WAIT_MINUTES = 30  # a usage-limit wait; the limit resets on its own schedule


def apply(job_id: str, cfg: dict) -> tuple[str, str]:
    """Check the gate for the job's current stage, move the job, return (new state, note)."""
    st = state.load_state(job_id)
    decider = decide.DECIDERS.get(st["state"])
    if decider is None:
        raise FactoryError(f"nothing to advance from {st['state']}")
    try:
        to, note = decider(st, cfg)
    except FactoryError:
        # The output this stage produced is not valid: its agents run again on the next attempt.
        _forget_stage(job_id)
        raise
    if to == "REVIEW" and st["state"] == "BUILD":
        # The build passed its gate: show the work on GitHub now, as a draft, while the reviews run. A failure here
        # is noted and retried when the job reaches MERGE_PENDING; it does not send the build back.
        try:
            note = f"{note}; draft PR {lifecycle.open_draft_pr(st, cfg)}"
        except FactoryError as e:
            note = f"{note}; draft PR not opened yet: {e}"
    if to == "MERGE_PENDING":
        # Gate and every reviewer passed: the flow pushes and opens the PR. A failure here leaves the job
        # where it was, so the next tick retries it.
        url = lifecycle.publish_pr(st, cfg)
        note = f"{note}; PR {url}"
        # Read the setting from disk now, not from the copy this process loaded at start: a long-running
        # dashboard can hold an old config, and an automatic merge needs the current value.
        from . import config as _config
        if not _config.load()["auto_merge"]["enabled"]:
            state.set_state(st, to, note)
            return to, note
        state.set_state(st, to, note)
        try:
            lifecycle.merge_job(state.load_state(job_id), cfg, dry=False)
        except FactoryError as e:
            state.set_state(state.load_state(job_id), "NEEDS_HUMAN", f"auto-merge failed: {e}")
            return "NEEDS_HUMAN", f"auto-merge failed: {e}"
        return "COMPLETE", f"auto-merged {url}"
    if to == "NEEDS_HUMAN" and st.get("awaiting_merge_approval"):
        # Every review passed and only the risk limit stops the merge. Open the PR now, so the human has
        # something to look at and `merge` has a PR to merge. A failure leaves the job in REVIEW to retry.
        note = f"{note}; PR {lifecycle.publish_pr(st, cfg)}"
    state.set_state(st, to, note)
    return to, note


def _review_is_valid(job_id: str, st: dict, tag: str) -> bool:
    """A reviewer whose verdict file for this round is already valid keeps its run: a passed review is never run
    again because the stage's decision failed for some other reviewer's file."""
    if not tag.startswith("review-"):
        return False
    doc = state.read_doc(job_id, f"round-{st['round']}/{tag}.md")
    verdict = decide.first_word(decide.field(doc or "", "VERDICT"))
    verdict = decide.VERDICT_ALIASES.get(verdict, verdict)
    risk = decide.first_word(decide.field(doc or "", "RISK"))
    return verdict in decide.REVIEW_VERDICTS and risk in decide.RISKS


def _forget_stage(job_id: str) -> None:
    """Forget the stage's runs so they run again, except coders: their edits are already in the worktree,
    and a coder that ran again would apply them twice. Reviewers with a valid verdict keep their run.
    Only the orchestrator's run and the reviewers without a valid verdict are retried."""
    st = state.load_state(job_id)
    prefix = f"{st['state']}|{st.get('phase')}|{st.get('round')}|"
    kept = [k for k in st.get("done", [])
            if not k.startswith(prefix) or k.rsplit("|", 1)[-1].startswith("revise-code")
            or _review_is_valid(job_id, st, k.rsplit("|", 1)[-1])]
    if len(kept) != len(st.get("done", [])):
        st["done"] = kept
        state.save_state(st)


def _stub_missing_reports(job_id: str, wave: list[dict], out) -> None:
    """A coder that exited without its report did not finish. Record that, so the builder reads a clear
    failure for the subtask and not a missing file, and says so in build.md."""
    for sub in wave:
        report = state.job_dir(job_id) / "build" / "subtasks" / f"{sub['id']}.md"
        if not report.exists():
            report.parent.mkdir(parents=True, exist_ok=True)
            report.write_text(f"STATUS: FAILED\nThe {sub['id']} coder exited without writing its report. "
                              "Treat its edits in the worktree as unverified.\n")
            out(f"  {sub['id']}: no report written, marked FAILED")


def step_build(job_id: str, cfg: dict, dry: bool, out) -> None:
    st = state.load_state(job_id)
    if st.get("phase") in (None, "plan"):
        agents.execute(job_id, agents.stage_items("build", cfg, st, "plan"), cfg, dry, out)
        if dry:
            return
        to, note = apply(job_id, cfg)
        out(f"{job_id}: BUILD -> {to} ({note})")
        if to != "BUILD":
            return
        st = state.load_state(job_id)
    if st.get("phase") == "subtasks":
        plan = validate_plan(job_id, cfg)
        for n, wave in enumerate(waves(plan["subtasks"]), 1):
            out(f"  wave {n}: {', '.join(s['id'] for s in wave)}")
            agents.execute(job_id, agents.subtask_items(plan, wave, cfg, st), cfg, dry, out)
            if not dry:
                _stub_missing_reports(job_id, wave, out)
        if dry:
            return
        st = state.load_state(job_id)  # the subtask runs recorded their markers on disk; keep them
        st["phase"] = "integrate"
        state.save_state(st)
    st = state.load_state(job_id)
    if st.get("phase") == "revise":
        agents.execute(job_id, agents.coder_items(st, cfg), cfg, dry, out)  # the coder changes the code
        if dry:
            return
        st = state.load_state(job_id)
    if st.get("phase") in {"integrate", "revise"}:
        agents.execute(job_id, agents.stage_items("build", cfg, st, st["phase"]), cfg, dry, out)
        if dry:
            return
        to, note = apply(job_id, cfg)
        out(f"{job_id}: BUILD -> {to} ({note})")


def step_job(job_id: str, cfg: dict, dry: bool = False, out=print) -> None:
    """Run one job's current stage. If an agent stayed stuck through every retry, the job waits for a human.

    Any other failure is recorded on the job (last_error, history) and retried on the next tick. After
    self_heal.max_step_errors failures in a row, the job waits for a human with the last error as the reason.
    """
    with state.job_lock(job_id):
        try:
            st = state.load_state(job_id)
            if st.get("retry_after") and st["retry_after"] > util.now() and not dry:
                out(f"{job_id}: waiting for the runner usage limit until {st['retry_after']}")
                return
            changed = gate.repoint_worktree(st, cfg)
            if not st.get("worktree") and st["state"] in ("BUILD", "REVIEW") and not dry:
                # A job that reached BUILD without a checkout (for example after a human approved a HIGH-risk
                # intake) would run its coders in the target repo itself. Give it its own worktree first.
                gate.ensure_worktree(st, cfg)
                changed = True
            if changed and not dry:
                state.save_state(st)
            _run_stage(job_id, cfg, dry, out)
        except watchdog.FailFast as e:
            st = state.load_state(job_id)
            to, note = decide.fail_fast_outcome(st, cfg, str(e))
            state.set_state(st, to, note)
            out(f"{job_id}: {to} ({note})")
            return
        except watchdog.StuckAgent as e:
            st = state.load_state(job_id)
            state.set_state(st, "NEEDS_HUMAN", f"self-heal gave up: {e}")
            out(f"{job_id}: NEEDS_HUMAN (self-heal gave up: {e})")
            return
        except util.RunnerLimit as e:
            if dry:
                raise
            _record_wait(job_id, str(e), out)
            return
        except FactoryError as e:
            if dry:
                raise
            _record_error(job_id, cfg, str(e), out)
            return
        if not dry:
            _clear_error(job_id)


def _record_wait(job_id: str, message: str, out) -> None:
    """The runner hit its usage limit: pause this job for RUNNER_WAIT_MINUTES. Not an error, so it is never
    counted toward max_step_errors and never sends the job to NEEDS_HUMAN."""
    st = state.load_state(job_id)
    until = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=RUNNER_WAIT_MINUTES))
    st["retry_after"] = until.strftime("%Y-%m-%dT%H:%M:%SZ")
    note = f"waiting: {message}; retry after {st['retry_after']}"
    if not (st.get("history") and st["history"][-1]["note"] == note):
        st["history"].append({"at": util.now(), "from": st["state"], "to": st["state"], "note": note})
    state.save_state(st)
    out(f"{job_id}: {note}")


def _record_error(job_id: str, cfg: dict, message: str, out) -> None:
    st = state.load_state(job_id)
    st["error_streak"] = st.get("error_streak", 0) + 1
    st["last_error"] = {"at": util.now(), "message": message}
    limit = cfg.get("self_heal", {}).get("max_step_errors", 3)
    if st["error_streak"] >= limit:
        note = f"gave up after {st['error_streak']} errors: {message}"
        st["error_streak"] = 0
        out(f"{job_id}: NEEDS_HUMAN ({note})")
        state.set_state(st, "NEEDS_HUMAN", note)
        return
    out(f"{job_id}: error {st['error_streak']} of {limit}, retrying on the next tick: {message}")
    if not (st.get("history") and st["history"][-1]["note"].endswith(message)):
        st["history"].append({"at": util.now(), "from": st["state"], "to": st["state"],
                              "note": f"error {st['error_streak']} of {limit}, retry on next tick: {message}"})
    state.save_state(st)


def _clear_error(job_id: str) -> None:
    st = state.load_state(job_id)
    if st.get("error_streak") or st.get("last_error"):
        st["error_streak"] = 0
        st["last_error"] = None
        state.save_state(st)


def _run_stage(job_id: str, cfg: dict, dry: bool, out) -> None:
    st = state.load_state(job_id)
    s = st["state"]
    if s == "BUILD":
        step_build(job_id, cfg, dry, out)
        return
    if s in {"INTAKE", "SPEC"}:
        agents.execute(job_id, agents.stage_items(s.lower(), cfg, st), cfg, dry, out)
    elif s == "REVIEW":
        items = [it for n in reviewers.review_names(st, cfg) for it in agents.stage_items(f"review.{n}", cfg, st)]
        agents.execute(job_id, items, cfg, dry, out)
    else:
        out(f"{job_id}: nothing to run in {s}")
        return
    if dry:
        return
    to, note = apply(job_id, cfg)
    out(f"{job_id}: {s} -> {to} ({note})")
