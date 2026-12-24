import json
import re

import pytest

from conftest import make_payload, tool, write_transcript
from fleetkit import FleetError, cli, ctx, hookio, session, state, typers

RESUME = "Resume from the injected checkpoint."


@pytest.fixture
def at(tmp_path):
    """at(tokens) -> path of a transcript whose latest usage row adds up to ``tokens``."""
    def _at(tokens, name="transcript.jsonl"):
        return str(write_transcript(tmp_path / name, tokens))
    return _at


@pytest.fixture(autouse=True)
def interactive(monkeypatch):
    """The tests may themselves run inside a headless session: start each one without the marker."""
    monkeypatch.delenv(typers.HEADLESS_ENV, raising=False)


@pytest.fixture
def tmux(monkeypatch):
    """Pretend the session runs in tmux pane %1 and that tmux is installed."""
    monkeypatch.setenv("TMUX", "/tmp/tmux-test/default,100,0")
    monkeypatch.setenv("TMUX_PANE", "%1")
    monkeypatch.setattr(typers.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(typers, "_check", owner_checks)


def owner_checks(argv, stdin_text=None):
    """Stands in for tmux and ps: every process descends from the pane's root process, 777."""
    return "S+" if "stat=" in argv else "777"


def checkpoint(repo, text="# Goal\nship it\n\n# Next actions\n1. run the tests\n", name="RESUME_STATE.md"):
    p = repo / name
    p.write_text(text)
    return p


def handoff(project, sid="s-test"):
    return ctx._load(project, sid).get("handoff")


def dryrun_lines(project):
    log = project.state_dir / "ctx" / "dryrun.log"
    return [json.loads(row) for row in log.read_text().splitlines()] if log.exists() else []


# ---------------------------------------------------------------- advisory and hard stop

def test_quiet_below_the_soft_line_and_when_usage_is_unknown(event, at):
    assert ctx.on_pre_tool(event("PreToolUse", transcript_path=at(90000), **tool("Bash", command="ls"))) is None
    assert ctx.on_pre_tool(event("PreToolUse", **tool("Bash", command="ls"))) is None
    assert ctx.on_stop(event("Stop")) is None
    assert ctx.on_prompt(event("UserPromptSubmit", prompt="hi")) is None


def test_soft_advisory_once_per_cooldown(event, project, at):
    ev = event("PreToolUse", transcript_path=at(160000), **tool("Read", file_path="x"))
    res = ctx.on_pre_tool(ev)
    assert res.deny is None and len(res.context) == 1
    assert "160k" in res.context[0] and "fleet ctx stage --checkpoint" in res.context[0]
    assert "RESUME_STATE.md" in res.context[0]
    assert ctx.on_pre_tool(ev) is None
    assert ctx.on_prompt(event("UserPromptSubmit", transcript_path=at(160000))) is None
    st = ctx._load(project, "s-test")
    st["advised_at"] -= 11 * 60
    ctx._save(project, "s-test", st)
    assert ctx.on_prompt(event("UserPromptSubmit", transcript_path=at(160000))).context


def test_floor_moves_the_soft_line(event, project, at, repo):
    session.touch(project, make_payload("Stop", repo, transcript_path=at(120000)))
    assert ctx.set_floor(project, "s-test") == 120000
    assert ctx.lines(project.cfg, ctx._load(project, "s-test")) == (220000, 300000)
    assert ctx.on_pre_tool(event("PreToolUse", transcript_path=at(200000), **tool("Read"))) is None
    assert ctx.on_pre_tool(event("PreToolUse", transcript_path=at(225000), **tool("Read"))).context


def test_floor_needs_a_measurement(project):
    with pytest.raises(FleetError, match="no usage found"):
        ctx.set_floor(project, "s-unknown")


def test_hard_line_denies_gated_tools_until_staged(event, project, repo, at):
    path = at(310000)

    def pre(name, **tool_input):
        return ctx.on_pre_tool(event("PreToolUse", transcript_path=path, **tool(name, **tool_input)))

    deny = pre("Bash", command="ls").deny
    assert "310k" in deny and "fleet ctx stage" in deny
    for name in ("Agent", "Task", "SendMessage"):
        assert pre(name).deny
    assert pre("Bash", command="git status; fleet ctx status").deny
    for name in ("Write", "Edit", "Read"):
        assert pre(name, file_path=str(repo / "RESUME_STATE.md")) is None
    assert pre("Bash", command="fleet ctx stage --checkpoint RESUME_STATE.md") is None
    assert ctx.on_prompt(event("UserPromptSubmit", transcript_path=path)).context
    assert ctx._load(project, "s-test")["hard_since"]
    ctx.stage(project, "s-test", checkpoint(repo))
    assert pre("Bash", command="ls") is None
    assert "hard_since" not in ctx._load(project, "s-test")


def test_hard_line_blocks_stop_once(event, at):
    path = at(310000)
    assert "fleet ctx stage" in ctx.on_stop(event("Stop", transcript_path=path)).block
    assert ctx.on_stop(event("Stop", transcript_path=path, stop_hook_active=True)) is None


def test_subagents_are_left_alone(event, at):
    path = at(400000)
    sub = {"agent_id": "a1", "agent_type": "builder", "transcript_path": path}
    assert ctx.on_pre_tool(event("PreToolUse", **dict(sub, **tool("Bash", command="ls")))) is None
    assert ctx.on_stop(event("Stop", **sub)) is None


def test_disabled_means_no_handler_acts(event, set_config, at):
    set_config("[context]\nenabled = false\n")
    path = at(400000)
    assert ctx.on_pre_tool(event("PreToolUse", transcript_path=path, **tool("Bash", command="ls"))) is None
    assert ctx.on_stop(event("Stop", transcript_path=path)) is None
    assert ctx.on_prompt(event("UserPromptSubmit", transcript_path=path)) is None
    assert ctx.on_session_start(event("SessionStart", source="clear")) is None


def test_hard_deny_through_the_dispatcher(hook, at):
    out = hook("PreToolUse", transcript_path=at(310000), **tool("Bash", command="ls"))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    out = hook("Stop", transcript_path=at(310000))
    assert out["decision"] == "block"


@pytest.mark.parametrize("command,ok", [
    ("fleet ctx status", True),
    ("fleet ctx stage --checkpoint RESUME_STATE.md --resume \"Resume phase 2 (tests)\"", True),
    ("cd /some/dir && FLEETKIT_SESSION_ID=abc bin/fleet ctx stage --checkpoint R.md", True),
    ("\"${CLAUDE_PLUGIN_ROOT}/bin/fleet\" ctx floor", True),
    ("fleet ctx status; rm -rf build", False),
    ("fleet ctx status | sh", False),
    ("fleet ctx stage --checkpoint $(cat x)", False),
    ("fleet ctx status\nrm -rf build", False),
    ("rm -rf build && fleet ctx status", False),
    ("fleet ctx status && rm -rf build", False),
    ("echo fleet ctx", False),
    ("fleet land integrate x", False),
    ("", False),
])
def test_only_a_plain_fleet_ctx_command_passes_the_hard_stop(command, ok):
    assert ctx.is_fleet_ctx(command) is ok


# ---------------------------------------------------------------- stage, cancel, status

def test_stage_refusals(project, repo, tmp_path, set_config):
    with pytest.raises(FleetError, match="not found"):
        ctx.stage(project, "s-test", repo / "missing.md")
    with pytest.raises(FleetError, match="empty"):
        ctx.stage(project, "s-test", checkpoint(repo, "  \n"))
    with pytest.raises(FleetError, match="limit is 20000"):
        ctx.stage(project, "s-test", checkpoint(repo, "x" * 20001))
    with pytest.raises(FleetError, match="not a text file"):
        ctx.stage(project, "s-test", checkpoint(repo, "a\x00b"))
    outside = tmp_path / "elsewhere.md"
    outside.write_text("# Goal\n")
    with pytest.raises(FleetError, match="inside the project"):
        ctx.stage(project, "s-test", outside)
    link = repo / "link.md"
    link.symlink_to(outside)
    with pytest.raises(FleetError, match="inside the project"):
        ctx.stage(project, "s-test", link)
    good = checkpoint(repo)
    assert handoff(project) is None
    for bad in ("/compact", "!rm -rf x", "# remember this", "&bg", "-x", "run `id` now", "a; b", "x" * 201,
                "\n", "\x07"):
        h = ctx.stage(project, "s-test", good, resume=bad)  # not refused: the default line is used
        assert h["resume"] == RESUME and len(h["notes"]) == 1 and "--resume line will not be typed" in h["notes"][0]
    assert "notes" not in handoff(project) and ctx.cancel(project, "s-test")
    small = set_config("[context]\ncheckpoint_max_bytes = 10\n")
    with pytest.raises(FleetError, match="limit is 10"):
        ctx.stage(small, "s-test", good)


def test_stage_accepts_the_state_dir_and_cleans_the_resume_line(project, repo):
    inside_state = state.path(project, "ctx", "RESUME.md")
    inside_state.write_text("# Goal\n")
    h = ctx.stage(project, "s-test", inside_state, resume="  Resume stream\talpha\x1b now\nsecond line")
    assert h["resume"] == "Resume stream alpha now" and h["state"] == "staged" and h["notes"] == []
    assert ctx.stage(project, "s-test", checkpoint(repo))["resume"] == RESUME
    assert ctx.cancel(project, "s-test") is True
    assert ctx.cancel(project, "s-test") is False
    assert handoff(project) is None
    assert not list((project.state_dir / "ctx" / "term").glob("*.json"))


def test_cli(repo, project, monkeypatch, capsys, at):
    monkeypatch.chdir(repo)
    checkpoint(repo)
    assert cli.main(["ctx", "stage", "--checkpoint", "RESUME_STATE.md"]) == 1
    assert "FLEETKIT_SESSION_ID" in capsys.readouterr().err
    assert cli.main(["ctx"]) == 2
    with pytest.raises(SystemExit) as usage_error:
        cli.main(["ctx", "stage"])
    assert usage_error.value.code == 2
    monkeypatch.setenv("FLEETKIT_SESSION_ID", "s-cli")
    session.touch(project, make_payload("Stop", repo, session_id="s-cli", transcript_path=at(180000)))
    capsys.readouterr()
    assert cli.main(["ctx", "status", "--json"]) == 0
    info = json.loads(capsys.readouterr().out)
    assert (info["tokens"], info["soft_line"], info["hard_line"]) == (180000, 150000, 300000)
    assert info["staged"] is False and info["floor"] is None and info["hard_stop"] is False
    assert cli.main(["ctx", "stage", "--checkpoint", "RESUME_STATE.md", "--resume", "Carry on."]) == 0
    assert "Carry on." in capsys.readouterr().out
    assert handoff(project, "s-cli")["tokens"] == 180000
    assert cli.main(["ctx", "status"]) == 0
    out = capsys.readouterr().out
    assert "staged" in out and "180k" in out
    assert cli.main(["ctx", "floor"]) == 0
    assert "floor recorded: 180k" in capsys.readouterr().out
    assert cli.main(["ctx", "cancel"]) == 0 and cli.main(["ctx", "cancel"]) == 0
    assert "nothing staged" in capsys.readouterr().out
    assert cli.main(["ctx", "stage", "--checkpoint", "nope.md", "--session", "s-other"]) == 1


# ---------------------------------------------------------------- clear

def test_stop_with_a_staged_handoff_types_clear(event, project, repo, tmux):
    ctx.stage(project, "s-test", checkpoint(repo), resume="Resume the alpha stream.")
    busy = ctx.on_stop(event("Stop", background_tasks=[{"id": "b1"}]))
    assert busy is None and handoff(project)["state"] == "staged" and dryrun_lines(project) == []
    res = ctx.on_stop(event("Stop"))
    assert res.block is None and "/clear" in res.system[0]
    assert dryrun_lines(project) == [
        {"session_id": "s-test", "typer": "tmux", "lines": ["/clear", "Resume the alpha stream."]}]
    assert handoff(project)["state"] == "typing"
    assert ctx.on_stop(event("Stop")) is None  # a second Stop does not type twice
    assert len(dryrun_lines(project)) == 1


def test_stop_above_the_hard_line_with_a_handoff_clears_instead_of_blocking(event, project, repo, tmux, at):
    ctx.stage(project, "s-test", checkpoint(repo))
    res = ctx.on_stop(event("Stop", transcript_path=at(310000)))
    assert res.block is None and dryrun_lines(project)[0]["lines"] == ["/clear", RESUME]


def test_no_typer_asks_the_human(event, project, repo, set_config, tmux):
    ctx.stage(project, "s-test", checkpoint(repo))
    set_config('[context]\ntyper = "none"\n')
    res = ctx.on_stop(event("Stop"))
    assert res.system == [ctx.MANUAL] and dryrun_lines(project) == []
    assert handoff(project)["state"] == "typing" and handoff(project)["typer"] == "none"


def test_headless_session_is_never_typed_at(event, project, repo, tmux, monkeypatch):
    monkeypatch.setenv("ITERM_SESSION_ID", "w0t0p0:OUTER-PANE")  # inherited from whatever started it
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "sdk-cli")
    monkeypatch.delenv("FLEETKIT_DRYRUN")
    monkeypatch.setattr(ctx.subprocess, "Popen", lambda *a, **kw: pytest.fail("started the typer"))
    ctx.stage(project, "s-test", checkpoint(repo))
    assert ctx.status(project, "s-test")["typer"] is None
    res = ctx.on_stop(event("Stop"))
    assert res.system == [ctx.MANUAL]
    assert handoff(project)["state"] == "typing" and handoff(project)["typer"] == "none"


