import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import ROOT, git, make_payload
from fleetkit import cli, config, dispatch, hookio, session, state


def test_no_config_means_no_project(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    git(plain, "init", "-q", "-b", "main")
    assert config.find_project(plain) is None
    assert config.find_project(plain, require_config=False).cfg.get("context.soft") == 150000
    assert dispatch.run("PreToolUse", make_payload("PreToolUse", plain)) is None


def test_config_is_read_from_primary_clone(repo, worktree, set_config):
    set_config("[context]\nsoft = 90000\n")
    wt = worktree("feature")
    (wt / "fleet.toml").write_text("[context]\nsoft = 1\n")
    p = config.find_project(wt / "sub" / "dir")
    assert p.root == wt and p.primary == repo
    assert p.cfg.get("context.soft") == 90000
    assert p.cfg.get("context.hard") == 300000
    assert p.state_dir == repo / ".git" / "fleetkit"
    assert p.is_primary(repo / "README.md") and not p.is_primary(wt / "README.md")


def test_broken_config_falls_back_and_reports(set_config, hook):
    p = set_config("[context\nsoft = ")
    assert p.cfg.error and p.cfg.get("context.soft") == 150000
    p = set_config('[context]\nsoft = "many"\n[agents.turn_caps]\nmine = 7\n')
    assert "context.soft" in p.cfg.error and p.cfg.get("context.soft") == 150000
    assert p.cfg.get("agents.turn_caps.mine") == 7
    assert "fleet.toml" in hook("SessionStart", source="startup")["systemMessage"]


def test_template_matches_defaults():
    assert config.loads((ROOT / "templates" / "fleet.toml").read_text()) == config.DEFAULTS


def test_non_git_project_uses_dot_fleet(tmp_path):
    d = tmp_path / "nogit"
    (d / "a").mkdir(parents=True)
    (d / "fleet.toml").write_text("")
    p = config.find_project(d / "a")
    assert p.root == Path(os.path.realpath(str(d))) and p.state_dir.name == ".fleet"


def test_state_helpers(project):
    p = state.path(project, "claims", "lane-1.json")
    assert state.create_exclusive(p, {"a": 1}) is True
    assert state.create_exclusive(p, {"a": 2}) is False
    assert state.read_json(p) == {"a": 1}
    state.write_json(p, {"a": 3})
    assert state.read_json(p) == {"a": 3}
    assert state.read_json(p.with_name("missing.json"), "d") == "d"
    with state.lock(project, "land"):
        with pytest.raises(state.LockTimeout):
            with state.lock(project, "land", timeout=0.2):
                pass
    state.log(project, "hooks", "hello")
    assert "hello" in (project.state_dir / "log" / "hooks.log").read_text()
    assert state.safe_name("../a b") == "_a_b" or "/" not in state.safe_name("../a b")


def test_session_registry_and_identity(project, repo, monkeypatch):
    assert session.current_id({"session_id": "abc"}) == "abc"
    monkeypatch.setenv("TMUX_PANE", "%3")
    monkeypatch.setenv("CLAUDE_PID", "4242")
    session.touch(project, make_payload("SessionStart", repo, session_id="abc", model="m"))
    rec = session.load(project, "abc")
    assert rec["term"]["tmux_pane"] == "%3" and rec["host_pid"] == 4242 and rec["cwd"] == str(repo)
    assert session.current_id(None, project) == "abc"
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "env-id")
    assert session.current_id() == "env-id"
    assert [s["session_id"] for s in session.all(project)] == ["abc"]
    assert session.prune(project, max_age_days=-1) == 1


def test_encode_shapes():
    deny = hookio.encode("PreToolUse", hookio.Result(deny="no", context=["why"]))
    assert deny["hookSpecificOutput"] == {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                          "permissionDecisionReason": "no", "additionalContext": "why"}
    block = hookio.encode("Stop", hookio.Result(block="keep going", system=["note"]))
    assert block == {"decision": "block", "reason": "keep going", "systemMessage": "note"}
    assert hookio.encode("Stop", hookio.Result(deny="ignored")) is None
    long = hookio.encode("SessionStart", hookio.Result(context=["x" * 20000]))
    assert len(long["hookSpecificOutput"]["additionalContext"]) <= hookio.CONTEXT_CAP
    assert hookio.encode("Stop", hookio.Result(context=["c"])) == {"systemMessage": "c"}


