"""Human-driven moves: merge, sub-issue split, reject, feedback, priority, queue order, reviewer override.

Each function validates the move, performs its side effects through github.py, and saves state.
"""
from __future__ import annotations

import datetime as dt
import re
import shutil
from pathlib import Path

from . import gate, github, paths, reviewers, state, util
from .decide import validate_split
from .model import PRIORITIES, PARKABLE
from .util import FactoryError, waves


def merge_job(st: dict, cfg: dict, dry: bool) -> str:
    if st["state"] != "MERGE_PENDING":
        raise FactoryError(f"{st['job_id']} is {st['state']}, not MERGE_PENDING")
    if not st.get("pr_url"):
        raise FactoryError("no PR recorded for this job")
    method = cfg["github"]["merge_method"]
    if dry:
        return "DRY RUN: " + " ".join(github.merge_command(st["pr_url"], method))
    github.merge_pr(st["pr_url"], method)
    wt = Path(st["worktree"]) if st.get("worktree") else None
    if wt and wt.exists():
        util.git(gate.target(cfg), "worktree", "remove", "--force", str(wt), check=False)
    state.set_state(st, "COMPLETE", f"merged {st['pr_url']}")
    reconcile(cfg)
    return f"merged {st['pr_url']}"


def _pr_body_file(st: dict) -> Path:
    body_file = state.job_dir(st["job_id"]) / "pr-body.md"
    body_file.write_text(pr_body(st))
    return body_file


def open_draft_pr(st: dict, cfg: dict) -> str:
    """The build passed its gate: push the branch and open a draft PR, so the work can be read on GitHub while the
    reviews run. Every later gate pass pushes again and refreshes the body, so the draft always shows the latest
    commit. A PR the builder named in build.md is not ours, so it is left alone."""
    wt = Path(st["worktree"]) if st.get("worktree") else None
    if wt is None or not wt.exists():
        raise FactoryError("no worktree to publish from")
    util.git(wt, "push", "-u", "origin", st["branch"])
    body_file = _pr_body_file(st)
    if st.get("pr_url"):
        if st.get("pr_draft"):
            github.edit_pr_body(st["pr_url"], body_file)
        return st["pr_url"]
    title = st.get("title") or f"Issue #{st['issue']}"
    url = github.create_pr(cfg, st["branch"], cfg["github"]["base_branch"], title, body_file, draft=True)
    st["pr_url"] = url
    st["pr_draft"] = True
    return url


def publish_pr(st: dict, cfg: dict) -> str:
    """Every gate and reviewer passed: push the branch, put the final body (with the reviews) on the PR, and mark a
    draft ready for review so it can be merged. A PR the builder named is kept as it is.

    The push always runs, so commits from a revise round reach the remote. Without a PR (the draft step did not
    run), one is opened ready for review.
    """
    wt = Path(st["worktree"]) if st.get("worktree") else None
    if wt is None or not wt.exists():
        raise FactoryError("no worktree to publish from")
    util.git(wt, "push", "-u", "origin", st["branch"])
    body_file = _pr_body_file(st)
    if st.get("pr_url"):
        if st.get("pr_draft"):
            github.edit_pr_body(st["pr_url"], body_file)
            github.mark_ready(st["pr_url"])
            st["pr_draft"] = False
        return st["pr_url"]
    title = st.get("title") or f"Issue #{st['issue']}"
    url = github.create_pr(cfg, st["branch"], cfg["github"]["base_branch"], title, body_file)
    st["pr_url"] = url
    return url


def pr_body(st: dict) -> str:
    rd = state.round_dir(st)
    build = state.read_doc(st["job_id"], "build.md")
    checks = (rd / "checks.md").read_text() if (rd / "checks.md").exists() else "(no gate output)"
    verdicts = []
    for p in sorted(rd.glob("review-*.md")):
        verdict = util.first_word(util.field(p.read_text(), "VERDICT"))
        risk = util.first_word(util.field(p.read_text(), "RISK"))
        verdicts.append(f"- {p.stem.removeprefix('review-')}: {verdict} (risk {risk})")
    return "\n".join([
        f"Closes #{st['issue']}", "",
        "## What was implemented", build.strip() or "(see the job folder)", "",
        "## Verification (the gate's own run, `checks.sh`)", "```", checks.strip(), "```", "",
        "## Reviews", *(verdicts or ["- none"]), "",
        f"Opened by the code factory for job `{st['job_id']}`.", "",
        "🤖 Generated with [Claude Code](https://claude.com/claude-code)", "",
    ])


