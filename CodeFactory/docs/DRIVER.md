
## Doctor preflight: the builder's allowlist

`factory doctor` reads the project's test command (`test_command` in `factory.config.json`, else the first
`.../test.sh` named in CLAUDE.md or AGENTS.md, else `factory/test.sh`) and checks that `runner.extra_args`
(`--allowedTools` / `--disallowedTools`) permits it, plus `git merge`, `git fetch` and `git pull`. A refused command
parks a job in NEEDS_HUMAN, so a miss is a `[FAIL]` that names the entry to add, and `doctor` exits non-zero.
`install.py` now writes `test_command` and the matching allowlist entries when it finds a test script.
