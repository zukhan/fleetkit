# Contributing

Read [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) first. It is the contract between modules, and a
change that breaks it should change that file in the same commit.

## Ground rules

- Python 3.9 or newer, standard library only. No third-party imports at runtime.
- One process per hook event. A handler does not start another interpreter on the hot path, and does
  nothing slower than a couple of git plumbing calls.
- A handler fails open: return `None` for anything unexpected. The only fail-closed path is the
  destructive-delete guard on a command it cannot parse.
- State goes under the state directory, inside the module's own subdirectory, through the helpers in
  `state.py`. Anything that grows gets a cap or a `prune(project)` function.
- A new setting goes in `config.DEFAULTS` and in `templates/fleet.toml` with a comment. A test keeps
  the two identical.
- Rule text, skills and docs carry no history: no dates, no ticket ids, no incident stories. Say what
  the rule is and why in one clause. History goes in `CHANGELOG.md`.
- Before adding a special case for one role or one project, look for the general switch it should be.

## Tests

```
python3 -m pip install pytest
python3 -m pytest -q
```

A new module comes with its own `tests/test_<module>.py`. The shared plumbing (cli, config, dispatch,
gitcmd, hookio, session, state) is covered by `tests/test_foundation.py` and `tests/test_integration.py`. Use the fixtures in `tests/conftest.py`: `repo` is a
throwaway git repository with an empty `fleet.toml`, `event` builds one hook event, `hook` runs the
whole dispatcher. Cover the refusals as well as the happy path. Anything that would type into a
terminal, run a second model or push must honour `FLEETKIT_DRYRUN=1`, which the fixtures always set.

Check the plugin files with `claude plugin validate .`, and try a change for real with
`claude --plugin-dir .` in a scratch project.
