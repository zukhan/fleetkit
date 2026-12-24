# Configuration reference

A project opts in to fleetkit with a `fleet.toml` file at the root of its primary clone. `fleet init` writes one with every key set to its default. You can delete any key you do not change.

This page lists every key, the environment variables fleetkit reads, and how the ledger files can be tracked or kept local.

## Where the config is found

1. fleetkit starts from a directory. A hook uses the `cwd` in its payload, then `CLAUDE_PROJECT_DIR`. A `fleet` command uses `FLEETKIT_PROJECT` when it is set, else the working directory.
2. It walks up from there to the nearest `.git`. A `.git` directory means a normal clone. A `.git` file means a linked worktree, and fleetkit follows it to the primary clone.
3. It reads `<primary clone>/fleet.toml`. The copy in a worktree is never read, so a config edit takes effect when it lands on the protected branch.
4. Outside git, the project root is the nearest parent directory that holds a `fleet.toml`.

When there is no `fleet.toml`, the project has not opted in. Every hook does nothing. `fleet` commands stop with a message that names `fleet init`. Only `fleet init` and `fleet doctor` run before opt-in.

## How it is loaded

- Your file is merged over the built-in defaults, table by table. A key you leave out keeps its default.
- A file that cannot be read or parsed is ignored as a whole. Every key gets its default.
- A value of the wrong type is ignored and the default is used. Whole numbers and decimals are interchangeable. `true` and `false` are not numbers.
- A key fleetkit does not know is kept and never read. A misspelled key therefore does nothing, and nothing warns about it.
- Problems are shown at each session start as a message to the human, and `fleet doctor` reports them as a failed `config` check.

Runtime state is not configured here. It lives under `<git-common-dir>/fleetkit/`, or `<project>/.fleet/` outside git.

## Keys

### [project]

| Key | Type | Default | What it does | Read by |
|---|---|---|---|---|
| `protected_branch` | string | `"main"` | The branch that landings move and the watch tests. Also the default base for `fleet ask review-code`. | `fleet land`, `fleet wt`, `fleet watch`, `fleet sweep`, `fleet ask`, `fleet doctor` |
| `worktrees` | bool | `true` | Says that every change is made in its own worktree. When false, the primary-write guard is off, `fleet ask build` may run in the primary clone, and `fleet prune` archives rows there. | PreToolUse guard, `fleet ask build`, `fleet prune` |
| `worktree_prefix` | string | `""` | Prefix of a new worktree's directory name, placed next to the primary clone. Empty means `<repo-name>-`. | `fleet wt` |
| `remote` | string | `"origin"` | The remote that auto-push sends the protected branch to. | `fleet land integrate`, Stop hook |

### [context]

| Key | Type | Default | What it does | Read by |
|---|---|---|---|---|
| `enabled` | bool | `true` | Turns the context autopilot on or off for main sessions. | all `ctx` hooks, `fleet ctx status`, `fleet doctor` |
| `soft` | int | `150000` | Tokens at which the session is advised to finish or checkpoint. `0` switches the line off. | PreToolUse and Stop hooks, `fleet ctx status` |
| `hard` | int | `300000` | Tokens at which the session is blocked until it checkpoints. `0` switches the line off. | same |
| `min_gain` | int | `100000` | After a resume, the soft line is at least this far above the recorded floor. | same |
| `cooldown_minutes` | number | `10` | At most one advisory in this many minutes. | advisory hook |
| `typer` | string | `"auto"` | How `/clear` gets typed: `auto`, `tmux`, `iterm` or `none`. `auto` picks tmux in a tmux pane, else iTerm2 on macOS. `none` asks the human to type it. | Stop hook, `fleet ctx status`, `fleet doctor` |
| `type_delay` | number | `3` | Seconds to wait before typing `/clear`, and again before the resume line. | Stop hook |
| `checkpoint_max_bytes` | int | `20000` | A larger checkpoint file is refused. | `fleet ctx stage`, resume hook |
| `resume_line` | string | `"Resume from the injected checkpoint."` | The line typed after `/clear` when `fleet ctx stage` gets no `--resume`. A line that starts with `/`, `!` or `#` is not typed and the default is used. | Stop hook |