def approve_split(st: dict, cfg: dict, dry: bool) -> str:
    """Create the drafted sub-issues on GitHub, in dependency order, and wait for them."""
    if st["state"] != "SPLIT_REVIEW":
        raise FactoryError(f"{st['job_id']} is {st['state']}, not SPLIT_REVIEW")
    issues = validate_split(st["job_id"])
    numbers: dict[str, int] = {}
    created = []
    for wave in waves(issues):
        for item in wave:
            deps = [numbers[d] for d in item.get("depends_on", [])]
            dep_line = "Depends on: " + ", ".join(f"#{n}" for n in deps) + "\n" if deps else ""
            body = f"Parent: #{st['issue']}\n{dep_line}\n{item['body']}"
            if dry:
                created.append(f"DRY RUN: create issue {item['title']!r} (depends on {deps or 'none'})")
                numbers[item["id"]] = 0
                continue
            numbers[item["id"]] = github.create_issue(cfg, item["title"], body)
            created.append(f"#{numbers[item['id']]} {item['title']}")
    if dry:
        return "\n".join(created)
    st["children"] = [numbers[i["id"]] for i in issues]
    state.set_state(st, "WAITING_CHILDREN", f"created sub-issues {', '.join('#' + str(n) for n in st['children'])}")
    return "\n".join(created)


def cancel_split(st: dict) -> None:
    if st["state"] != "SPLIT_REVIEW":
        raise FactoryError(f"{st['job_id']} is {st['state']}, not SPLIT_REVIEW")
    state.set_state(st, "NEEDS_HUMAN", "sub-issue split cancelled")


def _satisfied(child: dict) -> bool:
    return child["state"] == "COMPLETE" or (child["state"] == "REJECTED" and bool(child.get("superseded")))


def reconcile(cfg: dict) -> None:
    """A parent waiting on children completes once every child job is COMPLETE, or was rejected at intake as
    already delivered (`superseded`). A plain REJECTED child still blocks it."""
    states = state.all_states()
    by_parent: dict[int, list[dict]] = {}
    for s in states:
        if s.get("parent"):
            by_parent.setdefault(s["parent"], []).append(s)
    for s in states:
        if s["state"] == "WAITING_CHILDREN":
            kids = by_parent.get(s["issue"], [])
            if kids and all(_satisfied(k) for k in kids):
                state.set_state(s, "COMPLETE", f"all {len(kids)} sub-issues complete or already delivered")


def reject_job(st: dict, cfg: dict, reason: str, dry: bool = False) -> None:
    if st["state"] not in PARKABLE:
        raise FactoryError(f"{st['job_id']} is {st['state']}; only parked jobs can be rejected")
    if not reason.strip():
        raise FactoryError("a reason is required")
    (state.job_dir(st["job_id"]) / "rejection.md").write_text(f"REJECTED\n\n{reason.strip()}\n")
    if st.get("pr_url") and not dry:
        github.close_pr(st["pr_url"])
    state.set_state(st, "REJECTED", "rejected: " + reason.strip()[:120])
    if not dry:
        drop_worktree(st, cfg)


def hold_job(st: dict, held: bool) -> None:
    """Take a queued job out of the queue (HELD) or put it back (QUEUED). Nothing is deleted, and sync keeps the
    state, so a held job stays out of the queue until someone releases it."""
    if held:
        if st["state"] != "QUEUED":
            raise FactoryError(f"{st['job_id']} is {st['state']}; only queued jobs can be held")
        state.set_state(st, "HELD", "held: taken out of the queue")
    else:
        if st["state"] != "HELD":
            raise FactoryError(f"{st['job_id']} is {st['state']}, not HELD")
        note = "released back to the queue"
        wt = st.get("worktree")
        if wt and not Path(wt).exists():
            note += "; its worktree is gone, so the job starts again from intake"
            reset_stale_run(st)
        state.set_state(st, "QUEUED", note)
    state.render_board()


