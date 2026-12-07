#!/usr/bin/env python3
"""Read-only live view of one factory job: python3 CodeFactory/scripts/watch.py issue-566 [-n 10] [-f]

Shows: state, factory processes, worktree changes, the builder's last actions (local time),
the tail of its newest test log, and the model server's last line. Changes nothing.
-f repeats every 30 s."""
import glob, json, os, subprocess, sys, time
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKTREES = "/Users/crisredfi/dev/doomail-worktrees"


def sh(cmd):
    return subprocess.run(cmd, shell=True, capture_output=True, text=True).stdout


def local(ts):
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().strftime("%H:%M:%S")
    except Exception:
        return "--:--:--"


def show(job, n):
    now = datetime.now()
    print(f"=== {job}  {now:%H:%M:%S} ===")
    try:
        st = json.load(open(f"{ROOT}/jobs/{job}/state.json"))
        print(f"state: {st.get('state')}  round: {st.get('round')}")
    except Exception as e:
        print(f"state: unreadable ({e})")
    heal = f"{ROOT}/jobs/{job}/logs/self-heal.log"
    if os.path.exists(heal) and os.path.getsize(heal):
        print("self-heal log (last 2):", *open(heal).read().strip().splitlines()[-2:], sep="\n  ")
    else:
        print("self-heal: no entries")

    print("\n-- processes --")
    procs = sh("ps -axo pid,etime,command | grep -E 'factory.py (step|tick)|claude -p|xcodebuild|swift test|swift-test|swift-build|swiftlint|make ' | grep -v grep")
    print("\n".join(l[:160] for l in procs.strip().splitlines()) or "none (no gate/test processes)")

    wt = f"{WORKTREES}/{job}"
    print("\n-- worktree changes (builder files only) --")
    ch = sh(f"git -C {wt} status --short | grep -v '.claude/\\|factory-logs'").strip()
    print(ch or "none yet")

    print(f"\n-- last {n} actions of the newest agent session in this worktree (builder OR reviewer; local time) --")
    files = sorted(glob.glob(os.path.expanduser(f"~/.claude/projects/-Users-crisredfi-dev-doomail-worktrees-{job}/*.jsonl")), key=os.path.getmtime)
    if files:
        acts = []
        for line in open(files[-1]):
            try:
                r = json.loads(line)
            except Exception:
                continue
            c = (r.get("message") or {}).get("content")
            if isinstance(c, list):
                for b in c:
                    if b.get("type") == "tool_use":
                        i = b.get("input", {})
                        what = i.get("command") or i.get("file_path") or i.get("pattern") or i.get("description") or ""
                        acts.append((local(r.get("timestamp", "")), b["name"], " ".join(str(what).split())[:130]))
        for a in acts[-n:]:
            print(*a)
        age = int(time.time() - os.path.getmtime(files[-1]))
        step_alive = "factory.py step" in procs or "factory.py tick" in procs
        live = step_alive and age < 180
        print(f"(transcript last written {age}s ago; " + ("an agent is working" if live else
              "the factory step is running but the agent has been quiet" if step_alive else
              "no factory step is running: this is history") + ")")
    else:
        print("no builder transcript yet")

    print("\n-- newest test/lint log in worktree --")
    logs = sorted(glob.glob(f"{wt}/.factory-logs/*"), key=os.path.getmtime)
    if logs:
        print(os.path.basename(logs[-1]), f"({int(time.time() - os.path.getmtime(logs[-1]))}s ago)")
        print("\n".join(l[:160] for l in sh(f"tail -6 '{logs[-1]}'").splitlines()))
    else:
        print("none")

    print("\n-- model server --")
    print(sh("tail -1 ~/.omlx/logs/server.log").strip()[:200])


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if a not in ("-f",)]
    n = 8
    if "-n" in args:
        k = args.index("-n"); n = int(args[k + 1]); del args[k:k + 2]
    if not args:
        sys.exit(__doc__)
    job = args[0]
    while True:
        show(job, n)
        if "-f" not in sys.argv:
            break
        time.sleep(30)
        print("\n" * 2)