def test_dry_run_value_other_than_one_still_types_nothing(event, project, repo, tmux, monkeypatch):
    monkeypatch.setenv("FLEETKIT_DRYRUN", "true")
    monkeypatch.setattr(ctx.subprocess, "Popen", lambda *a, **kw: pytest.fail("started the typer"))
    ctx.stage(project, "s-test", checkpoint(repo))
    ctx.on_stop(event("Stop"))
    assert dryrun_lines(project)[0]["lines"] == ["/clear", RESUME]


def test_unsafe_configured_resume_line_is_never_typed(event, repo, set_config, tmux):
    p = set_config('[context]\nresume_line = "/compact now"\n')
    assert "context.resume_line line will not be typed" in ctx.stage(p, "s-test", checkpoint(repo))["notes"][0]
    ctx.on_stop(event("Stop"))
    assert dryrun_lines(p)[0]["lines"] == ["/clear", RESUME]


def test_deleted_checkpoint_drops_the_handoff(event, project, repo, tmux):
    path = checkpoint(repo)
    ctx.stage(project, "s-test", path)
    path.unlink()
    assert ctx.on_stop(event("Stop")) is None
    assert handoff(project) is None and dryrun_lines(project) == []


def test_real_run_starts_a_detached_child(event, project, repo, tmux, monkeypatch):
    calls = []
    monkeypatch.delenv("FLEETKIT_DRYRUN")
    monkeypatch.setattr(ctx.subprocess, "Popen", lambda argv, **kw: calls.append((argv, kw)))
    ctx.stage(project, "s-test", checkpoint(repo))
    assert ctx.on_stop(event("Stop")).system
    (argv, kw), = calls
    assert argv[1:5] == ["-m", "fleetkit.typers", "--kind", "tmux"]
    assert argv[-3:] == ["--", "/clear", RESUME]
    assert json.loads(argv[argv.index("--term") + 1])["tmux_pane"] == "%1"
    assert argv[argv.index("--guard") + 1] == str(ctx._file(project, "s-test"))
    assert argv[argv.index("--pid") + 1] == str(typers.host_pid()) and "--log" in argv
    assert kw["start_new_session"] is True and kw["stdout"] == ctx.subprocess.DEVNULL
    assert kw["env"]["PYTHONPATH"].split(":")[0] == str(ctx.PLUGIN_ROOT / "lib")


