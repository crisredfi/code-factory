"""Dashboard server: serves dashboard/index.html and a small JSON API on 127.0.0.1.

Long work (stepping a job, ticking) is started as a detached `factory.py` process, so the page never blocks.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import config, github, lifecycle, paths, queue, reviewers, state
from .model import COLUMNS, ACTIVE
from . import util
from .util import FactoryError, first_word, section


STEP_NAMES = ["Intake", "Spec", "Build", "Gate", "Review", "Merge"]
BEFORE_SPEC = {"QUEUED", "INTAKE", "NEEDS_INFO"}
BEFORE_BUILD = BEFORE_SPEC | {"SPEC"}
PAST_REVIEW = {"MERGE_PENDING", "COMPLETE"}


def _read(st: dict, rel: str) -> str:
    try:
        return state.read_doc(st["job_id"], rel)
    except (OSError, FactoryError):
        return ""


def _running(st: dict) -> bool:
    """A run is live when a log in this job's folder was written in the last two minutes."""
    d = state.job_dir(st["job_id"]) / "logs"
    try:
        newest = max((p.stat().st_mtime for p in d.glob("*.log")), default=0)
    except OSError:
        return False
    return time.time() - newest < 120


def _gate_of(st: dict, n: int):
    doc = _read(st, f"round-{n}/checks.md")
    if not doc:
        return None
    verdict = first_word(util.field(doc, "GATE"))
    lines = [ln.strip()[2:] for ln in section(doc, "Summary").splitlines() if ln.strip().startswith("- ")]
    return verdict, (lines[0] if lines else "")


def attempts(st: dict) -> dict:
    """Every attempt each stage made, round by round, kept after a later round passes. Read from the files
    and the history, so a failed round stays visible when the retry succeeds."""
    out = {"Build": [], "Gate": [], "Review": []}
    for n in range(1, (st.get("round") or 0) + 1):
        g = _gate_of(st, n)
        if g:
            verdict, detail = g
            out["Gate"].append({"round": n, "status": "done" if verdict == "PASS" else "failed", "verdict": verdict,
                                "detail": detail or verdict.lower(), "file": f"round-{n}/checks.md"})
            out["Build"].append({"round": n, "status": "done", "detail": "built; gate ran", "file": "build.md"})
        rd = state.job_dir(st["job_id"]) / f"round-{n}"
        if rd.exists():
            for f in sorted(rd.glob("review-*.md")):
                v = first_word(util.field(f.read_text(), "VERDICT"))
                name = f.stem.removeprefix("review-")
                out["Review"].append({"round": n, "status": "done" if v == "PASS" else "failed", "verdict": v,
                                      "name": name, "detail": f"{name}: {v or 'no verdict'}",
                                      "file": f"round-{n}/{f.name}"})
    for h in st.get("history", []):
        if h["note"].startswith("builder blocked"):
            out["Build"].insert(0, {"round": None, "status": "failed", "detail": h["note"][:160], "file": "build.md"})
    return out


def progress(st: dict) -> dict:
    """One status per stage, the attempts behind it, and the reason a human should read first.

    Statuses: pending (not reached), active (running now), waiting (needs an outside action),
    done (passed), failed (stopped here). Built only from the job's state and files, never from logs.
    """
    s = st["state"]
    build_doc = _read(st, "build.md")
    build_status = first_word(util.field(build_doc, "STATUS")) if build_doc else ""
    gate = st.get("gate")
    rnd = st.get("round") or 0
    att = attempts(st)
    reviews = {}
    try:
        for f in sorted(state.round_dir(st).glob("review-*.md")):
            reviews[f.stem] = first_word(util.field(f.read_text(), "VERDICT"))
    except OSError:
        pass

    def status(stage: str) -> tuple[str, str]:
        if stage == "Intake":
            if s == "QUEUED": return "pending", ""
            if s == "INTAKE": return "active", ""
            if s == "NEEDS_INFO": return "waiting", "waiting for the author on the issue"
            return "done", ""
        if stage == "Spec":
            if s in BEFORE_SPEC: return "pending", ""
            if s == "SPEC": return "active", ""
            return "done", ""
        if stage == "Build":
            if s in BEFORE_BUILD: return "pending", ""
            if s == "BUILD": return "active", ""
            if s == "NEEDS_HUMAN" and build_status == "BLOCKED": return "failed", "builder blocked"
            if s == "NEEDS_HUMAN" and gate is None: return "failed", "build did not reach the gate"
            return "done", ""
        if stage == "Gate":
            if gate == "PASS" or s in PAST_REVIEW or s == "REVIEW": return "done", "passed"
            if gate == "FAIL":
                if s == "BUILD" and st.get("phase") == "revise":
                    return "failed", f"failed in round {rnd - 1}; builder retrying in round {rnd}"
                return "failed", f"failed in round {rnd}"
            return "pending", ""
        if stage == "Review":
            if any(v == "BLOCK" for v in reviews.values()): return "failed", "BLOCK"
            if s == "REVIEW": return "active", ""
            if s in PAST_REVIEW: return "done", ""
            return "pending", ""
        if stage == "Merge":
            if s == "MERGE_PENDING": return "waiting", "ready to merge"
            if s == "COMPLETE": return "done", ""
            return "pending", ""
        return "pending", ""

    steps = []
    for name in STEP_NAMES:
        st_status, detail = status(name)
        steps.append({"name": name, "status": st_status, "detail": detail, "attempts": att.get(name, [])})

    reason = ""
    if s in {"NEEDS_HUMAN", "NEEDS_INFO", "SPLIT_REVIEW", "REJECTED"}:
        if build_status == "BLOCKED":
            reason = section(build_doc, "Blocked")
        if not reason and gate == "FAIL":
            reason = section(_read(st, f"round-{st['round']}/checks.md"), "Summary")
        if not reason and st.get("history"):
            reason = st["history"][-1]["note"]
    reason = " ".join(reason.split())[:600]
    return {"steps": steps, "reason": reason, "rounds": _rounds(st, att)}