def reset_stale_run(st: dict) -> None:
    """A held job whose worktree was removed cannot continue its old run: the agents would start in a directory
    that does not exist. Forget the run (worktree, phase, rounds, step markers) and move its stage files aside,
    so the job runs again from intake. Nothing is deleted: the files go to an archive folder, and the branch is
    kept under another name when a new worktree is made (see gate.ensure_worktree)."""
    from .decide import _archive_stale_build
    _archive_stale_build(st)  # also forgets the BUILD step markers and moves build.md, build/ and round-*/ aside
    st.update(worktree=None, phase=None, round=0, gate=None, done=[], error_streak=0, last_error=None)


FEEDBACK_FROM = ("NEEDS_HUMAN", "BUILD", "REVIEW", "FAILED")
RESTART_TEXT = ("Restart: the previous run of this job was stopped or stuck. Read build.md and the last round's "
                "files, check the worktree with `git status`, and continue from where it left off.")


def agent_running(st: dict) -> int:
    """The pid of a live agent for this job, or 0. A restart must not start a second agent beside it."""
    from . import watchdog
    pidfile = state.job_dir(st["job_id"]) / ".agent.pid"
    try:
        pid = int(pidfile.read_text().strip())
    except (OSError, ValueError):
        return 0
    return pid if watchdog._alive(pid) else 0


def feedback_job(st: dict, cfg: dict, text: str) -> None:
    """Send a job back to the builder with a human's instructions. Works from NEEDS_HUMAN, and also from BUILD,
    REVIEW and FAILED, so a stuck or failed job restarts with one command instead of `set ... NEEDS_HUMAN` first.
    A BUILD job whose agent is still running is refused: stop that agent first."""
    if st["state"] not in FEEDBACK_FROM:
        raise FactoryError(f"{st['job_id']} is {st['state']}; feedback works from {', '.join(FEEDBACK_FROM)}")
    if not text.strip():
        raise FactoryError("no feedback text")
    if st["state"] != "NEEDS_HUMAN":
        pid = agent_running(st)
        if pid:
            raise FactoryError(f"{st['job_id']} has an agent running (pid {pid}); wait for it or let the "
                               "watchdog stop it, then send the feedback again")
        if not st.get("worktree") or not Path(st["worktree"]).exists():
            raise FactoryError(f"{st['job_id']} has no worktree to restart in")
    st["error_streak"], st["last_error"] = 0, None
    d = state.job_dir(st["job_id"])
    k = len(list(d.glob("feedback-*.md"))) + 1
    (d / f"feedback-{k}.md").write_text(f"# Feedback {k}\n\n{text.strip()}\n")
    wt = st.get("worktree")
    if not wt or not Path(wt).exists():
        # Held before SPEC (e.g. intake rated the risk HIGH): there is no spec or worktree yet, so the
        # approval goes through SPEC. Going straight to BUILD left the builder with nothing to build.
        gate.ensure_worktree(st, cfg)  # intake only creates it on ACCEPT; this path skipped it
        state.set_state(st, "SPEC", f"human approved before the spec (feedback {k} saved)")
        return
    st["round"] += 1
    old = st.get("round_limit") or 0
    st["round_limit"] = max(old, st["round"] + cfg["max_rounds"])  # feedback never lowers an existing limit
    st["phase"] = "revise"
    state.set_state(st, "BUILD", f"human feedback {k}: round limit {old} -> {st['round_limit']}")


def restart_job(st: dict, cfg: dict, text: str = "") -> None:
    """`factory restart <job>`: feedback with a default text, for a job that is stuck, failed or parked."""
    feedback_job(st, cfg, text.strip() or RESTART_TEXT)


def set_round_limit(job_id: str, limit: int) -> str:
    """Give one job a round budget of `limit` in total (the rounds it may use, counting the ones already used).
    The config's max_rounds still applies to every other job. The change is recorded in the job's history."""
    with state.job_lock(job_id):
        st = state.load_state(job_id)
        if limit < st["round"]:
            raise FactoryError(f"{job_id} is already in round {st['round']}; the limit cannot be below that")
        if limit > 50:
            raise FactoryError("a round limit above 50 is not allowed")
        old = st["round_limit"]
        st["round_limit"] = limit
        state.save_state(st)
        note = f"round limit {old} -> {limit}"
        st.setdefault("history", []).append({"at": util.now(), "from": st["state"], "to": st["state"], "note": note})
        state.save_state(st)
    lowered = " (lowered)" if limit < old else ""
    return f"{job_id}: {note}{lowered} (round {st['round']} now)"


