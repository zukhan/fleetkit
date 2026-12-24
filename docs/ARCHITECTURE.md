# Architecture

fleetkit is a Claude Code plugin for running several Claude Code sessions on one repository: a coordinator ("chief"), parallel work sessions ("lanes"), and optional standing roles (fixer, tester, designer). It ships hooks, a CLI (`fleet`), role skills and subagent definitions.

This file is the contract between modules. Read it before changing any of them.

## Principles

1. **Opt-in per project.** A project opts in with `fleet.toml` at the root of its primary clone. Without that file every hook exits 0 immediately and does nothing.
2. **One dispatcher.** Each hook event starts one Python process (`hooks/run <Event>`), which runs the enabled handlers in-process. No handler starts another interpreter on the hot path.
3. **Fail open, and say so.** A handler that raises is logged to `<state>/log/hooks.log` and skipped. `fleet doctor` reports logged errors. The one exception is stated in "Guards".
4. **State lives outside the working tree.** Everything fleetkit writes at runtime goes under `<git-common-dir>/fleetkit/`, which every worktree of the repo shares and git never tracks. Non-git projects fall back to `<project>/.fleet/`.
5. **Identity is the session id,** never a tty or pid. It comes from the hook payload (`session_id`), or for the CLI from `FLEETKIT_SESSION_ID`, then `CLAUDE_CODE_SESSION_ID`, then the session registry matched on `CLAUDE_PID`.
6. **Modes are state, rules are prose.** Anything that changes week to week (who builds, who the chief is) is a state file written by one command. Role files and `CLAUDE.md` never restate it.
7. **Every ledger has a size limit and a prune command.** Nothing grows without bound.
8. **No history in rules.** Rule text carries no dates, ids or incident stories. History goes in `CHANGELOG.md`.
9. **Standard library only.** Python 3.9+, no third-party imports at runtime (a vendored `tomli` covers Python below 3.11). `git` is required; `jq` is not.

## Layout

```
.claude-plugin/plugin.json        plugin manifest
.claude-plugin/marketplace.json   makes this repo its own marketplace
bin/fleet                         CLI entry (on PATH while the plugin is enabled)
hooks/hooks.json                  event wiring
hooks/run                         shim: exec python3 -m fleetkit.dispatch <Event>
lib/fleetkit/                     the package
skills/<role>/SKILL.md            chief, lane, fixer, tester, designer
agents/<name>.md                  builder, mechanic, reviewer
prompts/*.md                      second-opinion prompt templates
templates/                        files `fleet init` copies into a project
docs/                             user documentation
tests/                            pytest suite (dev only)
```

## Package modules

| Module | Owns | CLI | Hook handlers |
|---|---|---|---|
| `config` | locating the project, loading `fleet.toml` over `DEFAULTS` | | |
| `state` | state dir paths, atomic writes, JSON helpers, file locks, logging | | |
| `session` | session id resolution, session registry | | registry update on every event |
| `hookio` | `Event`, `Result`, output encoding | | |
| `dispatch` | handler table, error isolation | | all |
| `cli` | command table, lazy import | `fleet` | |
| `gitcmd` | the one way to run git (`git`, `run`, `ok`, `worktrees`, `is_tracked`, ...) | | |
| `usage` | context tokens from a hook payload or a transcript tail | | |
| `ctx` | context autopilot: measure, advise, hard stop, staged handoff, resume | `fleet ctx` | PreToolUse, Stop, UserPromptSubmit, SessionStart |
| `typers` | typing `/clear` and the resume line into tmux or iTerm2 | | |
| `guards` | destructive-delete guard, primary-clone write guard, ask-human redirect, protected paths | | PreToolUse |
| `agentcap` | subagent turn and context caps | | PreToolUse |
| `claims` | claims on lanes, roles and worktrees | `fleet claim` | heartbeat on Stop and UserPromptSubmit |
| `wt` | worktree create, finish, sweep | `fleet wt` | |
| `inbox` | chief address, file inbox | `fleet inbox`, `fleet chief` | SessionStart note |
| `mode` | builder mode switch and its route guard | `fleet mode` | PreToolUse, SessionStart note |
| `sweep` | the chief's change-event sweep | `fleet sweep` | |
| `land` | integrate, protected-branch hook, auto-push | `fleet land` | Stop (auto-push) |
| `ledger` | SQLite runs and issues | `fleet issues` | |
| `watch` | continuous test runner on the protected branch, bisect | `fleet watch` | |
| `second` | second-opinion wrapper, sandbox, verdict parsing, consult saving | `fleet ask` | SubagentStop (consult autosave) |
| `tidy` | queue, decisions and for-human file checks; prune; memory index lint | `fleet prune`, `fleet lint` | PostToolUse (memory index) |
| `setup` | `fleet init`, `fleet doctor` | `fleet init`, `fleet doctor` | |