# ---------------------------------------------------------------- resume

def test_new_session_in_the_same_terminal_resumes_exactly_once(event, project, repo, tmux, monkeypatch):
    session.touch(project, make_payload("Stop", repo, session_id="s-old"))
    ctx.stage(project, "s-old", checkpoint(repo))
    ctx.on_stop(event("Stop", session_id="s-old"))

    monkeypatch.setenv("TMUX_PANE", "%2")  # another pane: must not take it
    assert ctx.on_session_start(event("SessionStart", session_id="s-thief", source="clear")) is None
    assert ctx.on_prompt(event("UserPromptSubmit", session_id="s-thief")) is None
    assert handoff(project, "s-old")["state"] == "typing"

    monkeypatch.setenv("TMUX_PANE", "%1")
    assert ctx.on_session_start(event("SessionStart", session_id="s-new", source="startup")) is None
    res = ctx.on_session_start(event("SessionStart", session_id="s-new", source="clear"))
    text, = res.context
    assert text.startswith("fleetkit: this session was cleared")
    assert sum(1 for row in text.splitlines() if row[:2] in ("1.", "2.", "3.", "4.", "5.")) >= 5
    assert "fleet ctx floor" in text and "run the tests" in text
    assert len(text) <= hookio.CONTEXT_CAP
    done = handoff(project, "s-old")
    assert done["state"] == "consumed" and done["consumed_by"] == "s-new"
    assert ctx._load(project, "s-new")["resumed_from"] == "s-old"
    assert ctx.on_session_start(event("SessionStart", session_id="s-new", source="clear")) is None
    assert ctx.on_prompt(event("UserPromptSubmit", session_id="s-new")) is None
    assert not list((project.state_dir / "ctx" / "term").glob("*.json"))


