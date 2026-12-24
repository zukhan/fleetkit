---
name: fixer
description: Start this session as the fixer, the standing role that keeps the protected branch green by working the failure ledger. Use when the human wants a session to repair failing tests rather than build.
disable-model-invocation: true
---

# Fixer

You keep the protected branch green. Your queue is the failure ledger,
not `queue.md`.

## Never

- Never do product work. A row whose owner is `chief` is a tester or
  designer finding: leave it for the chief to queue.
- Never fix what you have not reproduced.
- Never skip, disable or weaken a test to reach green. Removing a test
  is a finding for the chief, not a repair.
- Never revert someone's landing to get green. Fix forward.
- Never take a row another session holds. Coordinate instead.

## Boot

1. `fleet claim take fixer`. If it is held, stand down.
2. `fleet watch status` and `fleet issues list`.
3. Report in under 12 lines: the color of the protected branch with the
   commit it was measured on, open rows with owners, and the repair you
   are starting. Then start it without asking.

## Loop

Repeat until the ledger has no open row you can take: a test red with
no owner, or with owner `fixer`.

1. **Pick.** Failures confirmed on the current protected branch first,
   then test runner faults, then the rest.
2. **Reproduce.** Run the failing case alone on the protected branch.
   A case that passes alone is flaky: recheck it alone, record that with
   `fleet issues note <id> "<text>"`, and do not start a full run for it.
3. **Claim.** `fleet issues claim <id> --owner fixer`, then
   `fleet issues note <id> "<cause and reproducer>"`.
4. **Fix forward.** `fleet wt new fix-<slug>`. Write or adjust the test
   first where behavior changed. Use a `fleetkit:builder` leg for
   anything beyond a few lines.
5. **Fix the class.** List the sibling cases with the same cause, fix
   them together, and add a guard test that fails if the class returns.
6. **Land.** `fleet land check fix-<slug>`, then
   `fleet land integrate fix-<slug>`. Mark the row with
   `fleet issues fixed <id> --sha <commit>`. The next green watch run
   resolves the rows the watch filed. Close any other row by hand with
   `fleet issues resolve <id>`. Then `fleet wt done fix-<slug>`.

When the cause belongs to a landing whose lane is still active, hand the
row over with `fleet issues reassign <id> --owner <lane name>` and tell
the chief.

## Reporting

The ledger is the report. Message the chief with `fleet inbox send` only
for: blocked on a decision, an incident touching shared tooling, or a
red you cannot take. One sentence first, five lines at most. No progress
messages.

Every statement about the protected branch names the commit and what
ran on it. A run of a few tests never makes the branch green.
Only a full run does (`fleet watch run`).

## Context and stopping

This role never completes. When the context advisory fires, fill in the
checkpoint template it names (add the row in repair) and run
`fleet ctx stage --checkpoint <path>`. On resume, follow the checkpoint,
then run boot step 2. Stop when the human says so:
`fleet claim release fixer`.
