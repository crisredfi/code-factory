# Install CodeFactory

The factory's code lives once, in `CodeFactory/`. Each project that uses it gets its own `factory/` folder,
made by one command. That folder holds the project's settings and its gate, so nothing project-specific is
kept in the factory itself.

- [1. Requirements](#1-requirements)
- [2. Onboard a project](#2-onboard-a-project)
- [3. What the install generates](#3-what-the-install-generates)
- [4. Review and commit](#4-review-and-commit)
- [5. Check the install](#5-check-the-install)
- [6. First run](#6-first-run)
- [7. Run it on a schedule (optional)](#7-run-it-on-a-schedule-optional)
- [8. Troubleshooting](#8-troubleshooting)
- [9. Uninstall a project](#9-uninstall-a-project)

## 1. Requirements

| Tool | Why | Check |
|---|---|---|
| Python 3.10 or newer | the controller (standard library only) | `python3 --version` |
| git 2.30 or newer | worktrees, one per job | `git --version` |
| GitHub CLI (`gh`), logged in | queue, PRs, sub-issues, merges | `gh auth status` |
| Claude Code CLI (`claude`) | runs the agents in print mode | `claude --version` |
| The project's own toolchain | the gate runs it (Xcode, Gradle, Node, Python, Go, Cargo) | see the generated `factory/checks.sh` |

The project must be a git repository with an `origin` remote on GitHub.

## 2. Onboard a project

From the factory's folder, point the installer at the project:

```bash
CodeFactory/install.sh /path/to/project            # detect the stack and generate factory/
CodeFactory/install.sh /path/to/project --dry-run  # first look: show what would be written
```

The installer detects the stack from the project's files and generates only the checks for that stack:

| Found in the project | Stack | Gate runs |
|---|---|---|
| `*.xcodeproj` with iPhone SDK | `ios` | `xcodebuild test` on a simulator, SwiftLint |
| `*.xcodeproj` for macOS only | `macos` | `xcodebuild test` on this Mac |
| `Package.swift` | `swift` | `swift build`, `swift test` |
| `gradlew` and `settings.gradle(.kts)` | `android` | `./gradlew testDebugUnitTest lintDebug` |
| `package.json` | `node` | `lint`, `typecheck`, `test`, `build`, those the package defines |
| `pyproject.toml`, `requirements.txt`, … | `python` | ruff, mypy, pytest, those installed |
| `go.mod` | `go` | `go vet`, `go test` |
| `Cargo.toml` | `rust` | `cargo test` |
| none of these | `generic` | a placeholder that fails until you write the checks |

Use `--stack <name>` to override the detection. Use `--force` to regenerate files that already exist; without
it, an existing `factory/` file is kept.

The installer also sets the base branch. It prefers `develop` when the project has one, then the remote's
default, then `main` or `master`. Check it in the generated config.

## 3. What the install generates

In the project:

```
factory/
  factory.config.json   the project's settings (commit it)
  checks.sh             the gate for this stack (commit it)
  bin/factory           runs this project's controller from anywhere (commit it)
  README.md             what the folder is (commit it)
  .gitignore            keeps .state/ out of git
  .state/               queue, jobs, board, locks; written on this machine only
.gitignore              gains .worktrees/ (one checkout per job)
.claude/skills/code-factory   link to the factory's skill
.claude/agents/*.md           links to the factory's agents
```

The `.claude` links are absolute, so they are for this machine. Do not commit them.

The gate treats `factory/checks.sh`, `factory/factory.config.json` and `factory/bin/factory` as protected: a
build that changes them fails. Those files change only through a commit you make yourself.

## 4. Review and commit

1. Read `factory/factory.config.json`. Check `github.repo`, `github.base_branch`, and `runner.extra_args`
   (the commands the agents may run).
2. Read `factory/checks.sh`. For an iOS project, check the scheme and the simulator name. Run it once by hand
   from the project root: `factory/checks.sh`. It must pass on the base branch before the factory uses it.
3. Commit `factory/` and the `.gitignore` change to the base branch yourself.
4. Create the GitHub labels (the installer prints the command; `--github-labels` runs it for you):

   ```bash
   gh label create factory --repo owner/name --color 0E8A16 --force
   ```

## 5. Check the install

```bash
factory/bin/factory doctor
```

Every line should say `ok`. Common failures:

| Line | Fix |
|---|---|
| `FAIL gh on PATH` | install `gh` and run `gh auth login` |
| `FAIL runner on PATH` | install the Claude Code CLI, or change `runner.command` |
| `FAIL checks script is executable` | `chmod +x factory/checks.sh` |
| `FAIL checks script is not the placeholder` | write the checks for a generic project (`generic` stack) |

The factory's own tests need neither GitHub nor Claude:

```bash
python3 -m unittest discover -s CodeFactory/tests -v
```

Settings can be changed from the command line too:

```bash
factory/bin/factory config get
factory/bin/factory config set max_parallel_jobs 3
factory/bin/factory config set reviewers.defaults code,security
```

Settings that are not in that list are edited in `factory/factory.config.json`.

## 6. First run


1. Label one small issue in the target repo with `factory`. Use a real but low-risk task.
2. Pull it into the queue:
   ```bash
   factory/bin/factory sync
   ```
3. Open the dashboard in a second terminal and leave it running:
   ```bash
   factory/bin/factory serve --port 8765
   ```
   Then open http://127.0.0.1:8765/.
4. Start the first tick from the dashboard's **Tick** button, or from the terminal:
   ```bash
   factory/bin/factory tick
   ```
   A tick starts queued jobs, then runs the active stage of each job. Run it again to move a job on.
   A job that needs you says so on its card.

Until you trust the reviewers, keep `auto_merge.enabled` false. Merge the first few PRs by hand, and
read their reviews first.

## 7. Run it on a schedule (optional)

To tick every 15 minutes on macOS, create a launchd agent for one project. Run `factory/bin/factory` from the
project, or set `CODEFACTORY_PROJECT` so the controller knows which project it serves. Replace the two paths:

```xml
<!-- ~/Library/LaunchAgents/com.codefactory.tick.plist -->
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.codefactory.tick</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/python3</string>
    <string>/path/to/code-factory/CodeFactory/scripts/factory.py</string>
    <string>tick</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict><key>CODEFACTORY_PROJECT</key><string>/path/to/project</string></dict>
  <key>WorkingDirectory</key><string>/path/to/project</string>
  <key>StartInterval</key><integer>900</integer>
  <key>StandardOutPath</key><string>/tmp/codefactory-tick.log</string>
  <key>StandardErrorPath</key><string>/tmp/codefactory-tick.log</string>
</dict>
</plist>
```

Load it:

```bash
launchctl load ~/Library/LaunchAgents/com.codefactory.tick.plist
```

Unload it with `launchctl unload` on the same file. Keep the dashboard as a separate process, started by hand.

## 8. Troubleshooting

| Symptom | Where to look |
|---|---|
| A job is stuck in BUILD | `factory/bin/factory show <job>`, then `factory/.state/jobs/<job>/logs/` for the agent output |
| The gate fails on every round | `factory/.state/jobs/<job>/round-N/checks.md` lists the reason and the tail of the output |
| `already being stepped by another process` | another tick or step is running on that job. Wait, or check for a stale `factory/.state/jobs/<job>/.lock` |
| A PR was not created | the builder's log, and `gh auth status` |
| The dashboard shows `offline` | the `serve` process stopped, or the port is in use. Try another `--port` |

## 9. Uninstall a project

Remove the project's factory, then its links. Run these from the project root, and keep the factory's own
folder (`CodeFactory/`), which other projects may use:

```bash
git worktree list                                   # the job checkouts the factory made
git worktree remove --force .worktrees/<job>        # for each one listed
rm -rf factory .worktrees                           # generated folder and job state
rm -f .claude/skills/code-factory
find .claude/agents -type l -lname '*CodeFactory*' -delete
```

Then remove the `.worktrees/` line from the project's `.gitignore` if you no longer want it, and commit.