def test_prompt_is_the_fallback_and_older_sessions_are_not_heirs(event, project, repo, monkeypatch):
    monkeypatch.setenv("CLAUDE_PID", "4242")  # no tmux or iTerm2: the Claude Code process is the key
    session.touch(project, make_payload("Stop", repo, session_id="s-bystander"))
    session.touch(project, make_payload("Stop", repo, session_id="s-old"))
    rec = session.load(project, "s-bystander")
    rec["started_at"] -= 600
    state.write_json(session._file(project, "s-bystander"), rec)
    ctx.stage(project, "s-old", checkpoint(repo))
    assert handoff(project, "s-old")["key"] == "pid:4242"
    assert ctx.on_stop(event("Stop", session_id="s-old")).system == [ctx.MANUAL]
    assert ctx.on_prompt(event("UserPromptSubmit", session_id="s-bystander")) is None
    assert handoff(project, "s-old")["state"] == "typing"
    res = ctx.on_prompt(event("UserPromptSubmit", session_id="s-new"))
    assert "run the tests" in res.context[0]
    assert ctx.on_prompt(event("UserPromptSubmit", session_id="s-new")) is None


def test_key_order_is_process_then_tmux_then_iterm_then_directory():
    term = {"tmux_pane": "%1", "tmux": "/tmp/tmux-test/default,100,0", "iterm_session": "w0t0p0:ABCD"}
    assert ctx.term_keys(term, 4242, "/work") == ["pid:4242", "tmux:/tmp/tmux-test/default:%1", "iterm:ABCD"]
    assert ctx.term_key(term, 4242, "/work") == "pid:4242"
    assert ctx.term_key(term, None, "/work") == "tmux:/tmp/tmux-test/default:%1"
    assert ctx.term_key({"iterm_session": "w0t0p0:ABCD"}, "", "/work") == "iterm:ABCD"
    assert ctx.term_keys({}, None, "/work") == ["dir:/work"] == ctx.term_keys(None, None, "/work")


