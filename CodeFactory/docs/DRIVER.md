# The driver: keeping the factory moving

`factory tick` is one-shot: it does one step and returns. Nothing in the controller calls it again, so a
job that finishes a round sits idle until someone runs `tick`. Use a driver.

## `factory drain` (until nothing is left to do)

Ticks until no job is ACTIVE (INTAKE, SPEC, BUILD, REVIEW), no QUEUED job can start (a free slot and no
unmet `Depends on`), and no answered NEEDS_INFO job can resume. Queued jobs count as work.

- Two ticks never overlap (a file lock); a busy lock is waited out, up to `--wait` seconds x 60 tries.
- A tick that raises is logged and retried; 3 crashes in a row end the drain with an error.
- Stale locks are cleared by itself at the start of every tick, with a logged line
  (`cleared stale issue-191/.agent.pid: pid 123 is not running`). `.lock` files are flock locks: the kernel
  frees them when the holder dies; the file is removed when nobody holds it and it is over a minute old.
  `.agent.pid` is removed when its pid is dead or was reused by a later, unrelated process.
- It ends with a summary: every parked job (NEEDS_HUMAN, SPLIT_REVIEW, MERGE_PENDING, NEEDS_INFO,
  WAITING_CHILDREN) and what it needs, and every queued job that cannot start and why.

## `factory drain --watch` (never exit)

Syncs from GitHub, drains, sleeps `--interval` (default 60 s), repeats until SIGTERM. A failing sync or tick
is logged and the loop continues.

## launchd

```
factory/bin/factory launchd > ~/Library/LaunchAgents/com.codefactory.<project>.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.codefactory.<project>.plist
launchctl print gui/$(id -u)/com.codefactory.<project> | head      # is it running
launchctl bootout gui/$(id -u)/com.codefactory.<project>           # stop it
```

Output goes to `factory/.state/driver.log`. `KeepAlive` restarts the driver if the process dies.
