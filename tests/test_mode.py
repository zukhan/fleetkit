import datetime
import json

import pytest

from conftest import tool
from fleetkit import FleetError, cli, dispatch, mode, state

GUARD = '[builder]\nroute_guard = true\nroute_paths = ["src", "tests/"]\nroute_max_lines = 3\n'
BIG = "line\n" * 4
SMALL = "line\n" * 3


def run(monkeypatch, repo, argv):
    monkeypatch.chdir(repo)
    monkeypatch.setenv("FLEETKIT_SESSION_ID", "s-chief")
    return cli.main(["mode"] + argv)


def test_default_is_claude(project):
    assert mode.current(project) == {"builder": "claude", "until": None, "set_at": None, "set_by": None}
    (project.state_dir).mkdir(parents=True, exist_ok=True)
    (project.state_dir / "mode.json").write_text("not json")
    assert mode.current(project)["builder"] == "claude"
    (project.state_dir / "mode.json").write_text('{"builder": "someone"}')
    assert mode.current(project)["builder"] == "claude"


def test_set_and_expire(project, monkeypatch):
    mode.set_builder(project, "second", until=state.now() + 600, by="s-chief")
    cur = mode.current(project)
    assert cur["builder"] == "second" and cur["set_by"] == "s-chief" and cur["until"] > state.now()
    stored = state.read_json(project.state_dir / "mode.json")
    assert sorted(stored) == ["builder", "set_at", "set_by", "until"]
    real = state.now
    monkeypatch.setattr(state, "now", lambda: real() + 601)
    assert mode.current(project) == {"builder": "claude", "until": None, "set_at": None, "set_by": None}
    with pytest.raises(FleetError):
        mode.set_builder(project, "nobody")


def test_parse_until():
    now = 1_000_000.0
    assert mode.parse_until("+90m", now) == now + 5400
    assert mode.parse_until("+8h", now) == now + 8 * 3600
    assert mode.parse_until("+2d", now) == now + 2 * 86400
    day = mode.parse_until("2031-03-04", now)
    assert datetime.datetime.fromtimestamp(day) == datetime.datetime(2031, 3, 4, 0, 0)
    minute = mode.parse_until("2031-03-04T15:30", now)
    assert datetime.datetime.fromtimestamp(minute) == datetime.datetime(2031, 3, 4, 15, 30)
    for bad in ("90m", "+90", "+3w", "tomorrow", "2031-13-01", ""):
        with pytest.raises(FleetError):
            mode.parse_until(bad, now)
    with pytest.raises(FleetError) as exc:
        mode.parse_until("1999-01-01")
    assert "past" in str(exc.value)