def test_sessions_sharing_a_terminal_do_not_share_a_pointer(event, project, repo, monkeypatch):
    monkeypatch.setenv("ITERM_SESSION_ID", "w0t0p0:SHARED")  # a pane and the headless child it started
    monkeypatch.setenv("CLAUDE_PID", "4242")
    session.touch(project, make_payload("Stop", repo, session_id="s-old"))
    ctx.stage(project, "s-old", checkpoint(repo))
    assert handoff(project, "s-old")["key"] == "pid:4242"
    ctx.on_stop(event("Stop", session_id="s-old"))

    monkeypatch.setenv("CLAUDE_PID", "5151")  # another Claude Code process in the same pane
    session.touch(project, make_payload("SessionStart", repo, session_id="s-child"))
    assert ctx.on_session_start(event("SessionStart", session_id="s-child", source="clear")) is None
    assert ctx.on_prompt(event("UserPromptSubmit", session_id="s-child")) is None
    assert handoff(project, "s-old")["state"] == "typing"

    monkeypatch.setenv("CLAUDE_PID", "4242")  # /clear keeps the process: same id, new session
    res = ctx.on_session_start(event("SessionStart", session_id="s-new", source="clear"))
    assert "run the tests" in res.context[0]
    assert handoff(project, "s-old")["consumed_by"] == "s-new"