## Core interfaces

### config

```python
project = config.find_project(cwd=None)   # -> Project | None (None when not opted in)
project.root        # Path: top level of the worktree containing cwd
project.primary     # Path: the primary clone (holds the protected branch and fleet.toml)
project.common_dir  # Path: git common dir, or None outside git
project.state_dir   # Path: <common_dir>/fleetkit or <root>/.fleet
project.cfg         # Config
project.is_primary(path) -> bool
cfg.get("context.soft")            # dotted lookup over DEFAULTS merged with fleet.toml
cfg.get("land.preflight", [])      # optional explicit default
```

`fleet.toml` is always read from the primary clone, so a config change takes effect when it lands, not when a branch edits it. `config.find_project(require_config=False)` returns a `Project` with defaults for commands that must run before opt-in (`fleet init`, `fleet doctor`). Every key, its default and its reader, and every environment variable, is listed in [config.md](config.md).

### state

```python
state.path(project, "claims", "lane-1.json")   # creates parent dirs
state.read_json(p, default=None)
state.write_json(p, obj)                        # atomic (temp file + rename)
state.write_text(p, text)                       # atomic
state.create_exclusive(p, obj) -> bool          # O_EXCL; False when it already exists
with state.lock(project, "land"): ...           # flock; blocks, optional timeout
state.log(project, "hooks", "message")          # appends to <state>/log/hooks.log, size-capped
state.now() -> float
```

State subdirectories and their owners: `sessions/` (session), `ctx/` (ctx), `agents/` (agentcap), `claims/` (claims), `inbox/` and `chief.json` (inbox), `mode.json` (mode), `land/` (land, ledger, watch), `reviews/` and `consults/` (second), `sweep/` (sweep), `log/` and `locks/` (state). A module writes only inside its own directory.

Errors meant for the person at the terminal are raised as `fleetkit.FleetError`; the CLI prints them and exits 1. `config.require_project()` raises one when the directory has not opted in. `config.loads(text)` is the one TOML entry point.

### Interfaces between subsystems

Modules call each other only through these functions:

```python
usage.context_tokens(payload) -> int | None      # this session's or subagent's context in use
usage.from_transcript(path) -> int | None
claims.all(project) -> list[dict]                # every claim, with "stale": bool
claims.for_session(project, sid) -> list[dict]
claims.take(project, name, sid, what="", worktree=None, steal=False) -> dict   # FleetError if held
claims.release(project, name, sid=None) -> bool   # sid=None releases whoever holds it
inbox.chief(project) -> dict | None              # {session_id, name, registered_at}
inbox.send(project, text, sender=None) -> dict   # the stored note
inbox.unread(project) -> list[dict]
mode.current(project) -> dict                    # {"builder": "claude" | "second", "until": float | None}
ledger.latest_run(project, kind="watch") -> dict | None   # {id, status: "green" | "red", sha, ended_at, ...}
ledger.runs(project, kind=None, status=None, limit=5) -> list[dict]   # newest first
ledger.set_run(project, run_id, **fields) -> None        # for example the log path, once the id is known
ledger.open_issues(project) -> list[dict]
ledger.issues(project, include_resolved=False, owner=None, key_prefix="") -> list[dict]   # oldest first
ledger.record_run(project, kind, sha, status, **fields) -> int
ledger.file_issue(project, key, title, **fields) -> int   # idempotent on an open row with the same key
tidy.open_rows(project) -> dict                  # {"queue": [str], "for_human": [str]}
tidy.ledger_dir(project) -> Path                 # <primary>/<ledgers.dir>: the landed copy, for reads
tidy.edit_dir(project) -> Path                   # <root>/<ledgers.dir>: this checkout's copy, for lint and writes
land.run_logged(command, cwd, log_path, timeout, env=None, argv=None) -> (exit code, timed out, log offset)
land.tail(log_path, lines=..., offset=0) -> str  # the last lines of a log, no further back than offset
```

