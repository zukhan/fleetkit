# Process: risk tiers and the ledger files

How much ceremony a change gets depends on one question, asked before
any work starts:

> If this ships wrong, can a later change fix it cheaply?

## The three tiers

**Tier 1: yes, clearly.** Wording, layout, internal tooling, ordinary
reversible behavior.

- Build it, with tests sized to the risk.
- No review.

**Tier 2: it changes stored data or something users act on.** A number
people make decisions from, a transform of saved records, a screen that
guards a bulk or destructive action.

- A short design note that lists the invariants.
- Tests written first and seen failing.
- One combined second-model review of the note and the diff:
  `fleet ask review-code --spec <note>`.

**Tier 3: it cannot be undone.** Data loss, security, irreversible
migrations, anything that leaves the machine.

- A spec with a "simplest alternative" section, because without
  one nobody argues for less.
- At most two spec review rounds (`fleet ask review-spec`) and two code
  review rounds (`fleet ask review-code`).
- No unanswered blocking finding at landing.

## Rules that go with the tiers

- **Tier by the content of the slice, not its parent.** A test fixture
  inside a Tier 3 stream is still Tier 1.
- **When unsure, pick the higher tier,** and say so.
- **Re-tier when the diagnosis changes.** A fix that turns out to touch
  stored data is no longer Tier 1.
- **One review per landing,** not one per commit.
- **Review rounds are capped** because more rounds rarely converge. When
  a round finds only defects that the last round's changes introduced,
  the loop has stopped helping.
- **The author decides each finding and records why.** A reviewer
  advises. Accept, reject or defer, with one line of reason in the
  design note or in `decisions.md`.
- **Filter by what matters to the user** before paying for another
  round.
- On a hard fork, write down your own pick first, then ask:
  `fleet ask consult`. A sealed pick keeps the answer from steering you.

A cheap read before a paid round: a `fleetkit:reviewer` leg checks the
artifact's claims against the code in a fresh context.

## Who builds

`fleet mode show` prints who builds right now: this model, through
`fleetkit:builder` and `fleetkit:mechanic` legs, or the second model,
through `fleet ask build`.

## The ledger files

`fleet init` creates `queue.md`, `decisions.md` and `for-human.md` in
`fleet/` (config key `ledgers.dir`). One row per line. Each file starts
with a comment giving its format. The files are tracked, so they change
the way code does: in a worktree, then through a landing.

`fleet lint` checks them and `fleet prune` archives finished rows. See
`fleet lint --help` and `fleet prune --help` for the options, and
[config.md](config.md) for the keys and for which copy each command
reads and edits.