def _review_default(n: int, current: int, here: bool, st: dict, gate) -> str:
    """Reviewers only run after a PASS gate. A failed gate skips them; that is not a missing record."""
    if gate and gate["verdict"] != "PASS":
        return "skipped"
    if n < current:
        return "unknown"
    return "running" if here and st["state"] == "REVIEW" and gate else "pending"


def _rounds(st: dict, att: dict) -> list[dict]:
    """One row per round, like the original factory's card: the build, the gate, then each reviewer.
    A round's row stays as it was decided, so a failed round stays red after a retry passes."""
    current = st.get("round") or 0
    live = st["state"] in ACTIVE
    rows = []
    for n in range(1, current + 1):
        gate = next((a for a in att["Gate"] if a["round"] == n), None)
        reviews = {a["name"]: a["verdict"] for a in att["Review"] if a["round"] == n}
        here = n == current and live  # this is the round the job is working on now
        if gate:
            build, gate_cell = "done", gate["verdict"]
        elif here and st["state"] == "BUILD":
            build, gate_cell = "running", "pending"
        elif n < current:  # a later round exists, so this one was built; its gate file is no longer on disk
            build, gate_cell = "done", "unknown"
        else:
            build, gate_cell = "pending", "pending"
        rows.append({
            "round": n,
            "build": build,
            "gate": gate_cell,
            "reviews": {name: reviews.get(name, _review_default(n, current, here, st, gate))
                        for name in st.get("reviewers", [])},
        })
    return rows


def _web_url(url):
    """Only a real https link is a link on the card; anything else is text and not clickable."""
    return url if isinstance(url, str) and url.startswith("https://") else None


def _clock(iso: str) -> str:
    try:
        t = dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return t.astimezone().strftime("%H:%M")
    except (TypeError, ValueError):
        return ""


def next_action(st: dict, cfg: dict, sched: dict) -> str:
    """One sentence on what happens next for this job, so a person never has to guess."""
    s = st["state"]
    rnd = st.get("round") or 0
    lim = st.get("round_limit") or 0
    err = st.get("last_error")
    when = f" Next tick {_clock(sched['next_at'])}." if sched.get("next_at") and _clock(sched["next_at"]) else ""
    if s == "QUEUED": return "Queued: starts when a slot is free."
    if s == "NEEDS_INFO": return "Waiting for the author to answer the questions on the issue."
    if s == "NEEDS_HUMAN": return "Needs you before it continues: read the reason, then send feedback, reject, or move it."
    if s == "SPLIT_REVIEW": return "Needs you: review the drafted sub-issues, then create or cancel them."
    if s == "MERGE_PENDING":
        return ("PR is open. Auto-merge is on, so it merges on the next tick." if cfg["auto_merge"]["enabled"]
                else "PR is open. Merge it when you are ready.")
    if s == "COMPLETE": return "Done: merged."
    if s == "REJECTED": return "Rejected."
    if s in ACTIVE:
        stage = {"INTAKE": "intake", "SPEC": "spec", "BUILD": "build", "REVIEW": "review"}[s]
        if err:
            limit = cfg.get("self_heal", {}).get("max_step_errors", 3)
            return (f"Error in {stage} (attempt {st.get('error_streak', 0)} of {limit}): {err['message']}. "
                    f"It retries on the next tick.{when}")
        if s == "BUILD" and st.get("phase") == "revise" and st.get("gate") == "FAIL":
            base = f"Gate failed in round {rnd - 1}. The builder is fixing it in round {rnd} of {lim}."
        elif s == "BUILD" and st.get("phase") == "revise":
            base = f"Reviewers asked for changes. The builder is fixing them in round {rnd} of {lim}."
        elif s == "BUILD":
            base = f"Builder working on round {rnd} of {lim}."
        elif s == "REVIEW":
            base = f"Reviewers are checking round {rnd} of {lim}."
        else:
            base = f"The {stage} stage is in progress."
        if _running(st):
            return base + " A run is live now."
        return base + f" No run is live; the next tick continues it.{when}"
    return ""