## Command surface

Builders may add flags; names and verbs below are fixed, because the role skills and docs refer to them.

```
fleet init [--force] [--claude-md] [--agents-md] [--commit]     fleet doctor [--json]
fleet ctx status [--json] | stage --checkpoint <path> [--resume "<line>"] | floor | cancel
fleet claim take <name> [--what <text>] [--worktree <path>] [--steal] | release <name> [--force] | list | mine
fleet wt new <slug> [--from <ref>] | done <slug> [--discard-untracked] | list | sweep [--apply]
fleet chief register [--name <reachable name>] | show
fleet inbox send "<text>" [--from <who>] | list [--all] | done <id>|all
fleet mode show | builder claude|second [--until <time>]
fleet sweep [--all] [--peek]
fleet land check <branch> | integrate <branch> [--override "<reason>" --by <name>] [--no-push] | install [--print] | uninstall | status [--push]
fleet issues file | list | show | claim | fixed | resolve | reassign | note
fleet watch run [--force] | status | loop [--interval <minutes>]
fleet ask consult | review-spec | review-code | verify | build
fleet lint [--json] [--memory-index <path>]               fleet prune [--dry-run] [--json]
fleet hook <Event>                       (debugging: hook JSON on stdin)
```

Notes on the flags:

- Every `fleet ctx` verb takes `--session <id>` to act on a session other than the current one.
- `fleet claim release --force` releases a claim another session holds. `fleet claim take --worktree` records the worktree path the claim covers.
- `fleet sweep --peek` prints the sweep without moving the cursor, so the next sweep shows the same changes.
- `fleet inbox done all` marks every unread note done.
- `fleet land install --print` prints the hook script and writes nothing.
- `fleet prune --json` prints one object: `archived`, `skipped`, `removed`, `errors`.
- Most listing verbs also take `--json`.

### session

```python
session.current_id(payload=None, project=None) -> str | None
session.touch(project, payload)        # called by dispatch on every event
session.load(project, sid) -> dict     # {session_id, host_pid, cwd, transcript_path, term, last_seen, ...}
session.all(project) -> list[dict]
```

`term` records how to reach the terminal: `{"tmux_pane": ..., "iterm_session": ..., "program": ...}` from the hook's environment.

### hookio

```python
class Event:
    name: str            # "PreToolUse", "Stop", ...
    payload: dict        # raw hook JSON
    project: Project
    cfg: Config
    session_id: str | None
    agent_id: str | None     # set inside a subagent
    agent_type: str | None
    is_subagent: bool
    tool_name: str | None
    tool_input: dict
    cwd: Path

class Result:
    deny: str | None         # PreToolUse: refuse this tool call, with the reason shown to the model
    block: str | None        # Stop / SubagentStop: do not stop, with the reason fed back
    context: list[str]       # additionalContext for the model
    system: list[str]        # systemMessage for the human
```

A handler is `def handler(ev: Event) -> Result | None`. The dispatcher merges results: the first `deny` or `block` wins, `context` and `system` lists are concatenated. Handlers keep injected text short (a few sentences) and point at a doc or command for detail.

### dispatch

The handler table is a dict of event name to a list of `"module:function"` strings, imported lazily. Order matters only for `deny`/`block` precedence: guards first, then caps, then context.

### cli

`bin/fleet` puts `lib/` on `sys.path` and calls `fleetkit.cli.main()`. The command table maps a command name to a module; the module exposes `def cli(cmd: str, argv: list[str]) -> int` and builds its own `argparse` parser with `prog=f"fleet {cmd}"`. Exit codes: 0 success, 1 refused or failed, 2 usage. `fleet ask` has its own codes, listed under "Second opinion".

## Subsystems

### Context autopilot (`ctx`, `typers`)

Measures context as `input_tokens + cache_read_input_tokens + cache_creation_input_tokens` of the latest usage row. The numbers come from the tail of the transcript file. The hook payload's `context_window` object is preferred when it carries a usage row; current Claude Code sends only the window size there.

