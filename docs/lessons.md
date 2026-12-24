# Lessons from running a fleet

Each lesson is the reason behind a rule that the tooling, a role skill
or the project rules already apply. This page is background, not a
second rule book.

## Context

- Cap every session and every leg at a fixed context size and recycle,
  because rereading the context on each call is most of the cost.
- A standing role checkpoints and clears before it goes idle, because
  after a long idle the whole context is paid for again.
- Clear the parent's context before starting a wave of parallel legs,
  because every report lands on top of what is already there.
- A file loaded into every session has a hard size limit enforced when
  it is written, because periodic clean-up never happens.
- Read inbox notes and logs with a bounded head, because one long note
  can cost more than the work it asks for.

## Delegation

- Decide every fork in the brief, because a leg that meets an open
  choice on a large unit will map it and stop.
- A leg that hits its cap is replaced, not resumed, because resuming
  reloads the context that was already too large.
- Never wait on background work without a timer of your own, because
  completion notices get lost.
- Stop your own timers by id and cap every wait loop, because they
  outlive the context that started them.

## Review

- Cap review rounds, because a loop that finds only the defects its own
  changes introduced has stopped converging.
- Filter findings by what matters to the user before paying for another
  round, because reviewers always find something.
- On a hard fork, seal your own pick and then ask for a blind second
  opinion, because an opinion that sees yours tends to agree with it.
- Tier by the content of the slice and review once per landing, because
  ceremony inherited from the parent is spent on fixtures and docs.
- Tests assert against what was intended, not what the code prints,
  because a test copied from the output only proves the code ran.
- Removing or skipping a test is a finding, because a quiet skip on a
  correctness path hides the next failure too.

## Landing

- Merge only from the primary clone and never edit tracked files there,
  because the primary is the one place every landing must find clean.
- Keep a worktree until its branch lands, and leave another lane's
  clean-up to its owner, because only the owner knows what is in flight.
- A flaky failure gets the failing cases rerun alone, because a full
  run for a flake is slow and proves nothing new.

## Coordination

- Check what other sessions shipped before recommending work or calling
  something stale, because concurrent sessions land things you have not
  seen.
- Run the command before writing a checkable fact into a brief, a
  decision or a checkpoint, because a wrong fact is copied faithfully.
- The coordinator checks a reported block from the lane's own log
  before taking it to the human, and treats only that one action as
  blocked, because reports of blocks are often wider than the block.
- Never stop another session's run without a yes from its owner or the
  human, because only the owner knows what the run is for.
- Never end a turn on "next I will": do it, or state what blocks it,
  because a promise at the end of a turn is where work stops.
- End each finished stream with a short look back (time by phase, what
  was avoidable, one to three trims), because the process only gets
  lighter if someone asks.

## Instructions

- Never ask the human what a log or a state file can answer, because
  their attention is the scarcest thing in the fleet.
- Anything that changes week to week lives in one state file written by
  one command, because standing prose that restates it goes stale.
