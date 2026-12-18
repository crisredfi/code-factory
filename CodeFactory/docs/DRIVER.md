
## Gate hygiene and restarting a job

- Before the dirty-worktree check the gate runs `git checkout HEAD -- <file>` on every *tracked* file that matches
  `local_state_paths` (plugin state that a hook rewrites during the session). A finished, passing job is no longer
  failed for it, and the checks report notes what was restored.
- For real uncommitted work the gate message now lists the files and the exact commands to commit or discard them.
- `factory feedback <job>` works from NEEDS_HUMAN, BUILD, REVIEW and FAILED. `factory restart <job>` is the same
  with a default text ("continue from where it left off"); the job starts a new round. Both refuse while an agent
  for the job is still running.