- **Soft line** (default 150k, and at least `min_gain` above the post-resume floor): a short advisory, at most once per cooldown. The session either finishes soon or checkpoints.
- **Hard line** (default 300k): Stop is blocked and Bash/Agent/Task/SendMessage are denied until the session checkpoints. Write and Edit stay open so it can.
- **Checkpoint:** the session writes `RESUME_STATE.md` and runs `fleet ctx stage --checkpoint <path> [--resume "<one line>"]`. The command validates the file (exists, non-empty, under the size cap, inside the project or state dir) and records the handoff. No hand-written JSON. The advisory names the template to fill in: the project's `<ledgers.dir>/RESUME_STATE.template.md` when it exists (`fleet init` writes it), else the plugin's `templates/RESUME_STATE.md`.
- **Where the handoff is stored:** in the staging session's `ctx/<session-id>.json`, plus a pointer `ctx/term/<hash>.json` keyed by the terminal. `/clear` starts a new session id, so the fresh session finds the handoff through the pointer. The key is `CLAUDE_PID` (the session's own process, which `/clear` keeps), else the tmux pane, else the iTerm2 session, else the working directory. The lookup tries each in that order. Two sessions in one directory with none of the first three share a key. A headless session (`CLAUDE_CODE_ENTRYPOINT` starting with `sdk`) is never typed at: it inherits the outer terminal's ids, so typing would land in someone else's input box.
- **Clear:** at the next Stop with a staged handoff, a detached child types `/clear`, then the resume line, into the session's terminal. Typers: tmux (`send-keys`), iTerm2 (AppleScript addressed by `ITERM_SESSION_ID`), or `none`. If typing is unavailable or fails, the human sees one message asking them to type `/clear`; the handoff still resumes.
- **Resume:** SessionStart (source `clear`, or the first UserPromptSubmit as a fallback) consumes the handoff and injects the checkpoint body plus a five-line resume contract. `fleet ctx floor` records the post-resume baseline explicitly.
- Subagents are left alone; their bound is `agentcap`.

Claude Code has no supported way to clear from a hook, which is why the typer exists. Projects that prefer the built-in path can set `context.typer = "none"` and lower auto-compaction with `CLAUDE_CODE_AUTO_COMPACT_WINDOW`.

### Guards (`guards`)

- **Destructive delete:** parses a Bash command (tracks `cd`, expands `~` and `$HOME`, unwraps `bash -c`) and refuses a recursive delete unless every target is strictly inside an allowed root: the repo's worktrees other than the primary root itself, the temp directories, and `guards.allowed_delete_roots`. `$HOME`, `/`, any `.git` and the primary root are always refused. If the command contains a recursive delete and cannot be parsed, it is refused (the one fail-closed path).
- **Primary write:** when `project.worktrees` is true, refuses Write/Edit/MultiEdit/NotebookEdit of a tracked file in the primary clone, and Bash `git add|commit|checkout|switch|stash|reset|merge|rebase|cherry-pick` run there, and answers with the `fleet wt new` command to use instead.
- **Protected paths:** refuses tool calls that name a path under `guards.protected_paths`.
- **Ask-human redirect:** with `guards.ask_human = "redirect"`, `AskUserQuestion` is refused with instructions to send the question and a recommendation to the chief, log a decision, and proceed.

### Agent caps (`agentcap`)

Inside a subagent: warn at `agents.context_warn`, deny further tool calls at `agents.context_cap`, and deny once the agent type's turn cap in `agents.turn_caps` is spent. In the parent: deny `SendMessage` to a subagent that has spent its cap, because that would resume the same context. Tools listed in `agents.uncounted_tools` (by default the report hand-back and tool search) are never counted and never refused, so a capped agent can still deliver its report. `Write` and `Edit` stay open at the context cap so work in progress can be saved. Counters are removed only by age: a stop event fires several times per agent, so it must never refresh a budget.

### Claims and worktrees (`claims`, `wt`)

A claim is one JSON file, `claims/<name>.json`, created exclusively: `{name, session_id, what, worktree, host, claimed_at, heartbeat}`. Names are free strings: `chief`, `lane-1`, `fixer`, or a worktree slug. A hook refreshes `heartbeat` for the session's claims. A claim whose heartbeat is older than `claims.ttl_minutes` can be taken with `--steal`, which prints the previous holder.

`fleet wt new <slug>` creates `<parent>/<prefix><slug>` on branch `<slug>` from the protected branch and claims it. `fleet wt done <slug>` refuses unless the branch is merged, then removes the worktree, the branch and the claim. `fleet wt sweep` lists (or with `--apply` removes) every worktree whose branch is merged.

### Coordination (`inbox`, `mode`, `sweep`)

