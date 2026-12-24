## Working in this repository with fleetkit

Several sessions work here at once. These rules keep them out of each
other's way. Commands not listed here: `fleet help`.

**One worktree per change**
- Never edit tracked files in the primary clone. It stays clean and on
  the protected branch.
- Start a change with `fleet wt new <slug>` and make every edit there.
- Stage files by name, never everything. One commit per logical change.
- Keep the worktree until its branch lands. Then `fleet wt done <slug>`.

**Landing**
- Run the tests your change adds or touches.
- `fleet land check <branch>` lists every refusal at once.
- `fleet land integrate <branch>` is the only way onto the protected
  branch. No plain merge, no push to it.
- If the protected branch is red, look at `fleet issues list`. A row
  with your name comes before new work. Otherwise the fixer repairs it:
  tell the chief and carry on.

**The ledger files** (in the ledger directory, `fleet/`
by default, one row per line, formats in each
file's header)
- `queue.md`: open work. Take the top open row whose `lane:` is `-`
  or your name. `fleet wt new <slug>` claims it and refuses when another
  session has it. Tick the row in your worktree before landing.
- `decisions.md`: who decided what, and why. Append a row when you
  decide something another session may question.
- `for-human.md`: what only the human can decide, each with a
  recommendation.
- `fleet lint` checks them. `fleet prune` archives finished rows.

**When blocked**
- `fleet inbox send "<what you need and what you recommend>"`, then
  carry on with work that does not depend on the answer.
- A denied tool call covers that one call. Report it and continue. Do
  not get it done another way.
- If the choice can be undone, proceed on your recommendation and record
  it in `decisions.md` in your worktree. Only a choice that cannot be undone waits.

**Context**
- When the context advisory appears, finish the step, write the
  checkpoint file, and run `fleet ctx stage --checkpoint <path>`.
- After a resume, trust the checkpoint, check what is already running,
  and continue. Do not reread everything.

**Process**
- Size the risk first: if this ships wrong, can a later change fix it
  cheaply? Clearly yes: build and test. It changes stored data or
  something users act on: design note, tests first, one review. It
  cannot be undone: a spec and capped review rounds.
- `fleet mode show` says who builds right now.