def job_view(st: dict, cfg: dict) -> dict:
    try:
        reviewer_list = reviewers.review_names(st, cfg)
    except FactoryError:
        reviewer_list = st.get("reviewers", [])
    keep = ["job_id", "issue", "title", "url", "priority", "queue_pos", "state", "parent", "children",
            "blocked_by", "risk", "scope", "round", "round_limit", "phase", "gate", "pr_url", "branch",
            "worktree", "labels", "reviewers_override", "updated_at", "answered", "notified"]
    view = {k: st.get(k) for k in keep}
    view["last_note"] = st["history"][-1]["note"] if st.get("history") else ""
    view["resumed_by_answer"] = view["last_note"] == "author answered the questions"
    view["reviewers"] = reviewer_list
    view.update(progress(st))
    view["pr_url"] = _web_url(st.get("pr_url"))
    view["next"] = next_action(st, cfg, queue.read_scheduler())
    view["error"] = st.get("last_error")
    view["timing"] = state.stage_timing(st)
    return view


def api_state(cfg: dict) -> dict:
    states = state.all_states()
    return {
        "columns": COLUMNS,
        "capacity": {"active": sum(1 for s in states if s["state"] in ACTIVE), "max": cfg["max_parallel_jobs"]},
        "config": {
            "max_parallel_jobs": cfg["max_parallel_jobs"], "max_parallel_subtasks": cfg["max_parallel_subtasks"],
            "max_rounds": cfg["max_rounds"], "reviewers_defaults": cfg["reviewers"]["defaults"],
            "reviewers_always": cfg["reviewers"]["always"], "auto_merge": cfg["auto_merge"],
            "target_repo": config.target_repo(cfg), "base_branch": cfg["github"]["base_branch"],
        },
        "scheduler": scheduler_status(cfg),
        "catalog": {
            "reviewers": {k: v["description"] for k, v in cfg["reviewers"]["catalog"].items()},
            "specialists": {k: v["description"] for k, v in cfg["agents"]["catalog"].items()},
        },
        "jobs": [job_view(s, cfg) for s in states],
    }


def safe_job(job_id: str) -> str:
    if not re.fullmatch(r"issue-\d+", job_id):
        raise FactoryError("bad job id")
    if not state.job_dir(job_id).exists():
        raise FactoryError(f"unknown job {job_id}")
    return job_id


def job_files(job_id: str) -> list[str]:
    d = state.job_dir(job_id)
    return sorted(str(p.relative_to(d)) for p in d.rglob("*")
                  if p.is_file() and p.suffix in {".md", ".json", ".log"} and p.name != ".lock")


LIVE_TAIL_LINES = 60


def job_running(job_id: str) -> bool:
    """A step holds the job lock while its agent runs, so a held lock means the job is running now."""
    try:
        with state.job_lock(job_id):
            return False
    except FactoryError:
        return True


