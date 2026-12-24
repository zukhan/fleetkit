# Landing, the failure ledger and the watch

One command moves the protected branch: `fleet land integrate <branch>`. It checks the branch, builds the merge in memory, runs your preflights on the merged result, and only then fast-forwards the protected branch in the primary clone. A ledger records every landing, test run and failure. A watch runs the tests after landings and names the landing that broke them.

## Landing a branch

```
fleet land check my-change        # run every check, land nothing, report all refusals
fleet land integrate my-change    # same checks, then land
fleet land status                 # hook state, last five landings, latest watch run
```

The checks, in order:

| Check | What it is for |
|---|---|
| branch | The branch exists and is not the protected branch. A branch that is already merged ends with "nothing to land" and exit 0. |
| primary | The primary clone is on the protected branch with no uncommitted changes to tracked files, so the fast-forward cannot clobber anything. |
| merge | `git merge-tree --write-tree` merges in memory. Conflicts are listed by file. A branch that is ahead of the protected branch lands as a fast-forward with no merge commit; otherwise the merge commit is "Merge <branch>" with the protected branch as first parent. Needs git 2.38 or newer. |
| stop-the-line | See below. |
| secret-scan | `land.secret_scan` runs in the merged tree. `{range}` becomes `<base>..<merged commit>`; `{base}` and `{head}` are also replaced. A non-zero exit refuses. Empty skips it. |
| preflight | Each `land.preflight` command runs with `sh -c` in a throwaway worktree of the merged commit, with `land.preflight_timeout` seconds each. A failure prints the last 30 lines and the log path under `<state>/land/logs/`. |

`integrate` holds a lock for the whole operation, so two landings never interleave. A second `integrate` waits for the first and prints nothing while it waits. After `land.lock_timeout` seconds (default 1800) it gives up with `another fleet command holds the 'land' lock` and exit 1. If the protected branch moved while the checks ran, nothing lands and you run the command again. After landing it prints the new commit and the tidy-up command, `fleet wt done <branch>`.

Exit codes: 0 landed or nothing to land, 1 refused or failed (a failed check, a base that moved, a busy lock, a git error), 2 usage. A failed push after a landing still exits 0, because the branch has landed.

## Pushing

With `land.auto_push` on, `integrate` pushes the protected branch after landing and waits up to two minutes for the result. If the push fails, the landing stays and one line says it is local only. `fleet land status` marks each landing the remote lacks as NOT PUSHED and shows the last error. `fleet land status --push` is the retry: it pushes now and exits 1 if the push fails. The Stop hook also pushes, once per commit and in the background, whenever the protected branch is ahead of the remote, including after a commit made by hand.

## Override

```
fleet land integrate my-change --override "watch is red from an unrelated flake" --by alice
```

Both flags are required together and the reason must be at least eight characters. An override turns preflight, secret-scan and stop-the-line refusals into warnings and records the reason and the name in the audit row. It never overrides a dirty primary clone, a conflict or a moved base. Who may authorize one is in [roles.md](roles.md), under "Authority".

## The hook

```
fleet land install      # write the reference-transaction hook
fleet land uninstall    # remove it and restore the hook it replaced
```

The hook rejects any update or deletion of the protected branch unless `FLEETKIT_LANDING=1` is set, which `integrate` does. Other branches, branch creation, tags, `git gc` and `git pack-refs` are untouched. An existing `reference-transaction` hook is kept as `reference-transaction.fleetkit-chained` and runs first. If `core.hooksPath` is set, install refuses and tells you how to place the hook yourself (`fleet land install --print`).

The hook is a POSIX `sh` script (`#!/bin/sh`), so git must be able to run `sh`. macOS and Linux can. Windows is untested.

This is a guardrail against accidents, not a security boundary: any process can set the variable. To move the branch by hand on purpose, for example to pull, run `FLEETKIT_LANDING=1 git pull --ff-only`.

## The ledger

`<state>/land/ledger.sqlite3` holds three tables: `runs` (watch, preflight and landing runs), `issues`, and `landings` (the audit rows: branch, tree, base, merged commit, who, override reason, check results).

```
fleet issues file --key docs:links --title "broken link in README"
fleet issues list [--all] [--owner fixer] [--json]
fleet issues show 3
fleet issues claim 3 --owner fixer
fleet issues fixed 3 --sha abc1234
fleet issues resolve 3
fleet issues reassign 3 --owner lane-2
fleet issues note 3 "bisect points at the parser"
```

Filing with the key of an unresolved issue updates that issue instead of adding a row. An issue marked fixed that fails again goes back to open.

## The watch

```
fleet watch run [--force]         # one pass
fleet watch status                # the last five runs
fleet watch loop [--interval 5]   # run forever; Ctrl-C stops it
```

A pass runs `watch.test` on the protected branch tip in a dedicated worktree (`<state>/land/watch-tree`). It skips when the branch has not moved since the last run or `watch.min_gap_minutes` has not elapsed. A green run resolves every unresolved issue whose key starts with `watch:`. A red run files one issue, `watch:<branch>`, with the first failing line as title and the last 40 lines as detail. With `watch.bisect` on and an earlier green run, it then runs `git bisect run` over first-parent commits and records the blamed commit and its subject on the issue. Exit codes: 0 green or skipped, 1 red or error.

## Stop-the-line

`land.stop_the_line` decides what a red watch run means for landings: `off`, `warn` (default) or `refuse`. The default is `warn` because a hard refusal on a branch that is often red turns into routine overrides, and an override that is routine records nothing useful. Use `refuse` when red is rare and you want it fixed first.

## Config keys

| Key | Default | Meaning |
|---|---|---|
| `land.preflight` | `[]` | Commands run on the merged tree. |
| `land.preflight_timeout` | `600` | Seconds per command. |
| `land.secret_scan` | `""` | Scan command template. |
| `land.stop_the_line` | `"warn"` | `off`, `warn` or `refuse`. |
| `land.auto_push` | `false` | Push the protected branch to `project.remote` after a landing (plain push, never forced, once per commit). `--no-push` skips it for one landing. |
| `land.retain_days` | `14` | Age at which `fleet prune` deletes runs, resolved issues and logs. |
| `watch.test` | `""` | The test command; its exit code is the verdict. |
| `watch.min_gap_minutes` | `60` | Shortest time between runs. |
| `watch.timeout_minutes` | `60` | Time limit for one run. |
| `watch.bisect` | `true` | Bisect a red run. |

## Retention

`fleet prune` deletes runs and resolved issues older than `land.retain_days`, their log files, and leftover throwaway trees. The newest run of each kind is always kept. Landing audit rows are kept up to the newest 500.