def test_dispatch_isolates_a_failing_handler(event, project, monkeypatch):
    def boom(ev):
        raise RuntimeError("kaboom")

    def deny(ev):
        return hookio.Result(deny="first", context="a")

    def deny2(ev):
        return hookio.Result(deny="second", context=["b"])

    monkeypatch.setattr(dispatch, "_load", lambda spec: {"boom": boom, "d1": deny, "d2": deny2}[spec])
    res = dispatch.run_handlers(event("PreToolUse", tool_name="Bash"), ["boom", "d1", "d2"])
    assert res.deny == "first" and res.context == ["a", "b"]
    assert "kaboom" in (project.state_dir / "log" / "hooks.log").read_text()


def test_fleet_hook_usage(capsys):
    assert dispatch.cli("hook", ["--help"]) == 0
    assert capsys.readouterr().out == "usage: fleet hook <Event>  (hook JSON on stdin)\n"
    assert dispatch.cli("hook", []) == 2
    out, err = capsys.readouterr()
    assert out == "" and err == "usage: fleet hook <Event>  (hook JSON on stdin)\n"


def test_disable_switch(hook, monkeypatch):
    monkeypatch.setenv("FLEETKIT_DISABLE", "1")
    assert hook("SessionStart", source="startup") is None


def test_disable_switch_reads_zero_as_off(hook, repo, monkeypatch):
    command = {"tool_name": "Bash", "tool_input": {"command": "git add README.md"}}
    for value in ("0", "false", "No", " off "):
        monkeypatch.setenv("FLEETKIT_DISABLE", value)
        assert hook("PreToolUse", **command), value          # the hooks stay on
    monkeypatch.setenv("FLEETKIT_DISABLE", "yes")
    assert hook("PreToolUse", **command) is None
    shim = ROOT / "hooks" / "run"
    payload = json.dumps({"cwd": str(repo), "session_id": "s", **command})
    for value, refused in (("1", False), ("yes", False), ("0", True), ("FALSE", True),
                           ("No", True), (" off ", True), ("  ", True)):
        out = subprocess.run([str(shim), "PreToolUse"], input=payload, stdout=subprocess.PIPE,
                             universal_newlines=True, env=dict(os.environ, FLEETKIT_DISABLE=value))
        assert out.returncode == 0 and ("deny" in out.stdout) is refused, value


def test_session_file_that_is_not_an_object_is_replaced(project):
    path = state.path(project, "sessions", "s-odd.json")
    path.write_text("[1, 2]")
    assert session.load(project, "s-odd") == {}
    session.touch(project, {"session_id": "s-odd", "hook_event_name": "PreToolUse", "cwd": "/x"})
    assert session.load(project, "s-odd")["cwd"] == "/x"


def test_cli_table_and_entry_points(repo, capsys):
    assert cli.main([]) == 2 and cli.main(["help"]) == 0
    assert cli.main(["nope"]) == 2
    assert cli.main(["version"]) == 0
    out = subprocess.run([sys.executable, str(ROOT / "bin" / "fleet"), "version"],
                         stdout=subprocess.PIPE, universal_newlines=True)
    assert out.returncode == 0 and out.stdout.startswith("fleetkit ")
    shim = subprocess.run([str(ROOT / "hooks" / "run"), "SessionStart"], cwd=str(repo),
                          input=json.dumps(make_payload("SessionStart", repo, source="startup")),
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    assert shim.returncode == 0, shim.stderr
    assert shim.stdout.strip() == "" or json.loads(shim.stdout)


def test_every_command_and_handler_module_exists():
    import importlib
    for name, (module, _) in cli.COMMANDS.items():
        assert callable(getattr(importlib.import_module("fleetkit." + module), "cli")), name
    for specs in dispatch.HANDLERS.values():
        for spec in specs:
            assert callable(dispatch._load(spec)), spec


def test_dryrun_reads_the_variable_one_way(monkeypatch):
    for value in ("1", "true", "TRUE", "yes", " on ", "2", "anything"):
        monkeypatch.setenv("FLEETKIT_DRYRUN", value)
        assert state.dryrun() is True, value
    for value in ("", "0", "false", "False", "no", "OFF", "  0  "):
        monkeypatch.setenv("FLEETKIT_DRYRUN", value)
        assert state.dryrun() is False, value
    monkeypatch.delenv("FLEETKIT_DRYRUN")
    assert state.dryrun() is False