def set_priority(job_id: str, prio: str) -> None:
    if prio not in PRIORITIES:
        raise FactoryError(f"priority must be one of {PRIORITIES}")
    st = state.load_state(job_id)
    st["priority"] = prio
    st["history"].append({"at": util.now(), "from": st["state"], "to": st["state"], "note": f"priority -> {prio}"})
    state.save_state(st)
    state.render_board()


def move_job(job_id: str, direction: str) -> str:
    """Swap a queued job with its neighbour. Moving past a neighbour adopts its priority."""
    from .queue import queued_sorted  # local import: queue depends on lifecycle
    rows = list(state.load_index()["jobs"].values())
    queued = queued_sorted(rows)
    ids = [r["job_id"] for r in queued]
    if job_id not in ids:
        raise FactoryError(f"{job_id} is not queued")
    i = ids.index(job_id)
    j = i - 1 if direction == "up" else i + 1
    if not 0 <= j < len(queued):
        return "already at the edge"
    a, b = state.load_state(job_id), state.load_state(queued[j]["job_id"])
    a["queue_pos"], b["queue_pos"] = b["queue_pos"], a["queue_pos"]
    a["priority"] = b["priority"]
    state.save_state(a)
    state.save_state(b)
    state.render_board()
    return f"{job_id} moved {direction}"


def set_reviewers(job_id: str, cfg: dict, names: list[str] | None) -> list[str]:
    st = state.load_state(job_id)
    if st["state"] in {"COMPLETE", "REJECTED"}:
        raise FactoryError(f"{job_id} is {st['state']}")
    st["reviewers_override"] = names
    st["reviewers"] = reviewers.review_names(st, cfg)  # validates names; always-on reviewers are kept
    state.save_state(st)
    return st["reviewers"]


def parse_age(text: str) -> dt.timedelta:
    """'7d', '12h' or '30m' as a timedelta."""
    m = re.fullmatch(r"(\d+)([dhm])", text.strip())
    if not m:
        raise FactoryError(f"bad age {text!r}: use a number and d, h or m, for example 7d")
    return dt.timedelta(**{{"d": "days", "h": "hours", "m": "minutes"}[m.group(2)]: int(m.group(1))})


def prune_jobs(older_than: str, dry: bool) -> list[str]:
    """Take COMPLETE and REJECTED jobs that finished more than `older_than` ago off the board. Each job folder is moved to
    archive/jobs/ (nothing is deleted) and its row leaves the index. Branches, worktrees and PRs are not touched.
    A job is kept while an unfinished job names it as its parent or blocker."""
    cutoff = dt.datetime.now(dt.timezone.utc) - parse_age(older_than)
    rows = state.load_index()["jobs"]
    needed = set()
    for r in rows.values():
        st = state.load_state(r["job_id"])
        if st["state"] not in ("COMPLETE", "REJECTED"):
            needed.update(st.get("blocked_by") or [])
            if st.get("parent"):
                needed.add(st["parent"])
    out = []
    for job_id, r in sorted(rows.items(), key=lambda kv: kv[1]["issue"]):
        if r["state"] not in ("COMPLETE", "REJECTED"):
            continue
        st = state.load_state(job_id)
        done = dt.datetime.fromisoformat(st["updated_at"].replace("Z", "+00:00"))
        if done > cutoff:
            continue
        if job_id in needed or st["issue"] in needed:
            out.append(f"{job_id}: kept, an unfinished job refers to it")
            continue
        out.append(f"{job_id}: {'would archive' if dry else 'archived'} ({st['updated_at']}) {st['title']}")
        if dry:
            continue
        dest = paths.ARCHIVE / "jobs" / job_id
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            dest = dest.with_name(f"{job_id}-{util.now().replace(':', '')}")
        shutil.move(str(state.job_dir(job_id)), str(dest))
        with state.LOCK:
            idx = state.load_index()
            idx["jobs"].pop(job_id, None)
            state.write_index(idx)
    if not dry:
        state.render_board()
    return out