def test_cli_show_and_builder(monkeypatch, repo, project, capsys):
    assert run(monkeypatch, repo, ["show"]) == 0
    assert capsys.readouterr().out.strip() == "builder: claude"
    assert run(monkeypatch, repo, ["builder", "second", "--until", "+8h"]) == 0
    out = capsys.readouterr().out
    assert "builder: second, until " in out and "fleet ask build" in out
    cur = mode.current(project)
    assert cur["builder"] == "second" and cur["set_by"] == "s-chief"
    assert 7.9 * 3600 < cur["until"] - state.now() <= 8 * 3600
    assert run(monkeypatch, repo, ["show", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["builder"] == "second"
    assert run(monkeypatch, repo, ["builder", "claude"]) == 0
    assert mode.current(project)["builder"] == "claude"
    assert run(monkeypatch, repo, ["builder", "second", "--until", "soon"]) == 1
    assert "+90m" in capsys.readouterr().err
    assert mode.current(project)["builder"] == "claude"  # a refused switch changes nothing
    with pytest.raises(SystemExit):
        run(monkeypatch, repo, ["builder", "third"])
    assert run(monkeypatch, repo, []) == 2


def test_session_start_note_only_in_second_mode(project, event):
    assert mode.on_session_start(event("SessionStart")) is None
    mode.set_builder(project, "second")
    res = dispatch.run_handlers(event("SessionStart"), ["mode:on_session_start"])
    assert len(res.context) == 1 and "fleet ask build" in res.context[0]
    assert "design, review and decisions" in res.context[0] and len(res.context[0]) < 400
    mode.set_builder(project, "claude")
    assert mode.on_session_start(event("SessionStart")) is None


def test_route_guard_denies_large_edits_under_routed_paths(repo, set_config, event):
    project = set_config(GUARD)
    mode.set_builder(project, "second")
    target = str(repo / "src" / "app.py")
    res = mode.on_pre_tool(event("PreToolUse", **tool("Write", file_path=target, content=BIG)))
    assert res.deny and "fleet ask build" in res.deny and "src/app.py" in res.deny
    assert mode.on_pre_tool(event("PreToolUse", **tool(
        "Edit", file_path=target, old_string="a", new_string=BIG))).deny
    assert mode.on_pre_tool(event("PreToolUse", **tool("MultiEdit", file_path=target, edits=[
        {"old_string": "a", "new_string": "1\n2\n"}, {"old_string": "b", "new_string": "3\n4\n"}]))).deny
    # subagents are routed too, and a relative path resolves against the worktree root
    assert mode.on_pre_tool(event("PreToolUse", agent_id="a1", **tool(
        "Write", file_path="tests/test_x.py", content=BIG))).deny
    res = dispatch.run_handlers(event("PreToolUse", **tool("Write", file_path=target, content=BIG)),
                                ["mode:on_pre_tool"])
    assert res.deny


def test_route_guard_allows_everything_else(repo, set_config, event):
    project = set_config(GUARD)
    mode.set_builder(project, "second")
    src = str(repo / "src" / "app.py")

    def check(name="Write", **tool_input):
        return mode.on_pre_tool(event("PreToolUse", **tool(name, **tool_input)))

    assert check(file_path=src, content=SMALL) is None                      # at the limit
    assert check("Edit", file_path=src, old_string=BIG, new_string="x") is None
    assert check(file_path=str(repo / "docs" / "notes.md"), content=BIG) is None   # not routed
    assert check(file_path=str(repo / "srcs" / "a.py"), content=BIG) is None       # prefix, not a path
    assert check(file_path=str(repo.parent / "elsewhere" / "src" / "a.py"), content=BIG) is None
    assert check("Bash", command="echo hi") is None
    assert check("NotebookEdit", notebook_path=src, new_source=BIG) is None
    assert check(content=BIG) is None                                       # no path to judge
    mode.set_builder(project, "claude")
    assert check(file_path=src, content=BIG) is None                        # mode is claude


def test_route_guard_is_off_unless_configured(repo, project, set_config, event):
    mode.set_builder(project, "second")
    ev = event("PreToolUse", **tool("Write", file_path=str(repo / "src" / "a.py"), content=BIG))
    assert mode.on_pre_tool(ev) is None  # route_guard defaults to false
    set_config("[builder]\nroute_guard = true\n")
    ev = event("PreToolUse", **tool("Write", file_path=str(repo / "src" / "a.py"), content=BIG))
    assert mode.on_pre_tool(ev) is None  # no routed paths


def test_route_guard_uses_the_files_own_worktree(repo, set_config, worktree, event):
    project = set_config(GUARD)
    mode.set_builder(project, "second")
    wt = worktree("feature")
    # the session sits in the primary clone and edits a linked worktree by absolute path
    res = mode.on_pre_tool(event("PreToolUse", cwd=repo, **tool(
        "Write", file_path=str(wt / "src" / "deep" / "new.py"), content=BIG)))
    assert res.deny and "src/deep/new.py" in res.deny
    assert mode.on_pre_tool(event("PreToolUse", cwd=wt, **tool(
        "Write", file_path=str(wt / "README.md"), content=BIG))) is None
