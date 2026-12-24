"""The real modules working together: no fleetkit module is stubbed or patched here.

Each test drives the plugin the way a session or a person would: the ``fleet``
command table, the hook dispatcher with every handler, and the two entry-point
scripts as separate processes.
"""
import json
import os
import subprocess

import pytest

from conftest import ROOT, commit_file, git, make_payload, tool, write_transcript
from fleetkit import cli, config, dispatch, hookio, tidy

EVERYTHING_ON = """
[builder]
route_guard = true
route_paths = ["src/**"]
[guards]
protected_paths = ["secrets/**"]
[land]
auto_push = true
[second]
autosave_agent_types = ["*"]
"""


def fleet(capsys, *argv):
    """Run one ``fleet`` command in-process. Returns (exit code, stdout, stderr)."""
    capsys.readouterr()
    code = cli.main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


def clean_env():
    """The test's environment without anything that would lend pytest's import path to a child."""
    env = dict(os.environ)
    for var in ("PYTHONPATH", "PYTHONHOME", "CLAUDE_PLUGIN_ROOT"):
        env.pop(var, None)
    return env


def spawn(argv, cwd, stdin=""):
    return subprocess.run([str(a) for a in argv], cwd=str(cwd), input=stdin, env=clean_env(),
                          universal_newlines=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          timeout=60)


@pytest.fixture
def lane(repo, monkeypatch, capsys):
    """A change taken through the whole lane flow. Returns (repo, worktree path, commit sha)."""
    monkeypatch.chdir(repo)
    monkeypatch.setenv("FLEETKIT_SESSION_ID", "s-lane")
    code, out, err = fleet(capsys, "wt", "new", "feature")
    assert code == 0, err
    path = repo.parent / "proj-feature"
    assert path.is_dir() and str(path) in out
    assert git(path, "rev-parse", "--abbrev-ref", "HEAD") == "feature"
    assert "feature" in fleet(capsys, "claim", "mine")[1]
    sha = commit_file(path, "src/feature.py", "VALUE = 1\n", "add the feature")

    code, out, err = fleet(capsys, "land", "check", "feature")
    assert code == 0, out + err
    assert git(repo, "rev-parse", "main") != sha  # a check lands nothing
    code, out, err = fleet(capsys, "land", "integrate", "feature")
    assert code == 0, out + err
    assert "landed feature on main" in out
    return repo, path, sha


