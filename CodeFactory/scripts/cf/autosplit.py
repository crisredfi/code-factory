"""Auto-split: a spec too big for one job becomes a chain of small issues, and the job becomes their epic.

Jobs with a dozen acceptance criteria did not converge (two weeks on one, a 2 h round and stalled gates on
another). So when a spec has more than `auto_split.max_criteria` criteria, the factory does not build it. It
cuts the criteria into consecutive parts of about `criteria_per_part`, writes one issue per part from the
spec's own text, links them with `Parent:` and `Depends on:` lines, queues them as P0 at the top, and turns
the original issue into an epic that tracks them. No person reviews the split. Nothing is guessed: every
issue body is built from the spec.md the spec writer already produced."""
from __future__ import annotations

import json
import math
import re
import tempfile

from . import github, queue, state, util
from .util import FactoryError

DEFAULTS = {"enabled": True, "max_criteria": 8, "criteria_per_part": 4}
ITEM = re.compile(r"^- \[ \] ")
AC_ID = re.compile(r"^- \[ \] \**(AC-\d+)")
CONTEXT_HEADINGS = ("platform",)  # "Platforms", "Platform rules the criteria depend on"


def settings(cfg: dict) -> dict:
    return {**DEFAULTS, **cfg.get("auto_split", {})}


def sections(doc: str) -> dict[str, str]:
    """spec.md split on its `## ` headings: heading text -> body."""
    out: dict[str, list[str]] = {}
    current = None
    for line in doc.splitlines():
        if line.startswith("## "):
            current = line[3:].strip()
            out[current] = []
        elif current is not None:
            out[current].append(line)
    return {k: "\n".join(v).strip() for k, v in out.items()}


def criteria(section: str) -> list[tuple[str, str]]:
    """(id, full text with continuation lines) for each `- [ ] AC-n:` item of the acceptance criteria section."""
    items: list[list[str]] = []
    for line in section.splitlines():
        if ITEM.match(line):
            items.append([line])
        elif items:
            items[-1].append(line)
    out = []
    for lines in items:
        m = AC_ID.match(lines[0])
        out.append((m.group(1) if m else f"AC-{len(out) + 1}", "\n".join(lines).rstrip()))
    return out


def chunks(items: list, per_part: int) -> list[list]:
    """Consecutive, balanced groups of at most `per_part` (12 criteria at 4 per part -> 4, 4, 4)."""
    k = max(2, math.ceil(len(items) / max(1, per_part)))
    base, extra = divmod(len(items), k)
    out, i = [], 0
    for n in range(k):
        size = base + (1 if n < extra else 0)
        out.append(items[i:i + size])
        i += size
    return [c for c in out if c]


def needs_split(st: dict, cfg: dict, spec: str) -> bool:
    s = settings(cfg)
    if not s["enabled"] or st.get("parent"):  # a part of a split is never split again
        return False
    return len(criteria(sections(spec).get("Acceptance criteria", ""))) > s["max_criteria"]


def part_body(parent: int, i: int, k: int, secs: dict[str, str], part: list[tuple[str, str]],
              others: list[str], prev: int | None) -> str:
    ids = ", ".join(a for a, _ in part)
    lines = [f"Parent: #{parent} · part {i} of {k}"]
    if prev:
        lines.append(f"Depends on: #{prev}")
    lines += ["", "## Goal", secs.get("Goal", "(see the parent issue)"), "",
              f"This part covers {ids}. The other parts of #{parent} cover {', '.join(others) or 'nothing else'}.", ""]
    for name, body in secs.items():
        if name.lower().startswith(CONTEXT_HEADINGS) and body:
            lines += [f"## {name}", body, ""]
    lines += ["## Acceptance criteria", *[text for _, text in part], ""]
    if secs.get("Test plan"):
        lines += ["## Test plan", "Write the tests for this part's criteria only.", secs["Test plan"], ""]
    lines += ["## Out of scope", secs.get("Out of scope", "").strip(),
              f"- The criteria of the other parts of #{parent}.",
              f"- Work already merged for #{parent}" + (f", including part #{prev} and the parts before it" if prev else "")
              + ". Check git log and grep first; do not repeat it, build only what is missing.", ""]
    return "\n".join(lines)


def _epic_body(old: str, numbers: list[int], titles: list[str]) -> str:
    tracking = "\n".join(f"- [ ] #{n} {t}" for n, t in zip(numbers, titles))
    return (f"> **Now an epic.** The spec for this issue was too big for one job, so the factory split it into the "
            f"parts below and tracks them here. The factory does not build this issue itself.\n\n"
            f"## Tracking\n{tracking}\n\n---\n\n{old}")


def _put_on_top(numbers: list[int]) -> None:
    rows = state.load_index()["jobs"]
    low = min((r["queue_pos"] for r in rows.values()), default=1)
    for i, n in enumerate(numbers):
        st = state.load_state(f"issue-{n}")
        st["priority"], st["queue_pos"] = "P0", low - len(numbers) + i
        state.save_state(st)
    state.render_board()


def split(st: dict, cfg: dict, spec: str) -> str:
    """Create the part issues, queue them on top and turn the parent into an epic. Returns the history note."""
    s = settings(cfg)
    secs = sections(spec)
    acs = criteria(secs.get("Acceptance criteria", ""))
    parts = chunks(acs, s["criteria_per_part"])
    title = st["title"]
    labels = [l for l in st.get("labels", []) if not l.startswith(("factory", "epic"))] + [cfg["github"]["queue_label"]]
    made = st.setdefault("autosplit", [])  # kept across retries, so a failure halfway never creates duplicates
    titles = [f"{title} (part {i} of {len(parts)})" for i in range(1, len(parts) + 1)]
    for i, part in enumerate(parts, 1):
        if i <= len(made):
            continue
        others = [a for j, p in enumerate(parts, 1) if j != i for a, _ in p]
        body = part_body(st["issue"], i, len(parts), secs, part, others, made[-1] if made else None)
        try:
            made.append(github.create_issue(cfg, titles[i - 1], body, labels))
        except FactoryError as e:
            state.save_state(st)
            raise FactoryError(f"auto-split created {len(made)} of {len(parts)} issues, then failed: {e}") from e
        state.save_state(st)
    base = st.get("url", "").rsplit("/", 1)[0]
    issues = [{"number": n, "title": t, "url": f"{base}/{n}", "labels": labels, "comments": [], "author": None,
               "body": part_body(st["issue"], i, len(parts), secs, p,
                                 [a for j, q in enumerate(parts, 1) if j != i for a, _ in q], made[i - 2] if i > 1 else None)}
              for i, (n, t, p) in enumerate(zip(made, titles, parts), 1)]
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        json.dump(issues, f)
    queue.sync(cfg, from_file=f.name)
    _put_on_top(made)
    try:  # the parent becomes an epic on GitHub; a failure here must not undo the split
        old = util.gh("issue", "view", str(st["issue"]), "--json", "body", "--jq", ".body", *github._in_repo())
        util.gh("issue", "edit", str(st["issue"]), "--body", _epic_body(old.rstrip("\n"), made, titles),
                "--add-label", "epic", *github._in_repo())
    except FactoryError:
        pass
    st["children"] = list(made)
    return (f"spec has {len(acs)} acceptance criteria (limit {s['max_criteria']}): auto-split into "
            f"{', '.join('#' + str(n) for n in made)}; this issue is now an epic")