def transcript_activity(worktree: str | None, limit: int = 40) -> tuple[list[str], int | None, str | None]:
    """The newest agent session transcript for a worktree, as short lines (agent text, tool calls, results).

    The agent runs with `claude -p`, so its log only fills when it exits. Its session transcript is written as it
    works, so this is the live view. Returns (lines, seconds since last write, transcript name)."""
    if not worktree:
        return [], None, None
    from . import watchdog
    folder = watchdog.transcript_dir(worktree)
    if folder is None or not folder.is_dir():
        return [], None, None
    files = sorted((f for f in folder.glob("*.jsonl") if f.is_file()), key=lambda f: f.stat().st_mtime)
    if not files:
        return [], None, None
    newest = files[-1]
    age = max(0, round(time.time() - newest.stat().st_mtime))
    with newest.open("rb") as fh:
        fh.seek(0, 2)
        fh.seek(max(0, fh.tell() - 262144))
        raw = fh.read().decode("utf-8", "replace").splitlines()[1:]  # the first line may start mid-record
    lines: list[str] = []
    for row in raw:
        try:
            event = json.loads(row)
        except ValueError:
            continue
        message = event.get("message") or {}
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for item in content:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "text" and event.get("type") == "assistant" and item.get("text", "").strip():
                lines.append("agent: " + " ".join(item["text"].split())[:200])
            elif item.get("type") == "tool_use":
                inp = item.get("input") or {}
                detail = inp.get("command") or inp.get("file_path") or inp.get("pattern") or inp.get("description") or ""
                lines.append(f"tool {item.get('name', '?')}: " + " ".join(str(detail).split())[:160])
            elif item.get("type") == "tool_result":
                text = item.get("content")
                if isinstance(text, list):
                    text = " ".join(str(x.get("text", "")) for x in text if isinstance(x, dict))
                first = " ".join(str(text or "").split())[:140]
                if first:
                    lines.append("  result: " + first)
    return lines[-limit:], age, newest.name