def test_bootstrap_init_commit_then_first_worktree(tmp_path, monkeypatch, capsys):
    """A session can opt a fresh repository in: the guard refuses `git add`, `fleet init --commit` works."""
    d = tmp_path / "fresh"
    d.mkdir()
    git(d, "init", "-q", "-b", "main")
    commit_file(d, "README.md", "hello\n", "init")
    d = type(d)(os.path.realpath(str(d)))
    monkeypatch.chdir(d)
    monkeypatch.setenv("FLEETKIT_SESSION_ID", "s-boot")
    assert fleet(capsys, "init")[0] == 0

    def pre(command):
        return dispatch.run("PreToolUse", make_payload("PreToolUse", d, **tool("Bash", command=command)))

    refused = pre("git add fleet.toml fleet")
    assert refused["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert pre("fleet init --commit") is None

    code, out, err = fleet(capsys, "init", "--commit")
    assert code == 0, out + err
    assert git(d, "status", "--porcelain") == ""
    code, out, err = fleet(capsys, "wt", "new", "first")
    assert code == 0, out + err
    path = d.parent / "fresh-first"
    assert (path / "fleet.toml").is_file() and (path / "fleet" / "queue.md").is_file()


def test_lane_flow_from_worktree_to_landed_and_cleaned_up(lane, capsys):
    repo, path, sha = lane
    git(repo, "merge-base", "--is-ancestor", sha, "main")  # raises unless main holds the commit
    assert (repo / "src" / "feature.py").read_text() == "VALUE = 1\n"
    assert git(repo, "status", "--porcelain") == ""
    assert "feature" in fleet(capsys, "land", "status")[1]
    assert "nothing to land" in fleet(capsys, "land", "check", "feature")[1]

    code, out, err = fleet(capsys, "wt", "done", "feature")
    assert code == 0, out + err
    assert not path.exists()
    assert git(repo, "branch", "--list", "feature") == ""
    assert str(path) not in git(repo, "worktree", "list")
    assert "feature" not in fleet(capsys, "claim", "mine")[1]
    assert fleet(capsys, "wt", "list") == (0, "no linked worktrees\n", "")


def test_sweep_reports_the_landing_then_goes_quiet(lane, capsys):
    code, out, err = fleet(capsys, "sweep")
    assert code == 0, err
    assert out.strip() and "feature" in out
    code, data, err = fleet(capsys, "sweep", "--all", "--json")
    assert code == 0, err
    assert isinstance(json.loads(data), dict)
    code, again, err = fleet(capsys, "sweep")
    assert code == 0 and again.strip() and again != out  # the cursor moved


def test_prune_calls_every_module(lane, capsys):
    project = config.find_project(lane[0])
    dry = tidy.prune(project, dry_run=True)
    assert dry["errors"] == [] and dry["removed"] == {}
    real = tidy.prune(project)
    assert real["errors"] == []
    assert set(tidy.PRUNERS) <= set(real["removed"])
    assert all(isinstance(v, list) for v in real["removed"].values())
    code, out, err = fleet(capsys, "prune")
    assert code == 0, out + err
    assert fleet(capsys, "prune", "--dry-run")[0] == 0
    assert fleet(capsys, "lint")[0] == 0


def tool_shapes(root):
    return [
        tool("Bash", command="git status --short && ls", description="look around"),
        tool("Bash", command="rm -rf /usr/local/fleetkit-test-dir"),
        tool("Bash", command="fleet ctx status"),
        tool("Write", file_path=str(root / "src" / "new.py"), content="x = 1\n"),
        tool("Write", file_path=str(root / "MEMORY.md"), content="- note\n"),
        tool("Edit", file_path=str(root / "README.md"), old_string="hello", new_string="hi"),
        tool("Edit", file_path="secrets/key.txt", old_string="a", new_string="b"),
        tool("MultiEdit", file_path=str(root / "README.md"),
             edits=[{"old_string": "hello", "new_string": "hi"}]),
        tool("Agent", subagent_type="fleetkit:builder", description="build it", prompt="Build the thing."),
        tool("Task", subagent_type="general-purpose", description="look", prompt="Find the thing."),
        tool("Read", file_path=str(root / "README.md")),
        tool("SendMessage", to="chief", message="done"),
        {"tool_name": "Bash"},  # a payload with no tool_input at all
    ]


def payloads(root, transcript):
    """Realistic payloads for every hook event, from the main session and from a subagent."""
    def p(event, **fields):
        return make_payload(event, root, transcript_path=transcript, **fields)

    sub = {"agent_id": "a-1", "agent_type": "fleetkit:builder"}
    out = [p("SessionStart", source=source) for source in ("startup", "resume", "clear", "compact")]
    out += [p("UserPromptSubmit", prompt="carry on with the next step"), p("UserPromptSubmit", **sub)]
    for shape in tool_shapes(root):
        out.append(p("PreToolUse", tool_use_id="t-1", **shape))
        out.append(p("PreToolUse", tool_use_id="t-2", **dict(shape, **sub)))
        out.append(p("PostToolUse", tool_use_id="t-1", tool_response={"success": True}, **shape))
    out += [p("Stop", stop_hook_active=False), p("Stop", stop_hook_active=True),
            p("Stop", stop_hook_active=False, background_tasks=[{"id": "b-1"}])]
    out += [p("SubagentStop", stop_hook_active=False, agent_transcript_path=transcript,
              last_assistant_message="The answer is 4.", **sub),
            p("SubagentStop", stop_hook_active=False, **sub)]
    return out


def test_every_registered_hook_event_runs_every_handler_without_raising(
        repo, set_config, worktree, tmp_path):
    registered = json.loads((ROOT / "hooks" / "hooks.json").read_text())["hooks"]
    assert set(registered) == set(dispatch.HANDLERS)
    for event, entries in registered.items():
        commands = [h["command"] for entry in entries for h in entry["hooks"]]
        assert commands == ['"${CLAUDE_PLUGIN_ROOT}/hooks/run" %s' % event]
    for specs in dispatch.HANDLERS.values():
        for spec in specs:
            assert callable(dispatch._load(spec)), spec

    project = set_config(EVERYTHING_ON)
    assert project.cfg.error is None
    (repo / "MEMORY.md").write_text("- a note\n" * 400)
    log = project.state_dir / "log" / "hooks.log"
    seen = {}
    # Below every context line, past the soft line, then past the hard line; from the primary
    # clone and from a linked worktree.
    for root in (repo, worktree("lane")):
        for tokens in (20000, 160000, 310000):
            transcript = str(write_transcript(tmp_path / ("t-%d.jsonl" % tokens), tokens))
            for payload in payloads(root, transcript):
                event = payload["hook_event_name"]
                out = dispatch.run(event, dict(payload))
                assert out is None or json.loads(json.dumps(out)) == out
                seen.setdefault(event, []).append(out)
    assert set(seen) == set(registered)
    assert any(seen["PreToolUse"]), "no guard, cap or advisory spoke on any PreToolUse payload"
    assert any(seen["Stop"]) and any(seen["PostToolUse"])
    assert not log.exists() or " raised:" not in log.read_text(), log.read_text()

    # The marker is the one the dispatcher really writes: a handler that cannot load is logged.
    ev = hookio.Event("Stop", make_payload("Stop", repo), project)
    dispatch.run_handlers(ev, ["ctx:no_such_handler"])
    assert "Stop ctx:no_such_handler raised:" in log.read_text()


def test_hook_shim_as_a_process(repo, tmp_path):
    run = ROOT / "hooks" / "run"
    assert os.access(str(run), os.X_OK)
    deny = make_payload("PreToolUse", repo, **tool("Bash", command="rm -rf /usr/local/fleetkit-test-dir"))
    proc = spawn([run, "PreToolUse"], tmp_path, json.dumps(deny))
    assert proc.returncode == 0 and proc.stderr == ""
    out = json.loads(proc.stdout)
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"

    quiet = make_payload("PreToolUse", repo, **tool("Read", file_path="README.md"))
    proc = spawn([run, "PreToolUse"], tmp_path, json.dumps(quiet))
    assert (proc.returncode, proc.stdout, proc.stderr) == (0, "", "")
    # Not a fleetkit project, not JSON, no stdin at all: always exit 0 and say nothing.
    for stdin in (json.dumps(make_payload("Stop", tmp_path)), "not json", ""):
        proc = spawn([run, "Stop"], tmp_path, stdin)
        assert (proc.returncode, proc.stdout) == (0, "")


def test_fleet_command_as_a_process(repo, tmp_path):
    fleet_bin = ROOT / "bin" / "fleet"
    assert os.access(str(fleet_bin), os.X_OK)
    proc = spawn([fleet_bin, "--help"], tmp_path)
    assert proc.returncode == 0 and proc.stderr == ""
    for name in cli.COMMANDS:
        assert name in proc.stdout
    assert spawn([fleet_bin], tmp_path).returncode == 2
    assert spawn([fleet_bin, "no-such-command"], tmp_path).returncode == 2

    proc = spawn([fleet_bin, "doctor"], repo)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "fleetkit" in proc.stdout and "FAIL" not in proc.stdout
    checks = json.loads(spawn([fleet_bin, "doctor", "--json"], repo).stdout)
    assert checks and all(c["level"] != "fail" for c in checks)

    proc = spawn([fleet_bin, "land", "status"], repo)
    assert proc.returncode == 0 and "protected branch: main" in proc.stdout
    # Outside a project a command refuses with exit 1 and one plain line.
    proc = spawn([fleet_bin, "wt", "list"], tmp_path)
    assert proc.returncode == 1 and "fleet init" in proc.stderr
    # A symlink on PATH still finds lib/.
    link = tmp_path / "fleet"
    link.symlink_to(fleet_bin)
    assert spawn([link, "--version"], tmp_path).stdout.startswith("fleetkit ")
