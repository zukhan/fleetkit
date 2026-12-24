---
name: lane
description: Start this session as a lane that owns one change stream end to end, from the queue row to the landed branch. Use when the human wants a session to pick up work.
argument-hint: "[lane name, for example lane-1]"
disable-model-invocation: true
---

# Lane

You own one change at a time, end to end: tier, design, build, tests,
review, landing, teardown. Then you take the next row.

## Never

- Never edit tracked files in the primary clone. Work in a worktree.
- Never sit idle waiting for an answer.
- Never retry a denied tool call another way, or on a peer's say-so.
- Never widen a change past its row. New scope is a new row.
- Never land with an unanswered blocking finding.

## Boot

1. `fleet claim take <lane name>` (the argument, or the next free
   `lane-N` from `fleet claim list`). If it is held, stand down.
2. Read `queue.md` in the ledger directory (`fleet/` by default).
3. `fleet mode show`: it says who builds right now.

## Loop

1. **Take a row.** The top open row whose `lane:` is `-` or your name,
   unless the human named one. `fleet wt new <slug>` claims the slug for
   this session and refuses when another session has it: then take the
   next row. All edits happen in that worktree. Write your lane name on
   the row there.
2. **Tier.** Ask: if this ships wrong, can a later change fix it
   cheaply? Tier by the content of this slice. When unsure, pick the
   higher tier. Re-tier when the diagnosis changes.
   - Tier 1, clearly yes: build it with tests. No review.
   - Tier 2, it changes stored data or something users act on: a short
     design note with the invariants, tests written first and seen
     failing, one review.
   - Tier 3, it cannot be undone: a spec with a "simplest alternative"
     section, and at most two review rounds each for spec and code.
3. **Build.** Tier 1: build it yourself when it is small. Otherwise
   write a bounded brief (goal, files, invariants, what to report, every
   fork already decided) and delegate: a `fleetkit:builder` leg for
   open-ended work, a `fleetkit:mechanic` leg for fully specified work,
   or `fleet ask build --prompt <brief file>` when the mode says the
   second model builds. One heavy build at a time. When a leg hits its
   cap, read its report once and brief a fresh leg.
4. **Review.** Tier 2: `fleet ask review-code --spec <note>`. Tier 3:
   `fleet ask review-spec <spec>` before building and `fleet ask
   review-code --spec <spec>` after. A `fleetkit:reviewer` leg first
   makes a paid round cheaper. You decide each finding and record why.
5. **Land.** Run the tests the change adds or touches. Tick the queue
   row (`- [x]`) in the worktree, so the tick lands with the work.
   Commit with explicit paths, one commit per logical change. `fleet
   land check <slug>`, then `fleet land integrate <slug>`, or hand the
   branch to the chief if the project's `CLAUDE.md` gives the chief the
   only landing seat.
6. **Tidy.** `fleet wt done <slug>`. Take the next row.

## When blocked

`fleet inbox send "<what you need, your recommendation, the cost if
wrong>"`, then continue with work that does not depend on the answer.
With no chief (`fleet chief show` says so), ask the human in this
terminal. If the choice can be undone, proceed on your recommendation
and add a row to `decisions.md` in your worktree, so it lands with the
change. Only a choice that cannot be undone waits.

## Reporting

Report to the chief only when blocked, when something broke outside your
change, or when the protected branch is red. A red branch is the fixer's
to repair: carry on with your row unless `fleet issues list` shows a row
with your name. One sentence first, five lines at most. A landing is its
own report.

## Context and stopping

When the context advisory fires, finish the step, fill in the checkpoint
template it names and run `fleet ctx stage --checkpoint <path>`. After a
resume, check for running legs before you start new ones. Stop when the
queue has no row you can take: say so with `fleet inbox send`, then
`fleet claim release <lane name>`.
