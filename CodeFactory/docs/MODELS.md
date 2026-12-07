# Models per run, local models, and self-healing

This page is the design for three things: choosing a model for each stage when a run starts, running a stage on
a local model in LM Studio, and noticing and recovering from a stuck agent. The code is in
`scripts/cf/models.py` (profiles and LM Studio), `scripts/cf/watchdog.py` (stuck detection), and
`scripts/cf/agents.py` (where they meet). The operator's walkthrough is in the
[skill](../skills/code-factory/SKILL.md).

## 1. The master session is not a stage

The session that starts the factory runs on the model the human selected for it. That model orchestrates the
run. The factory never changes it. This is enforced in the code: a run profile only accepts names from the
stage list (`intake`, `spec`, `build`, `specialists`, `review`, `review.<reviewer>`), and the master is not in
that list. A test checks that `master` is refused.

## 2. Model specs

A stage runs on one of two kinds of spec:

| Spec | Meaning | Where it is listed |
|---|---|---|
| `claude-opus-5-5` (any id) | a Claude model, run with `claude -p --model <id>` | `models.claude` in the config |
| `local:<key>` | a model installed in LM Studio, run through its Anthropic-compatible endpoint | `lms ls` (`factory.py models`) |

Local runs use LM Studio's Anthropic-compatible endpoint, documented at
[lmstudio.ai/docs/integrations/claude-code](https://lmstudio.ai/docs/integrations/claude-code) and
[lmstudio.ai/docs/developer/anthropic-compat](https://lmstudio.ai/docs/developer/anthropic-compat). The child
process gets `ANTHROPIC_BASE_URL` (the server root, `http://localhost:1234`) and `ANTHROPIC_AUTH_TOKEN`. The real
`ANTHROPIC_API_KEY` is removed from the child's environment, so it is never sent to the local server. The
master's environment is not changed.

## 3. The run profile

`factory.py profile set stage=model …` writes `queue/run-profile.json`. The file is local to the machine and
ignored by git. Resolution for each stage is:

1. the profile's entry for the stage (`review.code`);
2. the profile's entry for its group (`review` covers every reviewer);
3. the model in the config for that stage or reviewer.

An explicit `run <job> --model` beats the profile. `profile clear` removes the file. `profile set` checks that a
local model is installed before it writes anything.

## 4a. An external local server (omlx and similar)

Set `models.local.provider` to `"external"` to use a server the human runs and loads models into, instead of
LM Studio. The server must serve the Anthropic Messages API (`/v1/messages`) and list models on `/v1/models`.
The factory then never calls `lms`: `models` and `profile set` use the ids from `/v1/models`, `doctor` checks that
the server answers, and a stage fails with a clear error when its model is not listed. Loading and unloading is
left to the human. Set `base_url` (for example `http://127.0.0.1:8000`) and `auth_token_env`, the name of an
environment variable that holds the key, so no key sits in a config file. Set `context_length` and
`auto_compact_window` to values the server really supports, and keep the server to one request at a time.

## 4b. Agent environment and revise rounds

- `runner.env` (optional, a map of names to values) is added to every agent's environment, local and Claude. Use
  it for a project's own switches, for example `{"DOOMAIL_SKIP_INTEGRATION": "1"}` so a plain test run skips suites
  that need a mail server. The config wins over the shell.
- A revise round with two or more `- [must]` findings in the latest `review-*.md` files starts one coder per
  finding (`revise-code-1`, `revise-code-2`, ...), run one after the other in the job's worktree, each reporting in
  `build/revise-code-<k>.md`. `revise.max_coders` (default 5) caps them; the rest are grouped onto the last coder.
  With no such findings (a failed gate, a human's feedback) one coder runs, as before.

## 4. Loading local models

Before a local stage runs, `models.local_turn` takes the LM Studio lock (`queue/lmstudio.lock`) and calls
`LMStudio.ensure_loaded`:

- if the wanted model is already loaded, nothing is unloaded or loaded;
- otherwise every other loaded model is unloaded (`lms unload <identifier>`), and then the wanted one is loaded
  (`lms load <key> -y`);
- after the load, the controller checks that LM Studio reports the model as loaded, and refuses the stage if not.

`models.local.unload_others` in the config can be set to `false` to keep other
loaded models. The default follows the rule the run was designed around: one model at a time.

The lock is held for the whole local run, so local stages run one at a time. This is the consequence of one
loaded model: a swap cannot happen under a running agent. Claude stages do not take the lock, so they run in
parallel with a local stage. A Claude stage does not unload the local model.

## 5. Self-healing: is the agent really stuck?

The watchdog (`watchdog.run_watched`) polls each agent every `self_heal.poll_s` seconds and asks one question:
is this run making progress? Four signals count as progress:

- the CPU time of the agent's whole process tree (a test run or a build inside the agent is work);
- the git state of its worktree (HEAD and `git status`);
- the files in its job folder (outputs written, round files);
- the agent's session transcript (`~/.claude/projects/<worktree>/*.jsonl`): an agent that reads code and thinks, one model request after another with no edit yet, uses almost no CPU and changes no file, but its transcript grows with every tool call. Without this signal such a run was killed as stuck after `stuck_after_s`.

The decision (`watchdog.Watch.check`):

| Condition | Verdict |
|---|---|
| any signal moved since the last poll | ACTIVE |
| silent for less than the limit (`stuck_after_s`, or `local_stuck_after_s` for a local model) | ACTIVE |
| silent past the limit, first time | SUSPECT, check again |
| still silent after `confirm_s` more | STUCK: kill the process group and retry |
| running longer than `max_run_s`, whatever it does | STUCK |
| local model, silent past its limit, and the LM Studio server does not answer | STUCK at once |

The two-step check (SUSPECT, then STUCK) is there so one quiet poll does not kill a working agent.

**What it cannot see.** A local model does its generation inside LM Studio, not in the agent's process. The
CPU signal of the agent's tree is therefore quiet while a local model is thinking. For that reason local runs
have a longer limit (`local_stuck_after_s`, 30 minutes by default), and the server health check is used only
when the run is already silent. If local runs are killed too early, raise that limit first.

**Recovery.** A STUCK run is killed and retried, up to `self_heal.max_retries` times (2 by default), on
`self_heal.fallback_model` if one is set. Every stuck attempt goes to `jobs/<id>/logs/self-heal.log`. When every
attempt is stuck, the stage raises `StuckAgent`, and the job moves to NEEDS_HUMAN with the note
`self-heal gave up: …`. A non-zero exit is not treated as stuck. It fails the stage at once, as before.

## 6. Settings

| Key | Default | Meaning |
|---|---|---|
| `models.claude` | the four Claude models | the Claude ids a profile may name |
| `models.local.command` | `lms` | the LM Studio CLI |
| `models.local.base_url` | `http://localhost:1234` | the LM Studio server |
| `models.local.unload_others` | `true` | unload the other loaded models before loading a local one |
| `self_heal.enabled` | `true` | watch agents and retry stuck ones |
| `self_heal.poll_s` | `15` | seconds between checks |
| `self_heal.confirm_s` | `60` | how long a silence must last after SUSPECT before STUCK |
| `self_heal.stuck_after_s` | `900` | silence before a Claude run is suspect |
| `self_heal.local_stuck_after_s` | `1800` | silence before a local run is suspect |
| `self_heal.launch_grace_s` | `300` | a run that used almost no CPU (under `launch_min_cpu_s`, `0.3` s) and changed nothing this long after it started never got going: it is stuck at once. `0` turns the rule off |
| `self_heal.max_run_s` | `5400` | longest a single run may take (the factory config of the maintainer sets `10800` for large local builds) |
| `self_heal.max_retries` | `2` | retries after a stuck run |
| `self_heal.fallback_model` | `""` | model used on the retries after a stuck first attempt (a Claude model or `local:<key>`; empty: same model). Set it so a hang is not repeated on the same model: `config set self_heal.fallback_model claude-opus-5-5` |

`self_heal.enabled` and `self_heal.stuck_after_s` can be changed with `config set`.

## 7. Limits, stated plainly

- Stuck detection is a set of observable signals, not a judgment about the agent's reasoning. A long silent
  generation with no file writes and no CPU looks the same as a hang, until the limit passes.
- The LM Studio side of a local run is observed only through its health endpoint and the model's load state.
  The factory cannot see a generation in progress.
- The lock serialises local stages. Two local models cannot be used at the same time on one LM Studio instance.
- `lms ps --json` is read for the loaded model's `modelKey` or `identifier`. The field names were checked against
  an empty list, not against a loaded model, so the first real load is the test of that parsing.

## Stuck-run snapshots

When a run turns SUSPECT, and again just before it is killed, the watchdog writes a snapshot next to the run's log, `<log>.snapshot.txt`: the process tree with states, its network connections (`lsof`) and a 2-second stack `sample` of the root process. A run that hung at launch (an unanswered permission prompt, a blocked network call) then leaves evidence of what it waited on. Snapshots are best effort: a failing tool is noted in the file and never stops the watchdog.

## 4c. Auto-split of oversized specs, and scratch logs

**Auto-split** (`scripts/cf/autosplit.py`, config `auto_split`: `enabled` true, `max_criteria` 8, `criteria_per_part` 4).
When the spec writer's `spec.md` has more than `max_criteria` acceptance criteria, the job is not built. The factory cuts
the criteria into consecutive, balanced parts, creates one GitHub issue per part from the spec's own text (goal,
platform rules, the part's criteria in full, test plan, out of scope), chains them with `Parent: #N` and
`Depends on: #prev`, queues them as P0 at the top of the queue, and turns the original issue into an epic (tracking
list in its body, `epic` label). The job goes to `WAITING_CHILDREN` and completes when every part is complete. No
person reviews the split. A part is never split again. If creating the issues fails halfway, a retry continues where it
stopped and creates no duplicates.

**Scratch logs.** Agents write command output to `.factory-logs/` inside the worktree. The gate ignores that folder and
files named `build-*.txt` and `build-*.log`, so a log left in the worktree root no longer fails the gate as
"uncommitted changes".

**HIGH risk.** `intake.high_risk_needs_human` (default true) stops a HIGH-risk job for a person before the spec. Set it
to false to let the job go on. Auto-merge is separate and still capped by `auto_merge.max_risk`.