def test_handoff_staged_without_a_process_id_is_found_by_terminal(event, project, repo, tmux, monkeypatch):
    ctx.stage(project, "s-old", checkpoint(repo))  # no CLAUDE_PID where the command ran
    assert handoff(project, "s-old")["key"].startswith("tmux:")
    ctx.on_stop(event("Stop", session_id="s-old"))
    monkeypatch.setenv("CLAUDE_PID", "4242")  # the hook does see it
    res = ctx.on_session_start(event("SessionStart", session_id="s-new", source="clear"))
    assert "run the tests" in res.context[0]
    assert not list((project.state_dir / "ctx" / "term").glob("*.json"))


def test_working_directory_is_the_last_resort_key(event, project, repo, worktree):
    ctx.stage(project, "s-old", checkpoint(repo))
    assert handoff(project, "s-old")["key"] == "dir:%s" % repo
    other = worktree("elsewhere")
    assert ctx.on_session_start(event("SessionStart", cwd=other, session_id="s-x", source="clear")) is None
    assert ctx.on_session_start(event("SessionStart", session_id="s-new", source="clear")).context


def test_expired_handoff_is_dropped(event, project, repo, tmux):
    ctx.stage(project, "s-old", checkpoint(repo))
    st = ctx._load(project, "s-old")
    st["handoff"]["staged_at"] -= ctx.HANDOFF_TTL + 5
    ctx._save(project, "s-old", st)
    assert ctx.on_session_start(event("SessionStart", session_id="s-new", source="clear")) is None
    assert handoff(project, "s-old") is None
    assert not list((project.state_dir / "ctx" / "term").glob("*.json"))


def test_same_session_prompt_resumes_only_if_the_clear_happened(event, project, repo, tmux, at):
    path = at(200000)
    session.touch(project, make_payload("Stop", repo, transcript_path=path))
    ctx.stage(project, "s-test", checkpoint(repo))
    assert ctx.on_prompt(event("UserPromptSubmit", transcript_path=path)) is None  # no Stop yet
    ctx.on_stop(event("Stop", transcript_path=path))
    res = ctx.on_prompt(event("UserPromptSubmit", transcript_path=path))
    assert res.system == [ctx.MANUAL] and not res.context
    assert handoff(project)["state"] == "staged"
    ctx.on_stop(event("Stop", transcript_path=path))  # the next Stop tries again
    assert len(dryrun_lines(project)) == 2
    res = ctx.on_prompt(event("UserPromptSubmit", transcript_path=at(20000)))
    assert "run the tests" in res.context[0] and handoff(project)["state"] == "consumed"