TERMINAL = ("COMPLETE", "REJECTED", "FAILED")


def drop_worktree(st: dict, cfg: dict) -> bool:
    """Remove a finished job's checkout from disk. The branch and its commits stay in the repository, so nothing
    that was pushed or committed is lost; only the working files (build output, uncommitted edits) go."""
    wt = Path(st["worktree"]) if st.get("worktree") else None
    if wt is None or not wt.exists():
        return False
    util.git(gate.target(cfg), "worktree", "remove", "--force", str(wt), check=False)
    if wt.exists():  # git left a folder behind (not a registered worktree): it is ours, inside the worktree root
        shutil.rmtree(wt, ignore_errors=True)
    return not wt.exists()


def _dir_size(path: Path) -> int:
    total = 0
    for root, _dirs, files in __import__("os").walk(path, onerror=lambda e: None):
        for f in files:
            try:
                total += (Path(root) / f).lstat().st_size
            except OSError:
                pass
    return total


def _human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024
    return f"{n:.1f} GB"


def _registered_worktrees(cfg: dict) -> list[Path]:
    """Worktrees git knows about that sit inside the factory's worktree folder."""
    root = (gate.target(cfg) / cfg["worktree_dir"]).resolve()
    out = util.git(gate.target(cfg), "worktree", "list", "--porcelain", check=False) or ""
    found = []
    for line in out.splitlines():
        if line.startswith("worktree "):
            p = Path(line[len("worktree "):]).resolve()
            if p.parent == root:
                found.append(p)
    return found


def clean_worktrees(cfg: dict, dry: bool, orphan_min_age_h: float = 24) -> list[str]:
    """Delete the checkouts of jobs that are finished (COMPLETE, REJECTED, FAILED), and checkouts that no job owns
    once they are older than `orphan_min_age_h`. A checkout of a job still in the pipeline is never touched.
    Branches are kept. Returns one line per checkout."""
    import time
    rows = state.load_index()["jobs"]
    out = []
    for wt in sorted(_registered_worktrees(cfg)):
        job_id = wt.name
        row = rows.get(job_id)
        size = _human(_dir_size(wt))
        if row is not None:
            if row["state"] not in TERMINAL:
                out.append(f"{job_id}: kept ({row['state']}, {size})")
                continue
            why = row["state"]
        else:
            age_h = (time.time() - wt.stat().st_mtime) / 3600
            if age_h < orphan_min_age_h:
                out.append(f"{job_id}: kept (no job, but only {age_h:.0f}h old, {size})")
                continue
            why = "no job owns it"
        if dry:
            out.append(f"{job_id}: would remove ({why}, {size})")
            continue
        util.git(gate.target(cfg), "worktree", "remove", "--force", str(wt), check=False)
        if wt.exists():
            shutil.rmtree(wt, ignore_errors=True)
        out.append(f"{job_id}: removed ({why}, {size})")
    if not dry:
        util.git(gate.target(cfg), "worktree", "prune", check=False)
    return out


def orphan_derived_data(dry: bool, root: Path | None = None) -> list[str]:
    """Xcode keeps one build folder per project path in DerivedData. When a worktree is removed, its folder there
    is dead weight. Delete only the folders whose recorded project path no longer exists on disk. A folder whose
    project still exists (your own checkout, a live worktree) is never touched."""
    import plistlib
    root = root or Path.home() / "Library" / "Developer" / "Xcode" / "DerivedData"
    out = []
    if not root.is_dir():
        return out
    for d in sorted(root.iterdir()):
        info = d / "info.plist"
        if not d.is_dir() or not info.is_file():
            continue
        try:
            ws = plistlib.loads(info.read_bytes()).get("WorkspacePath")
        except Exception:
            continue
        if not ws or Path(ws).exists():
            continue
        size = _human(_dir_size(d))
        if dry:
            out.append(f"{d.name}: would remove ({size}; {ws} is gone)")
        else:
            shutil.rmtree(d, ignore_errors=True)
            out.append(f"{d.name}: removed ({size}; {ws} is gone)")
    return out
