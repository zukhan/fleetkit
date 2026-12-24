# Resume state

Copy this file to `RESUME_STATE.md` in your worktree root, fill in every heading, keep it short, then run `fleet ctx stage --checkpoint RESUME_STATE.md`.
The session that resumes sees only this file. Write for a reader with no memory of this one.

## Goal

One or two sentences: what this session is building and for whom.

## Phase

Where the work stands right now, in one line (for example: "tests written, two failing").

## Done

- What is finished and where it lives (branch, commit, file). One line each.

## Decisions already made

- Each decision with its reason in one clause. The resumed session will not reopen these.

## Next actions (in order)

1. The very next command or edit, exact enough to run without thinking.
2. Then this.
3. Then this.

## Required reads on resume

- Only the files the next actions need, with line ranges where a file is long.

## For the human

- Questions, approvals or warnings the human must see. Write "none" if there are none.

## Task list

- [x] finished item
- [ ] open item
