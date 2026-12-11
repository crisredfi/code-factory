# CodeFactory

A queue-driven pipeline that turns GitHub issues labelled `factory` into draft pull requests, checks
them with a deterministic gate and reviewers, and either marks them ready to merge or hands them to a
human. v2: the intake chooses reviewers, the builder chooses specialists or splits work into
sub-issues, and an editable dashboard runs the factory.

- Brief and decisions: [docs/PROMPT.md](docs/PROMPT.md)
- States, gates and rounds: [docs/STATES.md](docs/STATES.md)
- Models per run, local models in LM Studio, and self-healing: [docs/MODELS.md](docs/MODELS.md)
- Worked examples of every file a job writes: [examples/](examples/README.md)
- What the factory comments on GitHub, and how: [docs/COMMENTS.md](docs/COMMENTS.md)
- The procedure Claude follows: [skills/code-factory/SKILL.md](skills/code-factory/SKILL.md)

## Layout

```
CodeFactory/               the generic factory: code, agents, templates, skill. Shared by every project.
  INSTALL.md               install guide: onboard a project, checks, first run
  install.sh               onboards a project: detects its stack, generates its factory/ folder
  templates/project-config.json   the defaults each project's factory/factory.config.json starts from
  scripts/install.py       the installer (logic in cf/install.py)
  scripts/factory.py       the controller's entry point (thin); the logic is in the cf/ package
  scripts/cf/              one job per module: paths, model, util, config, state, reviewers,
                           gate, decide, agents, github, lifecycle, steps, queue, report, api, cli, install
  docs/COMMENTS.md         what the factory posts on GitHub, where, and in what format
  docs/MODELS.md           models per run, local models (LM Studio), self-healing
  templates/checks/        checks.sh templates per stack: ios, macos, swift, android, node, python, go, rust, generic
  dashboard/index.html     the editable dashboard, served by `factory.py serve`
  agents/                  one markdown file per agent (intake, spec-writer, builder,
                           reviewer-*, ios/backend/os/test engineers)
  skills/code-factory/     the skill that drives the factory from Claude Code
  examples/                worked job folders and example comments; tests check them against the code
  tests/test_factory.py    unit, git-gate and API tests
  tests/test_models.py     run profiles, LM Studio loading, retries (fake lms and claude)
  tests/test_watchdog.py   stuck detection, with a fake clock and real processes
  tests/test_examples.py   runs the real parsers over examples/
```

## Setup (once per project)

The factory is generic. Each project keeps its own settings and gate, so onboarding a project is one command:

```bash
CodeFactory/install.sh /path/to/project
```

It detects the stack (iOS, macOS, Swift package, Android, Node, Python, Go, Rust), generates the project's
`factory/` folder (`factory.config.json`, `checks.sh` for that stack only, a `bin/factory` wrapper) and links
the agents and the skill into the project's `.claude/`. Review the generated files, commit `factory/`, then:

```bash
/path/to/project/factory/bin/factory doctor
```

The full procedure is in [INSTALL.md](INSTALL.md).

## Daily use

From the project (or from any folder under it), run the project's own controller:

```bash
factory/bin/factory serve --port 8765   # open http://127.0.0.1:8765
factory/bin/factory sync
factory/bin/factory tick                # start jobs, step active jobs
```

Each project's queue, jobs and board are in its `factory/.state/` folder, which is not committed. A factory
run without a project folder uses the legacy layout in `CodeFactory/` itself.

Everything the dashboard can do is also a command. In the dashboard you can:
- reorder the queue with ▲ ▼ and change a job's priority;
- toggle a job's reviewers with the chips (code always runs);
- step a job now, merge a MERGE_PENDING PR, approve or cancel a split, send feedback, reject, or move a job by hand;
- edit the settings: parallel jobs, subtasks, rounds, default reviewers, auto-merge.

Every action that touches GitHub or moves a job asks for confirmation first.

## GitHub labels and issue conventions

| Label or text | Meaning |
|---|---|
| `factory` | put the issue in the queue |
| `priority:P0` … `priority:P3` | queue priority (default P2) |
| `factory:ui-review`, `factory:ux-review` | run the UI or UX reviewer for this issue |
| `factory:skip` | ignore this issue |
| `Parent: #n` in the body | a sub-issue created from a split; waits for its parent's split |
| `Depends on: #n, #m` in the body | not started until those issues are COMPLETE |

## Safety defaults

- Auto-merge is **off**. A job that passes review waits in MERGE_PENDING until someone merges it.
- Sub-issues are drafts until a human approves the split in the dashboard or with `split <job> approve`.
- The gate runs the base checkout's `factory/checks.sh`, not the branch's copy, and fails any branch that
  changes protected paths.
- The dashboard binds to 127.0.0.1 only.
- The factory never deploys, and never pushes to the base branch.

## Known limits (v2)

- Runner is the `claude` CLI in print mode. Other runners need an adapter.
- Cost and token tracking is not built yet (the reference design reads Claude Code transcripts for it).
- Merging does not sync the branch with the base first. A branch behind the base needs a human.
- `tick` runs in the foreground from the terminal; the dashboard starts it in the background.
- NEEDS_INFO is picked up by `sync` (run it, or let `tick` run it). An answer from the issue author or a trusted commenter sends the job back to INTAKE.

## Tests

```bash
python3 -m unittest discover -s CodeFactory/tests -v
```

The suite covers the queue, reviewer selection, intake and spec gates, plan validation, split and
sub-issue flow, a real git worktree and gate run on a local bare remote, review loops, human feedback,
rejection, parent reconciliation, and the HTTP API.