Details: [context-autopilot.md](context-autopilot.md).

### [guards]

| Key | Type | Default | What it does | Read by |
|---|---|---|---|---|
| `destructive_delete` | bool | `true` | Refuses a recursive delete outside the project, its worktrees, the temp directories and `allowed_delete_roots`. | PreToolUse guard (Bash) |
| `primary_write` | bool | `true` | Refuses edits of tracked files in the primary clone, and git commands that change its tree. Needs `project.worktrees = true`. | PreToolUse guard |
| `primary_write_allow` | list of strings | `[]` | Globs, relative to the primary clone, of tracked files that may be edited there anyway. | PreToolUse guard (file tools) |
| `allowed_delete_roots` | list of strings | `[]` | Extra directories where recursive deletes are allowed. A relative path is taken from the primary clone. The home directory and `/` are never accepted. | PreToolUse guard (Bash) |
| `protected_paths` | list of strings | `[]` | Paths no tool call may name. A relative path is taken from the primary clone. The second model's sandbox also denies reading them. | PreToolUse guard, `fleet ask` |
| `ask_human` | string | `"allow"` | `allow` or `redirect`. With `redirect`, `AskUserQuestion` is refused for every session but the chief, with instructions to send the question to the chief. | PreToolUse guard |

Details: [guards.md](guards.md).

### [agents]

| Key | Type | Default | What it does | Read by |
|---|---|---|---|---|
| `context_warn` | int | `125000` | Tokens at which a subagent is warned once. `0` means no warning. | PreToolUse cap (subagents) |
| `context_cap` | int | `150000` | Tokens at which a subagent's tool calls are denied, apart from Write and Edit. `0` means no cap. | same |
| `uncounted_tools` | list of strings | `["SubagentHandback", "ToolSearch"]` | Tools that are never counted toward a cap and never refused by one. The defaults are the calls Claude Code makes for a subagent: loading tool schemas and delivering its final report. | same |
| `turn_caps` | table | see below | Agent type to the most tool calls it may make. An open table: add your own agent types. A type that is not listed has no turn cap. | same |

Default `turn_caps`: `"fleetkit:builder" = 100`, `"fleetkit:mechanic" = 30`, `"fleetkit:reviewer" = 30`.

### [claims], [sweep]

| Key | Type | Default | What it does | Read by |
|---|---|---|---|---|
| `claims.ttl_minutes` | number | `120` | A claim whose heartbeat is older than this is stale. A stale claim can be taken with `--steal`. | `fleet claim`, `fleet sweep` |
| `sweep.quiet_hours` | number | `2` | The sweep reports a claimed worktree with no commit for this long. | `fleet sweep` |

### [builder]

| Key | Type | Default | What it does | Read by |
|---|---|---|---|---|
| `route_guard` | bool | `false` | When true and the builder mode is `second`, large edits under `route_paths` are refused and pointed at `fleet ask build`. | PreToolUse hook, `fleet mode show` |
| `route_paths` | list of strings | `[]` | Paths, relative to the project, that the route guard covers. `"."` covers everything. | same |
| `route_max_lines` | int | `10` | Edits of up to this many lines are always allowed. | same |

### [land]

| Key | Type | Default | What it does | Read by |
|---|---|---|---|---|
| `preflight` | list of strings | `[]` | Shell commands run on the merged tree before landing. Any failure refuses the landing. | `fleet land check`, `fleet land integrate` |
| `preflight_timeout` | number | `600` | Seconds allowed for each preflight command and for the secret scan. | same |
| `lock_timeout` | number | `1800` | Seconds to wait for another landing to finish. | `fleet land integrate` |
| `secret_scan` | string | `""` | A command run before the preflights. `{range}` becomes `<base>..<merged>`, and `{base}` and `{head}` become the two commits. Empty skips the scan. | `fleet land check`, `fleet land integrate` |
| `stop_the_line` | string | `"warn"` | `off`, `warn` or `refuse`: what a red latest watch run does to a landing. | same, `fleet land status` |
| `auto_push` | bool | `false` | Push the protected branch with a plain `git push <remote> <branch>`, never forced. `fleet land integrate` pushes at the landing, waits for the result and records it. A failed push leaves the landing local and prints one line; `fleet land status --push` retries. The Stop hook also pushes in the background, once per commit, when the branch is ahead of the remote. | `fleet land integrate`, `fleet land status`, Stop hook |
| `retain_days` | number | `14` | `fleet prune` deletes runs, their logs and resolved issues older than this. The newest run of each kind is kept. | `fleet prune` |

