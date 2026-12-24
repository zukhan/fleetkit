# fleetkit

Run several Claude Code sessions on one repository without them stepping on each other.

fleetkit is a Claude Code plugin. It gives a team of sessions (one coordinator, a few parallel
"lanes", optional standing roles) the plumbing they need: context that clears itself and resumes
from a checkpoint, guards against the expensive accidents, one worktree per change, a guarded way
to land work, a failure ledger, and a blind review from a second model.

It is also useful with a single session. Each part is switched on or off in one config file. While
the plugin is enabled, a short Python process starts on every tool call, prompt and stop (about a
tenth of a second). In a project with a `fleet.toml` it runs the hooks. Anywhere else it exits at
once and changes nothing.

## What it does

| Part | What you get | Docs |
|---|---|---|
| Context autopilot | A session that grows past a soft line is told to wrap up or write a checkpoint. Past a hard line it must. Then `/clear` is typed for it and the checkpoint is injected into the fresh context. | [context-autopilot](docs/context-autopilot.md) |
| Guards | Refuses recursive deletes outside worktrees and temp directories, edits of tracked files in the primary clone, and tool calls that name a protected path. | [guards](docs/guards.md) |
| Agent caps | A subagent is warned, then stopped, at a context size and a turn count you set per agent type. | [guards](docs/guards.md) |
| Lanes and claims | `fleet wt new` gives each change its own worktree and branch. Claims say which session owns which lane. A file inbox reaches the coordinator. `fleet sweep` shows only what changed. | [lanes](docs/lanes.md) |
| Landing | `fleet land integrate` merges a branch in memory, runs your preflight commands on the merged tree, and only then moves the protected branch. An optional git hook makes it the only way in. | [landing](docs/landing.md) |
| Ledger and watch | `fleet watch` runs your tests when the protected branch moves, files failures in a small SQLite ledger and bisects a new red to the landing that caused it. | [landing](docs/landing.md) |
| Second opinion | `fleet ask` sends a spec or a diff to a second model's command-line tool for a blind review with a fixed verdict format, or hands it a build job. | [second-opinion](docs/second-opinion.md) |
| Roles | Skills for a coordinator, a lane, a fixer, a tester and a designer, and three subagent types (builder, mechanic, reviewer). | [roles](docs/roles.md), [process](docs/process.md) |

[docs/lessons.md](docs/lessons.md) is a short list of what running a fleet taught, and is worth
reading even if you install nothing.

## Requirements

- Claude Code
- Python 3.9 or newer (standard library only; nothing to `pip install`)
- git (2.38 or newer for `fleet land`)
- Optional: tmux or iTerm2, so `/clear` can be typed for you
- Optional: a second model's CLI (`codex` or `claude`) for `fleet ask`

macOS and Linux. Windows is untested. See [what is tested and what is not](#what-is-tested-and-what-is-not).

## Install

In Claude Code:

```
/plugin marketplace add zukhan/fleetkit
/plugin install fleetkit@fleetkit
```

Or try it from a checkout without installing:

```
git clone https://github.com/zukhan/fleetkit
claude --plugin-dir ./fleetkit
```

Then, in the project you want to use it on:

```
fleet init --commit   # writes fleet.toml and the fleet/ ledger files, and commits only those
fleet doctor          # checks the setup
```

Plain `fleet init` writes the files and leaves the commit to you, in your own terminal. A Claude
session cannot make that commit: once `fleet.toml` exists, the guard refuses `git add` and
`git commit` in the primary clone, on purpose. Hooks do nothing in a project without `fleet.toml`.
More detail, including using `fleet` from an ordinary shell: [docs/install.md](docs/install.md).

## A first hour

Start small. One session, no coordinator:

1. `fleet init --commit`, then read `fleet.toml`. Every value in it is the default and every line has a comment.
2. Work as usual. When the session passes 150k tokens it is advised to checkpoint. It writes a
   `RESUME_STATE.md`, runs `fleet ctx stage --checkpoint <path>`, and at the end of the turn the
   context is cleared and the work resumes from the checkpoint.
3. Make each change in its own worktree: `fleet wt new fix-login` creates `../<repo>-fix-login`, a
   sibling of the clone. Edit there, commit, then `fleet land integrate fix-login` and
   `fleet wt done fix-login`.

When that feels normal, add a second lane in another terminal (`/fleetkit:lane`), then a
coordinator (`/fleetkit:chief`) once you are tired of being the one who notices that a lane is stuck.

## Commands

```
fleet init | doctor
fleet ctx status | stage | floor | cancel
fleet claim take | release | list | mine
fleet wt new | done | list | sweep
fleet chief register | show          fleet inbox send | list | done
fleet mode show | builder claude|second
fleet sweep
fleet land check | integrate | install | uninstall | status
fleet issues file | list | show | claim | fixed | resolve | reassign | note
fleet watch run | status | loop
fleet ask consult | review-spec | review-code | verify | build
fleet lint | prune
fleet hook <Event>
```

`fleet <command> --help` describes each one. `fleet hook <Event>` runs one hook by hand, with the
hook JSON on stdin, for debugging.

## Design in one paragraph

One Python process per hook event runs every enabled handler; a handler that fails is logged and
skipped, so the plugin cannot break a session. Runtime state lives in `<git-common-dir>/fleetkit/`,
which all worktrees share and git never tracks. Identity is the Claude Code session id. Anything
that changes week to week (who builds, who coordinates) is a state file set by one command, not a
rule restated in prose. Every ledger has a size limit and a prune command.
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) is the full contract.

## What it is not

- Not a security boundary. The guards stop accidents by a cooperating model. They do not contain a
  hostile one, and the landing hook can be bypassed by anyone who reads how it works.
- Not a scheduler or a daemon. Nothing runs unless a Claude Code hook or a `fleet` command runs it.
  `fleet watch loop` is the one long-running command, and it is optional.
- Not tied to one second model. Presets exist for two CLIs; any command that reads a prompt and
  prints an answer can be configured.

## What is tested and what is not

The test suite and one live Claude Code run on macOS cover hooks firing, the guards, agent caps,
landing and worktrees. Not exercised end to end: typing `/clear` into a real tmux pane or iTerm2
window, a live second-model run, the macOS sandbox actually enforcing its profile, Linux beyond the
unit tests, and Windows at all. The tests reach those paths only through the dry-run switch
(`FLEETKIT_DRYRUN=1`), which records what would be typed or run. Treat them as unproven.

## Turning it off and uninstalling

Start Claude Code with `FLEETKIT_DISABLE` set to any value except `0`, `false`, `no` or `off`
(`FLEETKIT_DISABLE=1 claude`) and every hook exits at once and does nothing. `fleet` commands still
work. Removing `fleet.toml` opts the project out. Each part also has its own switch in `fleet.toml`.

To uninstall, run `fleet land uninstall` in each project where you installed the landing hook, then
`/plugin uninstall fleetkit@fleetkit`. What stays behind in a project is `fleet.toml`, `fleet/` and
the state directory `.git/fleetkit/`. All three can be deleted.

## Licence

MIT. See [LICENSE](LICENSE). A copy of tomli (MIT) is vendored for Python versions without `tomllib`.
