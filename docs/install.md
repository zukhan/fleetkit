# Install and set up

## Requirements

- Claude Code.
- Python 3.9 or newer on `PATH` as `python3`. Only the standard library is used.
- git. `fleet land` needs 2.38 or newer (for `git merge-tree --write-tree`); everything else works on older versions.
- Optional: tmux or iTerm2, so the context autopilot can type `/clear` for you.
- Optional: the command-line tool of a second model (`codex` or `claude`), for `fleet ask`.

If `python3` is missing, the hooks exit quietly and do nothing.

## Install the plugin

From the marketplace in this repository:

```
/plugin marketplace add zukhan/fleetkit
/plugin install fleetkit@fleetkit
```

From a local checkout, for trying it or for developing it:

```
git clone https://github.com/zukhan/fleetkit
claude --plugin-dir /path/to/fleetkit
```

While the plugin is enabled, its `bin/` directory is on the `PATH` of the Bash tool, so sessions can
run `fleet` directly. The role skills appear as `/fleetkit:chief`, `/fleetkit:lane`, `/fleetkit:fixer`,
`/fleetkit:tester` and `/fleetkit:designer`, and the subagent types as `fleetkit:builder`,
`fleetkit:mechanic` and `fleetkit:reviewer`.

## Opt a project in

Run this in the project's primary clone (the checkout that has the protected branch):

```
fleet init --commit
```

It writes, and with `--commit` also commits:

- `fleet.toml`: the configuration, with every default spelled out and commented.
- `fleet/queue.md`, `fleet/decisions.md`, `fleet/for-human.md`: the three ledger files.
- `fleet/RESUME_STATE.template.md`: the checkpoint template sessions copy from.

Existing files are kept. `fleet init --claude-md` also adds a short block of working rules to
`CLAUDE.md` between two marker comments, and `--agents-md` does the same for `AGENTS.md`. Running it
again replaces the block rather than adding a second one.

`--commit` stages the files init owns and commits only those on the current branch. Anything else
you had staged stays staged. It refuses outside a git repository, during a merge or rebase, and on a
detached HEAD. When the files are already committed and unchanged it says so and exits 0. Run it
again after you edit `fleet.toml` by hand to commit the edit. If the landing hook is installed, this
commit is let through the same way `fleet land integrate` is.

Without `--commit`, commit `fleet.toml` and `fleet/` yourself, in your own terminal. A Claude session
cannot do it for you: once `fleet.toml` exists, the guard refuses `git add` and `git commit` in the
primary clone, on purpose, and a new worktree does not carry untracked files.

The configuration is always read from the primary clone, so a change to `fleet.toml` takes effect
when it lands, not when a branch edits it.

Add `RESUME_STATE.md` to the project's `.gitignore`. Sessions save checkpoints under that name in the
worktree root, and an untracked file makes `fleet wt done` stop and ask for `--discard-untracked`.

Then check the setup:

```
fleet doctor
```

It reports the Python and git versions, whether the config parses, whether hooks have fired, any
logged hook errors, whether `/clear` can be typed in this terminal, and whether the second model's
tool is installed. It exits 1 only for a failure that stops fleetkit from working.

## Optional steps

- `fleet land install` adds a git hook that lets only `fleet land integrate` move the protected
  branch. See [landing](landing.md).
- Allow the command without prompts by adding a permission rule to the project's
  `.claude/settings.json`:

  ```json
  {"permissions": {"allow": ["Bash(fleet:*)"]}}
  ```

- To use `fleet` from an ordinary shell (for `fleet watch loop`, or to look at state by hand), put
  the plugin's `bin/` on your `PATH` or link it:

  ```
  ln -s /path/to/fleetkit/bin/fleet ~/.local/bin/fleet
  ```

  Outside a Claude Code session there is no session id. Commands that need one (claims, `fleet ctx
  stage`) read `FLEETKIT_SESSION_ID`.

## Where state lives

Runtime state is in `<git-common-dir>/fleetkit/` (normally `.git/fleetkit/` in the primary clone).
Every worktree of the repository shares it and git never tracks it. A project that is not a git
repository uses `.fleet/` in its root; add that to your ignore file.

`fleet prune` deletes expired state. Deleting the whole directory is safe: it resets claims, the
session registry and the ledger, and nothing else.

## Turning it off

| To do this | Do this |
|---|---|
| Silence every hook for one session | start it with `FLEETKIT_DISABLE=1` (any value except `0`, `false`, `no` or `off`) |
| Opt a project out | delete `fleet.toml` from the protected branch |
| Turn one part off | set its switch in `fleet.toml`, see [config](config.md) |
| Remove the landing hook | `fleet land uninstall` |
| Remove the plugin | `/plugin uninstall fleetkit@fleetkit` |
| Remove what is left in a project | run `fleet land uninstall` first, then delete `.git/fleetkit/`, `fleet.toml` and `fleet/` |

## Developing fleetkit

```
python3 -m pip install pytest
python3 -m pytest -q
```

Tests build throwaway git repositories and call the hook handlers with synthetic payloads. They do
not need Claude Code, a second model or the network. See [CONTRIBUTING](../CONTRIBUTING.md).