Details: [landing.md](landing.md).

### [watch]

| Key | Type | Default | What it does | Read by |
|---|---|---|---|---|
| `test` | string | `""` | The command the watch runs on the protected branch. Empty means the watch refuses to run. | `fleet watch` |
| `min_gap_minutes` | number | `60` | Shortest time between two watch runs, unless `--force`. | `fleet watch run` |
| `timeout_minutes` | number | `60` | Time allowed for one run of `test`. | `fleet watch` |
| `bisect` | bool | `true` | On a new red, bisect over first-parent landings to name the one that broke it. | `fleet watch` |
| `bisect_timeout_minutes` | number | `240` | Give up on a bisect after this long. | `fleet watch` |

### [second]

| Key | Type | Default | What it does | Read by |
|---|---|---|---|---|
| `preset` | string | `"codex"` | Which preset builds the second model's command: `codex`, `claude`, or a name from `second.presets`. | `fleet ask`, `fleet doctor` |
| `command` | string | `""` | A full command template. When set it replaces the preset. | same |
| `sandbox` | string | `"auto"` | `auto` wraps the tool in `sandbox-exec` on macOS. On Linux and Windows there is no outer sandbox: the tool runs with only its own read-only or write flag, after a warning. `off` does the same everywhere. | `fleet ask` |
| `sandbox_writable` | list of strings | `[]` | Extra directories the sandboxed second model may write, on top of the temp directories and the preset's state directory. Absolute paths or `~/...`. Configuration that runs later stays read-only inside them. | `fleet ask` |
| `timeout_minutes` | number | `30` | Time allowed for one call of the tool. | `fleet ask`, `fleet prune` |
| `max_input_bytes` | int | `400000` | A larger spec, diff or brief is refused before anything is sent. | `fleet ask` |
| `max_rounds` | int | `2` | A review with `--round` above this is refused unless `--force-round` is given. | `fleet ask` reviews |
| `retain_days` | number | `30` | `fleet prune` deletes saved reviews and consults older than this. | `fleet prune` |
| `prompts_dir` | string | `""` | A directory, relative to the primary clone, of your own prompt templates. A job with no file there uses the built-in template. | `fleet ask` |
| `autosave_agent_types` | list of strings | `[]` | Glob patterns of subagent types. The final message of a matching subagent is saved as a consult. | SubagentStop hook |
| `models` | table | `{}` | Job name to the model passed to the tool, for example `review-code = "some-model"`. Empty uses the tool's default. | `fleet ask` |
| `efforts` | table | `{}` | Job name to the reasoning effort passed to the tool. | `fleet ask` |
| `presets` | table | `{}` | Your own presets, as `[second.presets.<name>]` tables. | `fleet ask` |

Details and the preset format: [second-opinion.md](second-opinion.md).

### [ledgers], [memory]

| Key | Type | Default | What it does | Read by |
|---|---|---|---|---|
| `ledgers.dir` | string | `"fleet"` | Directory, relative to the checkout, that holds `queue.md`, `decisions.md`, `for-human.md` and the checkpoint template. | `fleet init`, `fleet lint`, `fleet prune`, `fleet sweep`, `fleet doctor`, context advisory, ask-human guard |
| `ledgers.max_line` | int | `400` | Longest row, in characters, before `fleet lint` complains. | `fleet lint` |
| `ledgers.max_bytes` | int | `60000` | Largest ledger file before `fleet lint` complains. | `fleet lint` |
| `ledgers.decisions_keep_days` | int | `30` | `fleet prune` archives decisions older than this. | `fleet prune` |
| `memory.enabled` | bool | `true` | After an edit of a `MEMORY.md` file, tell the session when it is over the limits below. | PostToolUse hook |
| `memory.index_max_lines` | int | `150` | Most lines in a memory index. | PostToolUse hook, `fleet lint --memory-index` |
| `memory.index_max_line_chars` | int | `200` | Longest line in a memory index. | same |

