# Lanes, worktrees, claims and coordination

This page covers how several sessions work on one repository without stepping on each other: how to split the work, where each change lives, who holds what, how a session reaches the chief, who builds, and how the chief keeps up.

## Splitting work into lanes

A lane is one session with one stream of work. Give each lane work that touches different files from the other lanes, and that can land on its own. Two lanes that must edit the same files are one lane.

Lane names are free strings: `lane-1`, `parser`, `fixer`. A lane claims its name when it starts, so the others can see it is taken.

## One worktree per change

Every change gets its own git worktree and branch. The primary clone stays on the protected branch and stays clean.

The reason: sessions that share one working tree share one `HEAD` and one index. A checkout in one session moves the branch under the others, and a broad `git add` picks up their half-done edits.

```
fleet wt new fix-parser            # creates ../<repo>-fix-parser on branch fix-parser
fleet wt new hotfix --from v1.2    # start from another commit
cd ../<repo>-fix-parser            # make every edit for the change there
fleet land integrate fix-parser    # land it (see landing.md)
fleet wt done fix-parser           # remove the worktree, the branch and the claim
```

`fleet wt new` refuses a slug that is not lower-case letters, digits, `.`, `_` or `-`, and refuses when the branch or the directory already exists. It claims the slug for the session.

`fleet wt done` refuses when:

- the branch is not merged into the protected branch. There is no force flag for this. Land the work first.
- the worktree has uncommitted changes. It lists them.
- the worktree has untracked files. It lists them. Pass `--discard-untracked` once you have moved what you need.
- another live session holds the claim, or your shell is inside the worktree.

`fleet wt list` shows every linked worktree: branch, merged or not, commits ahead, age of the last commit, and who claims it.

`fleet wt sweep` lists the worktrees that can go: merged, clean, and not claimed by another live session. `fleet wt sweep --apply` removes them. It never touches the primary clone, a detached worktree, or a new worktree that has no commits yet.

## Claims

A claim says "this session is working on this name". It is one JSON file in the state directory, created so that only one session can win.

```
fleet claim take lane-1 --what "parser rewrite"
fleet claim list                   # every claim, live or stale
fleet claim mine
fleet claim release lane-1
```

A hook refreshes the heartbeat of a session's claims each time it takes a prompt or stops. A claim with no heartbeat for `claims.ttl_minutes` is stale. A stale claim can be taken:

```
fleet claim take lane-1 --steal    # prints the previous holder
```

A live claim cannot be stolen. `fleet claim release <name> --force` removes another session's claim; use it when you know that session is gone.

Identity is the Claude Code session id. Outside a session, set `FLEETKIT_SESSION_ID`.

## The chief and the inbox

One session coordinates. It registers once:

```
fleet chief register --name chief   # the name other sessions can message
fleet chief show
```

Registering takes the `chief` claim. A second session cannot register while the first is live.

Any session sends the chief a note:

```
fleet inbox send "blocked: the schema change needs a decision. I recommend option B."
```

The note is a file, so it waits until the chief reads it. The command also prints the chief's reachable name. A SendMessage to that name wakes the chief sooner, but the inbox is the channel that does not lose messages.

The chief reads and closes notes:

```
fleet inbox list            # unread, oldest first
fleet inbox list --all      # include closed notes
fleet inbox done <id>       # a unique part of the id is enough; `all` closes every note
```

At session start, a session is told who the chief is, and the chief is told how many notes are unread. A note holds at most 4000 characters.

## Builder mode

Builder mode says who writes the code: this model (`claude`) or the second model (`second`). It is one state file, so no rule file has to restate it.

```
fleet mode show
fleet mode builder second --until +8h
fleet mode builder second --until 2031-03-04T18:00
fleet mode builder claude
```

`--until` takes `+90m`, `+8h`, `+2d`, or a local date and optional time. When the time passes, the mode is `claude` again.

In `second` mode each session is told at start that build and fold work goes to the second model with `fleet ask build`, while it keeps design, review and decisions.

The route guard is optional. With `builder.route_guard = true`, an edit of more than `builder.route_max_lines` lines to a file under one of `builder.route_paths` is refused in `second` mode, with the instruction to use `fleet ask build`. Small edits still go through. Subagents are held to the same rule.

## The sweep

`fleet sweep` is how the chief keeps up. It prints what changed since the last sweep and what still needs someone:

- landings on the protected branch (first-parent, at most 20 shown)
- new, released and taken-over claims, and every stale claim
- new inbox notes (first 200 characters each)
- new open queue rows and new items for the human
- worktrees with a live claim and no commit for `sweep.quiet_hours`
- a red watch run, and the count of open issues

Empty sections are left out. The last line is the counts, or `nothing changed`.

```
fleet sweep           # the difference since the last sweep
fleet sweep --all     # ignore the cursor and print everything
fleet sweep --peek    # do not move the cursor
fleet sweep --json
```

There is one cursor per project. A session that is not the chief should use `--peek`, so the chief does not miss a change.

## Config keys

| Key | Default | Meaning |
|---|---|---|
| `project.protected_branch` | `"main"` | the branch worktrees start from and merge into |
| `project.worktree_prefix` | `""` | directory prefix for worktrees; empty means `<repo name>-` |
| `claims.ttl_minutes` | `120` | minutes without a heartbeat before a claim is stale |
| `builder.route_guard` | `false` | refuse large edits in `second` mode |
| `builder.route_paths` | `[]` | paths, relative to the worktree root, the guard covers |
| `builder.route_max_lines` | `10` | the largest edit the guard lets through |
| `sweep.quiet_hours` | `2` | hours without a commit before a claimed worktree is reported |

## How it fails

- A command that needs a session id and cannot find one stops and names `FLEETKIT_SESSION_ID`.
- A refused command exits 1 and says what to do next. Nothing is removed by a refused `fleet wt done`.
- If the queue files or the failure ledger cannot be read, the sweep prints one `unavailable:` line for that section and still prints the rest.
- `fleet prune` removes claims that have been stale for 7 days, closed notes older than 14 days, and notes older than 90 days.