def job_live(job_id: str) -> dict:
    """What the drawer shows while a job runs: where it is, whether a step holds it, and the newest log's tail."""
    st = state.load_state(job_id)
    logs_dir = state.job_dir(job_id) / "logs"
    logs = sorted((p for p in logs_dir.glob("*.log") if p.is_file()), key=lambda p: p.stat().st_mtime) if logs_dir.is_dir() else []
    newest = logs[-1] if logs else None
    tail, age = [], None
    if newest is not None:
        age = max(0, round(time.time() - newest.stat().st_mtime))
        # the last 64 KB is enough for the last lines of any log, without reading a large file whole
        with newest.open("rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - 65536))
            tail = fh.read().decode("utf-8", "replace").splitlines()[-LIVE_TAIL_LINES:]
    running = job_running(job_id)
    activity, activity_age, transcript = transcript_activity(st.get("worktree")) if running else ([], None, None)
    return {"job_id": job_id, "state": st["state"], "phase": st.get("phase"), "round": st.get("round", 0),
            "running": running, "log": newest.name if newest else None,
            "log_age_s": age, "tail": tail,
            "activity": activity, "activity_age_s": activity_age, "transcript": transcript}


def spawn(args: list[str]) -> None:
    """Run `factory.py <args>` detached, so a click returns immediately."""
    subprocess.Popen([sys.executable, str(paths.ENTRY), *args], cwd=str(paths.PROJECT or paths.ROOT),
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


class Handler(BaseHTTPRequestHandler):
    server_version = "CodeFactory"

    def log_message(self, *a):
        pass

    def send_json(self, data, code=200):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        try:
            cfg = config.load()
            if url.path in {"/", "/index.html"}:
                body = paths.DASHBOARD.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                return self.wfile.write(body)
            if url.path == "/api/state":
                with state.LOCK:
                    return self.send_json(api_state(cfg))
            m = re.fullmatch(r"/api/job/([^/]+)/live", url.path)
            if m:
                return self.send_json(job_live(safe_job(m.group(1))))
            m = re.fullmatch(r"/api/job/([^/]+)/files", url.path)
            if m:
                return self.send_json({"files": job_files(safe_job(m.group(1)))})
            m = re.fullmatch(r"/api/job/([^/]+)/file", url.path)
            if m:
                job_id = safe_job(m.group(1))
                rel = urllib.parse.parse_qs(url.query).get("path", [""])[0]
                p = (state.job_dir(job_id) / rel).resolve()
                if state.job_dir(job_id).resolve() not in p.parents or not p.is_file():
                    raise FactoryError("not a job file")
                return self.send_json({"path": rel, "text": p.read_text(errors="replace")})
            self.send_json({"error": "not found"}, 404)
        except FactoryError as e:
            self.send_json({"error": str(e)}, 400)

    def do_POST(self):
        url = urllib.parse.urlparse(self.path)
        try:
            cfg = config.load()
            data = self.body()
            if url.path == "/api/sync":
                return self.send_json({"message": queue.sync(cfg)})
            if url.path == "/api/tick":
                spawn(["tick"])
                return self.send_json({"message": "tick started in the background"})
            if url.path == "/api/config":
                for k, v in data.items():
                    config.set_value(cfg, k, v)
                return self.send_json({"message": "saved", "config": api_state(config.load())["config"]})
            if url.path == "/api/move":
                return self.send_json({"message": lifecycle.move_job(safe_job(data["job"]), data["direction"])})
            m = re.fullmatch(r"/api/job/([^/]+)/(\w+)", url.path)
            if not m:
                return self.send_json({"error": "not found"}, 404)
            job_id, action = safe_job(m.group(1)), m.group(2)
            st = state.load_state(job_id)
            if action == "step":
                spawn(["step", job_id])
                return self.send_json({"message": f"{job_id} step started in the background"})
            if action == "priority":
                lifecycle.set_priority(job_id, data["priority"])
                return self.send_json({"message": f"{job_id} priority {data['priority']}"})
            if action == "reviewers":
                names = data.get("names")
                return self.send_json({"message": "reviewers: " + ", ".join(lifecycle.set_reviewers(job_id, cfg, names))})
            if action == "feedback":
                lifecycle.feedback_job(st, cfg, data.get("text", ""))
                return self.send_json({"message": f"{job_id} back to build"})
            if action == "reject":
                lifecycle.reject_job(st, cfg, data.get("reason", ""))
                return self.send_json({"message": f"{job_id} rejected"})
            if action == "merge":
                return self.send_json({"message": lifecycle.merge_job(st, cfg, dry=False)})
            if action == "split":
                if data.get("decision") == "cancel":
                    lifecycle.cancel_split(st)
                    return self.send_json({"message": "split cancelled"})
                return self.send_json({"message": lifecycle.approve_split(st, cfg, dry=False)})
            if action == "set":
                state.set_state(st, data["state"], data.get("note", "dashboard"), force=bool(data.get("force")))
                return self.send_json({"message": f"{job_id} -> {data['state']}"})
            self.send_json({"error": f"unknown action {action}"}, 404)
        except (FactoryError, KeyError, ValueError) as e:
            self.send_json({"error": str(e)}, 400)


def scheduler_status(cfg: dict) -> dict:
    """What the tick panel shows: is a tick running, when the last one ran and what it did, and when the next is due."""
    sc = queue.read_scheduler()
    enabled = cfg.get("scheduler", {}).get("enabled", True)
    next_at = sc.get("next_at") if enabled else None
    overdue = False
    if next_at:
        try:
            due = dt.datetime.fromisoformat(next_at.replace("Z", "+00:00"))
            overdue = not queue.tick_running() and (dt.datetime.now(dt.timezone.utc) - due).total_seconds() > 90
        except ValueError:
            overdue = False
    return {**sc, "enabled": enabled, "interval_s": cfg.get("scheduler", {}).get("interval_s", 300),
            "next_at": next_at, "running": queue.tick_running(), "overdue": overdue}


def _scheduler_loop(stop: threading.Event) -> None:
    """Run a tick every scheduler.interval_s seconds, so retries and handoffs happen without a manual tick."""
    last_clean = 0.0
    while not stop.is_set():
        cfg = config.load()
        sc = cfg.get("scheduler", {})
        interval = int(sc.get("interval_s", 300))
        every = int(sc.get("clean_every_s", 21600))
        if every and time.time() - last_clean >= every:
            last_clean = time.time()
            try:  # delete the checkouts of finished jobs, so they never pile up on the disk
                for line in lifecycle.clean_worktrees(cfg, dry=False):
                    print(f"[clean] {line}", flush=True)
            except Exception as e:
                print(f"[clean] failed: {e}", flush=True)
            age = sc.get("prune_older_than", "7d")
            if age:  # move COMPLETE and REJECTED jobs older than this off the board, so it stays readable
                try:
                    for line in lifecycle.prune_jobs(age, dry=False):
                        print(f"[prune] {line}", flush=True)
                except Exception as e:
                    print(f"[prune] failed: {e}", flush=True)
        if sc.get("enabled", True):
            try:
                queue.run_tick(cfg, dry=False, out=lambda m: print(f"[scheduler] {m}", flush=True))
            except Exception as e:  # keep the timer alive; the error is recorded in scheduler.json
                print(f"[scheduler] tick failed: {e}", flush=True)
            queue.write_scheduler(next_at=queue.iso_after(interval))
        else:
            queue.write_scheduler(next_at=None)
        stop.wait(interval)


def serve(port: int) -> None:
    stop = threading.Event()
    threading.Thread(target=_scheduler_loop, args=(stop,), daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"CodeFactory dashboard: http://127.0.0.1:{port}/  (scheduler on, Ctrl-C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        stop.set()