## Environment variables

Variables you can set:

| Variable | What it does |
|---|---|
| `FLEETKIT_DISABLE` | Any value except `0`, `false`, `no` or `off` (in any case) makes every hook return at once and do nothing. Unset or empty leaves the hooks on. `fleet` commands still work. |
| `FLEETKIT_SESSION_ID` | The session id a `fleet` command acts as. It is used when there is no hook payload, ahead of `CLAUDE_CODE_SESSION_ID` and the session registry. Set it when a command says it cannot tell which session it is. |
| `FLEETKIT_PROJECT` | The directory the project search starts from, in place of the working directory. A hook uses it only when its payload has no `cwd` and `CLAUDE_PROJECT_DIR` is unset. |
| `FLEETKIT_DRYRUN` | Set to `1` to record actions that reach outside, not perform them. Any value counts as on except empty, `0`, `false`, `no` and `off` (case does not matter), and every command reads it the same way. `/clear` is not typed: the lines go to `ctx/dryrun.log` in the state directory. `fleet ask` does not run the tool: the command and prompt go to `reviews/dryrun-<n>.json`. Auto-push does not push: the command goes to `land/dryrun.json`. The test suite always sets it. |
| `FLEETKIT_DRYRUN_REPLY` | The reply `fleet ask` returns under `FLEETKIT_DRYRUN=1`. The default is an approving verdict with no findings. |
| `FLEETKIT_LANDING` | Read by the git hook that `fleet land install` writes. With the value `1` the hook lets the protected branch move. `fleet land integrate` sets it for its own merge. Set it for one command to move the branch by hand on purpose. It guards against accidents and is not a security boundary. |

Variables fleetkit sets for the commands it runs:

| Variable | Set for | Value |
|---|---|---|
| `FLEETKIT_BASE` | `land.preflight`, `land.secret_scan` | The protected branch's commit before the landing. |
| `FLEETKIT_HEAD` | `land.preflight`, `land.secret_scan`, `watch.test` | The merged commit being checked, or the commit the watch is testing. |
| `FLEETKIT_BRANCH` | `land.preflight`, `land.secret_scan`, `watch.test` | The branch being landed, or the protected branch for the watch. |

Variables read from Claude Code and the terminal: `CLAUDE_CODE_SESSION_ID` and `CLAUDE_PID` (which session this is), `CLAUDE_PROJECT_DIR` (where a hook looks for the project), `CLAUDE_PLUGIN_ROOT` (where the hook shim finds the package), and `TMUX`, `TMUX_PANE`, `ITERM_SESSION_ID` and `TERM_PROGRAM` (which terminal to type `/clear` into).

## Tracked or local ledgers

The ledger files are `queue.md`, `decisions.md` and `for-human.md` under `ledgers.dir`. There are two ways to keep them.

**Tracked (the default).** `fleet init --commit` writes the files and commits them. From then on they change like any other file: edit them in a worktree and land the change.

- Reads use the landed copy. `fleet sweep` reads `<primary clone>/<ledgers.dir>`, so it shows a row only after the row has landed.
- Writes use the current checkout. `fleet lint` checks, and `fleet prune` archives, the files in the worktree the command runs in. The result lands with `fleet land integrate`.
- `fleet prune` run in the primary clone does not archive rows, because that would leave the primary clone dirty and block landings. It prints how many rows it would archive and tells you to run it in a worktree. It still deletes expired runtime state, which is not tracked.

**Local only.** A team that does not want ledger edits to go through landings can add the ledger directory to `.gitignore`. If the files were already committed, also remove them from the index with `git rm --cached`.

- There is then one copy, in the primary clone. New worktrees do not contain it.
- The primary-write guard only covers tracked files, so sessions can edit that copy in place.
- Run `fleet lint` and `fleet prune` in the primary clone. With untracked files, prune archives rows there. In a worktree both commands find no ledger files.
- The files are not shared through git and have no history. Other clones do not see them.
