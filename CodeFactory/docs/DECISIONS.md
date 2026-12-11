# Decisions

Aleix's explicit feedback on how to work on this factory, with the reason. Newest last.

## Generic factory, per-project configuration (2026-12-11)

The factory's code, agents, templates and skill are generic and live once in `CodeFactory/`. Everything
project-specific lives in the project: `<project>/factory/` with its own `factory.config.json`, `checks.sh`
for its stack, and a `bin/factory` wrapper. Run state is in `<project>/factory/.state/`, not committed.

**Why:** the factory was tied to one target (`target_repo` as an absolute path, one config, one state folder),
so onboarding another project meant editing the factory. Each project should be onboarded with one command.

**How to apply:**
- Onboard with `CodeFactory/install.sh <project>`. It detects the stack and generates only that stack's checks.
  An Android project never gets `xcodebuild`; an iOS project never gets Gradle.
- Project settings never store an absolute path. The target is the project that holds `factory/`.
- With no project folder, the factory runs in legacy mode from `CodeFactory/` (its own config and state), so
  an older setup keeps working until it is onboarded.
- Generated files that the project owns (`factory.config.json`, `checks.sh`, `README.md`) are kept on re-install
  unless `--force` is given. `bin/factory` is always regenerated.

## Platform knowledge for the iOS agents (2026-12-12)

- The iOS agents read a platform reference (iOS 26/27 notes) from `ios-knowledge-database`, branch
  `hermes/nightly`, folder `ios-reference/`. Chosen by Aleix: this copy is canonical, not the sibling
  `ios-knowledge-base`.
- The factory keeps its own clone under the project's state folder and never reads a working copy a
  person edits. `factory knowledge pull` clones once, then fast-forwards. It is meant to run daily.
- Every agent gets the reference folder as a read-only `--add-dir`, and the prompt names it. Agents list
  the notes they read in a `KNOWLEDGE:` line.
- iOS 26/27 APIs newer than the project's minimum must sit behind `#available`. Never raise the deployment
  target to reach a new API. "sin verificar" and iOS 27 claims stay unverified until a build or test confirms them.
- Project rules win over platform norms: iBTT forbids `@Observable` (iOS 16.2 minimum), so the iOS engineer
  prompt no longer mandates it.