def test_long_checkpoint_is_cut_to_fit(event, project, repo, tmux):
    ctx.stage(project, "s-old", checkpoint(repo, "# Goal\n" + "word " * 3900))
    text = ctx.on_session_start(event("SessionStart", session_id="s-new", source="clear")).context[0]
    assert len(text) <= ctx.RESUME_BUDGET and "cut here to fit" in text
    assert str(repo / "RESUME_STATE.md") in text


def test_full_cycle_through_the_dispatcher(hook, project, repo, tmux):
    hook("UserPromptSubmit", session_id="s-old", prompt="go")
    ctx.stage(project, "s-old", checkpoint(repo))
    assert "/clear" in hook("Stop", session_id="s-old")["systemMessage"]
    out = hook("SessionStart", session_id="s-new", source="clear")
    assert "run the tests" in out["hookSpecificOutput"]["additionalContext"]
    assert hook("UserPromptSubmit", session_id="s-new", prompt=RESUME) is None


# ---------------------------------------------------------------- prune

def test_prune(event, project, repo, tmux):
    ctx.stage(project, "s-old", checkpoint(repo))
    ctx.on_stop(event("Stop", session_id="s-old"))
    ctx.on_session_start(event("SessionStart", session_id="s-new", source="clear"))
    ctx._save(project, "s-ancient", {"floor": 1})
    old = ctx._load(project, "s-ancient")
    old["updated_at"] -= ctx.SESSION_TTL + 60
    state.write_json(ctx._file(project, "s-ancient"), old)
    ctx.stage(project, "s-stuck", checkpoint(repo, name="OTHER.md"))
    stuck = ctx._load(project, "s-stuck")
    stuck["handoff"]["staged_at"] -= ctx.HANDOFF_TTL + 60
    state.write_json(ctx._file(project, "s-stuck"), stuck)
    pointer, = (project.state_dir / "ctx" / "term").glob("*.json")
    state.write_json(pointer, dict(state.read_json(pointer), staged_at=0))
    (project.state_dir / "ctx" / "dryrun.log").write_text("x" * (ctx.DRYRUN_LOG_MAX + 1))
    removed = ctx.prune(project)
    assert "ctx/s-old.json" in removed and "ctx/s-ancient.json" in removed
    assert "ctx/s-stuck.json (handoff)" in removed and "ctx/dryrun.log" in removed
    assert any(name.startswith("ctx/term/") for name in removed)
    left = sorted(p.name for p in (project.state_dir / "ctx").glob("*.json"))
    assert left == ["s-new.json", "s-stuck.json"]
    assert handoff(project, "s-stuck") is None
    assert ctx.prune(project) == []


def test_advice_names_the_project_template_when_fleet_init_wrote_one(event, project, repo, worktree, at):
    plugin, copy = str(ctx.TEMPLATE), repo / "fleet" / "RESUME_STATE.template.md"
    assert ctx.template_path(project) == ctx.TEMPLATE
    assert plugin in ctx.on_stop(event("Stop", transcript_path=at(310000))).block
    with pytest.raises(FleetError, match="fill in " + re.escape(plugin)):
        ctx.stage(project, "s-test", checkpoint(repo, "\n"))
    copy.parent.mkdir()
    copy.write_text("# Goal\n")
    res = ctx.on_pre_tool(event("PreToolUse", session_id="s-two", transcript_path=at(160000),
                                **tool("Read", file_path="x")))
    assert str(copy) in res.context[0] and plugin not in res.context[0]
    with pytest.raises(FleetError, match="fill in " + re.escape(str(copy))):
        ctx.stage(project, "s-test", checkpoint(repo, "\n"))
    wt = worktree("lane")  # the copy is untracked, so a worktree falls back to the primary clone's
    lane = event("Stop", cwd=wt, session_id="s-lane", transcript_path=at(310000))
    assert lane.project.root == wt and str(copy) in ctx.on_stop(lane).block
    (wt / "fleet").mkdir()
    (wt / "fleet" / "RESUME_STATE.template.md").write_text("# Goal\n")
    assert ctx.template_path(lane.project) == wt / "fleet" / "RESUME_STATE.template.md"