- The chief registers with `fleet chief register` (writes `chief.json` with its session id and reachable name). Other sessions use `fleet inbox send "<text>"`: the note lands in the file inbox, and the command prints the chief's name so the session can also wake it with SendMessage. The inbox is the dependable channel; the message is the wake-up.
- `fleet mode builder claude|second [--until <time>]` writes `mode.json`. Readers: a SessionStart note, the `fleet ask build` route, and an optional guard that redirects large edits under `builder.route_paths` to the second model.
- `fleet sweep` prints only what changed since the last sweep: landings, claim changes and stale claims, new inbox notes, open queue rows, open for-human items, lanes with no commit for `sweep.quiet_hours`, red main.

### Landing (`land`, `ledger`, `watch`)

- `fleet land integrate <branch>`: lock; primary clean and on the protected branch; in-memory merge (`merge-tree`, `commit-tree`); configured preflights and the secret scan in a throwaway worktree of the merged tree; audit row keyed on tree and base; `merge --ff-only`. `fleet land check <branch>` runs the same checks and reports every refusal at once. `--override "<reason>" --by <name>` records who authorized it; the two go together and the reason needs at least 8 characters.
- `fleet land install` installs a `reference-transaction` hook so only `integrate` can move the protected branch. It chains to an existing hook. It is a guardrail against accidents, not a security boundary.
- `fleet issues file|list|show|claim|fixed|resolve|reassign|note`: the failure ledger. Runs, issues and landing audit rows share one SQLite database owned by `ledger`. Its schema version is SQLite's `user_version`: an older database is upgraded in place, and a newer one is refused with a message to update the plugin.
- `fleet watch`: when the protected branch moved and the gap elapsed, run `watch.test` on it in a dedicated worktree, record the run, file rows for failures, close rows a green run covers, and on a new red run `git bisect run` over first-parent landings.
- Stop-the-line (`land.stop_the_line`): `off`, `warn` (default) or `refuse` while the latest watch run is red.
- Retention: logs and run directories older than `land.retain_days` are deleted by `fleet prune`.

### Second opinion (`second`)

`fleet ask consult|review-spec|review-code|verify|build`. The second model is a command template from a preset (`codex`, `claude`) or `second.command`. Reviews are blind by construction: a fresh process in a throwaway worktree, given the artifact and a fixed prompt template, never the author's conclusions. Output goes to `<state>/reviews/`. A review returns a verdict header that the wrapper parses. Exit codes for `fleet ask`: 0 approve; 2 changes requested; 3 refused before anything was sent, which includes usage errors and a project that has not opted in; 4 the tool failed, timed out, said nothing, or gave a verdict that could not be parsed. `consult` and `build` exit 0 on success. Usage errors exit 3 here, not 2, because 2 means changes requested. The outer sandbox exists on macOS only (`sandbox-exec`). It denies writes outside the temp directories, the preset's state directory and `second.sandbox_writable` (the working directory is writable for `build` only), and reads of `guards.protected_paths`. Elsewhere, or with `second.sandbox = "off"`, there is no outer sandbox: the job runs with the tool's own read-only or write flag after a printed warning. [second-opinion.md](second-opinion.md) lists what it does not protect.

### Ledgers (`tidy`)

`fleet init` creates `fleet/queue.md` (open work, one line per row), `fleet/decisions.md` (one line per decision) and `fleet/for-human.md` (open items for the human). `fleet lint` enforces line length and file size. `fleet prune` moves finished rows and old decisions to `fleet/archive/`, deletes expired runtime state, and reports what it removed.

The ledger files are tracked by default. Reads (`fleet sweep`, through `tidy.open_rows`) use `tidy.ledger_dir`, the primary clone's landed copy. `fleet lint` and `fleet prune` use `tidy.edit_dir`, the checkout the command runs in, and the result lands like any other change. Run in the primary clone of a worktree project with tracked ledger files, `fleet prune` skips the archive step so it never dirties the primary. [config.md](config.md) covers the local-only alternative.

## Testing

`pytest` over `tests/`. Tests build throwaway git repositories under a temp directory and call handlers with synthetic hook payloads; nothing touches a real Claude Code session or the network. Typers, the second-model command, its sandbox and the push are exercised only through a dry-run seam (`FLEETKIT_DRYRUN=1` records what would be typed or executed). The suite does not prove that those paths work against a real terminal or a real tool.
