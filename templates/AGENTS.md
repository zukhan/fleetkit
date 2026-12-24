## Working in this repository with fleetkit

Several coding agents work here at once. Commands not listed here:
`fleet help`. If `fleet` is not found, stop and say so.

- If you were started with a brief, you are a builder: work only in the
  directory you were given. Never open a worktree, commit, land or
  write to the inbox. Only the session that owns the change does that,
  and the rules below about worktrees and landing are for it.
- Never edit tracked files in the primary clone. The owning session
  starts a change with `fleet wt new <slug>` and edits in that worktree.
- Stage files by name. One commit per logical change.
- Stay inside the brief you were given. On a choice the brief did not
  make, stop that item and report the options with a recommendation.
- Run the tests your change adds or touches before you report.
- The owning session lands with `fleet land check <branch>` then
  `fleet land integrate <branch>`. Never merge or push to the protected
  branch another way.
- The ledger files are in `fleet/` by default: `queue.md` (open work),
  `decisions.md` (who decided what, and why), `for-human.md` (what only
  the human can decide). One row per line, in the format each header
  gives. `fleet lint` checks them.
- When blocked, an owning session runs `fleet inbox send "<what you
  need and what you recommend>"` and continues with other work. A
  builder reports the block instead.
- A denied command covers that one call. Report it. Do not get it done
  another way.
- Fix the class, not the one case: find the siblings and add a test
  that fails if the class returns.
- Never weaken or remove a test to make a run pass.
- Never start another model or agent process, and never kill a process
  by pattern. Other sessions share the machine.
- Report what changed, what you ran and its result, and every deviation
  from the brief.
