# Roles

Several sessions on one repository make a fleet. Each session has one
role. A role is a skill: the human starts it on purpose in a terminal.

| Role | Verb | Start with | What it does |
|---|---|---|---|
| chief | coordinate | `/fleetkit:chief` | Sweeps, unblocks lanes, keeps the ledger files, talks to the human |
| lane | build | `/fleetkit:lane lane-1` | Owns one change at a time from queue row to landed branch |
| fixer | repair | `/fleetkit:fixer` | Keeps the protected branch green from the failure ledger |
| tester | find | `/fleetkit:tester` | Uses the product on synthetic data and files findings |
| designer | judge | `/fleetkit:designer` | Reviews how the product looks and reads against the design rules |

The split is on purpose. The session that finds a problem does not
repair it, and the session that coordinates does not build, so no
session marks its own work.

## How they fit together

- Work enters through `queue.md`. Lanes take rows from the top.
- A lane that needs an answer runs `fleet inbox send` and keeps working
  on something else. The chief answers with a decision and a reason, or
  passes the question to the human through `for-human.md`.
- A landing that breaks the protected branch becomes a row in the
  failure ledger. The fixer takes it, or hands it back to the lane that
  landed it.
- One owner rule for the failure ledger: a test red belongs to the
  fixer. The tester and the designer file findings in the same ledger
  with `--owner chief`. The chief turns the ones worth doing into queue
  rows, and the fixer leaves those rows alone.
- The human talks to the chief and reads `for-human.md`. Nobody else
  needs the human's attention.

Each role holds a claim (`fleet claim take <role>`), so a second session
cannot take the same role by accident. `fleet claim list` shows who
holds what.

## Subagents

Roles delegate through three agent types. Each has a hard turn cap and
a context cap.

| Agent | Use it for | Turns |
|---|---|---|
| `fleetkit:builder` | Open-ended build work under a bounded brief | 100 |
| `fleetkit:mechanic` | Fully decided mechanical work | 30 |
| `fleetkit:reviewer` | A read-only check before a paid review | 30 |

The agent files set no model, so a leg uses the model of the session
that starts it.

## How many sessions

Start small and add a role when its absence hurts.

- **One lane, no chief.** A fine start. You are the coordinator. The
  worktree rule, the landing checks and the context handoff already pay
  for themselves.
- **Two or three lanes and a chief.** Add the chief when you are
  answering the same kind of question in several terminals.
- **Add a fixer** when the protected branch is red often enough that
  lanes lose time to it. `fleet watch loop` feeds its ledger.
- **Add a tester or a designer** only for a product with something to
  run and look at. Both need a recipe in the project's `CLAUDE.md` for
  running the product on synthetic data. The designer also needs the
  design rules in one document.

More lanes than independent queue rows is waste: they collide or idle.

## What to put in each terminal

1. Open a terminal in the primary clone and start Claude Code.
2. Type the role's command from the table above.
3. For the chief, also tell it how often to sweep. `fleet sweep` prints
   only what changed, so a short interval is cheap.
4. Name the terminal after the role so you can find it.

A terminal multiplexer or a terminal that can be scripted lets the
context handoff clear and resume a session without you. See
[context-autopilot.md](context-autopilot.md).

## Authority

The chief decides what can be undone, on its own recommendation, and
records the reason in `decisions.md`. What cannot be undone, and
whatever else the project lists as the human's call, waits in
`for-human.md` with a recommendation and the cost of being wrong.

A landing override is the human's call, or the chief's when the
project's `CLAUDE.md` says the human delegated it. A lane never grants
one to itself. Each lane lands its own branch unless the project's
`CLAUDE.md` gives the chief the only landing seat. No tool enforces
either rule.