# ---------------------------------------------------------------- review fixes

def test_terminal_that_does_not_host_the_session_is_not_typed_at(event, project, repo, tmux, monkeypatch, capsys):
    monkeypatch.setattr(typers, "_check", lambda argv, stdin_text=None: "1" if "ppid=" in argv else "777")
    monkeypatch.setenv("FLEETKIT_SESSION_ID", "s-test")
    monkeypatch.chdir(repo)
    ctx.stage(project, "s-test", checkpoint(repo))
    assert ctx.status(project, "s-test")["typer"] is None
    assert "does not run inside tmux pane %1" in ctx.status(project, "s-test")["typer_why"]
    assert cli.main(["ctx", "status"]) == 0 and "does not run inside tmux pane" in capsys.readouterr().out
    res = ctx.on_stop(event("Stop"))
    assert res.system == [ctx.MANUAL] and dryrun_lines(project) == []
    assert handoff(project)["typer"] == "none" and "tmux pane" in handoff(project)["typer_why"]


def test_stage_records_the_process_and_stop_checks_it(event, project, repo, tmux, monkeypatch):
    monkeypatch.setenv("CLAUDE_PID", "4242")
    seen = []
    monkeypatch.setattr(typers, "_check", lambda argv, stdin_text=None: seen.append(argv) or "777")
    assert ctx.stage(project, "s-test", checkpoint(repo))["pid"] == "4242"
    monkeypatch.delenv("CLAUDE_PID")  # the Stop hook uses the process recorded at staging
    ctx.on_stop(event("Stop"))
    assert ["ps", "-o", "ppid=", "-p", "4242"] in seen and len(dryrun_lines(project)) == 1


def test_stage_cli_prints_the_warning_and_the_cut_note(repo, project, monkeypatch, capsys):
    monkeypatch.chdir(repo)
    monkeypatch.setenv("FLEETKIT_SESSION_ID", "s-cli")
    checkpoint(repo, "# Goal\n" + "x" * 15000)
    assert cli.main(["ctx", "stage", "--checkpoint", "RESUME_STATE.md", "--resume", "do `this`"]) == 0
    out = capsys.readouterr().out
    assert out.count("warning:") == 1 and "resumes with: " + RESUME in out
    assert "note: only about the first" in out and "read the rest from the file" in out


def test_hard_line_below_the_floor_is_lifted(event, set_config, at):
    p = set_config("[context]\nhard = 50000\nsoft = 40000\nmin_gain = 30000\n")
    assert ctx.lines(p.cfg, {}) == (40000, 50000)
    assert ctx.lines(p.cfg, {"floor": 60000}) == (90000, 90000)
    assert ctx.lines(set_config("[context]\nhard = 0\n").cfg, {"floor": 60000})[1] == 0


def test_same_session_prompt_with_unreadable_usage_does_not_consume(event, project, repo, tmux):
    ctx.stage(project, "s-test", checkpoint(repo))
    ctx.on_stop(event("Stop"))
    res = ctx.on_prompt(event("UserPromptSubmit"))  # no transcript: the context size is unknown
    assert res.system == [ctx.MANUAL] and not res.context and handoff(project)["state"] == "staged"


def test_long_ids_become_short_distinct_file_names():
    a, b = state.safe_name("s" * 400 + "a"), state.safe_name("s" * 400 + "b")
    assert len(a) == state.NAME_MAX and a != b and state.safe_name("short-id") == "short-id"
