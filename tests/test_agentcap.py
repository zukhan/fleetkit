import json
import os
import time
from pathlib import Path

import pytest

from conftest import tool, write_transcript
from fleetkit import agentcap, state


def sub_transcript(tmp_path, agent_id, tokens, parent_tokens=1000):
    """A parent transcript plus the subagent's own file beside it. Returns the parent's path."""
    parent = write_transcript(tmp_path / "sess.jsonl", parent_tokens)
    own = tmp_path / "sess" / "subagents" / ("agent-%s.jsonl" % agent_id)
    own.parent.mkdir(parents=True, exist_ok=True)
    row = {"type": "assistant", "isSidechain": True, "message": {"role": "assistant", "content": [], "usage": {
        "input_tokens": 10, "cache_read_input_tokens": tokens - 30, "cache_creation_input_tokens": 20}}}
    own.write_text(json.dumps(row) + "\n")
    return parent


@pytest.fixture
def call(event):
    def _call(tool_name="Bash", agent_id="a1", agent_type="mine", transcript="", **tool_input):
        fields = dict(tool(tool_name, **tool_input), transcript_path=str(transcript))
        if agent_id:
            fields["agent_id"] = agent_id
        if agent_type:
            fields["agent_type"] = agent_type
        return agentcap.on_pre_tool(event("PreToolUse", **fields))
    return _call


def record(project, agent_id="a1"):
    return state.read_json(project.state_dir / "agents" / (agent_id + ".json"))


def test_turn_cap_denies_after_the_allowance(call, set_config, project):
    set_config("[agents.turn_caps]\nmine = 4\n")
    results = [call() for _ in range(4)]
    assert all(r is None or not r.deny for r in results)
    assert "3 tool calls left" in results[0].context[0]  # one advisory, when three remain
    assert [bool(r) for r in results[1:]] == [False, False, False]
    denied = call()
    assert "turn cap reached (4 tool calls for mine)" in denied.deny
    assert call("Write", file_path="x").deny  # nothing is open at the turn cap
    rec = record(project)
    assert rec["turns"] == 4 and rec["capped"] is True and rec["capped_by"] == "turn"
    assert rec["agent_id"] == "a1" and rec["agent_type"] == "mine" and rec["tokens"] is None


def test_types_without_a_cap_are_unlimited(call, project):
    assert all(call(agent_type="general-purpose") is None for _ in range(40))
    assert all(call(agent_id="a2", agent_type=None) is None for _ in range(5))
    assert record(project)["turns"] == 40 and record(project)["capped"] is False
    assert record(project, "a2")["turns"] == 5


def test_default_caps_cover_the_shipped_agent_types(call, project):
    p = state.path(project, "agents", "a1.json")
    state.write_json(p, {"agent_id": "a1", "turns": 30, "capped": False})
    assert "turn cap reached (30" in call(agent_type="fleetkit:mechanic").deny
    state.write_json(p, {"agent_id": "a1", "turns": 30, "capped": False})
    assert call(agent_type="fleetkit:builder") is None  # its cap is 100


def test_context_warning_is_given_once(call, tmp_path, project):
    parent = sub_transcript(tmp_path, "a1", 130000)
    first = call(transcript=parent, agent_type=None)
    assert not first.deny and "130k of 150k" in first.context[0] and "report now" in first.context[0]
    assert call(transcript=parent, agent_type=None) is None
    assert record(project)["tokens"] == 130000 and record(project)["capped"] is False


def test_context_cap_leaves_only_write_and_edit(call, tmp_path, project):
    parent = sub_transcript(tmp_path, "a1", 160000)
    denied = call(transcript=parent)
    assert "context cap reached (160k of 150k)" in denied.deny and "report" in denied.deny
    assert call("Read", transcript=parent, file_path="x").deny
    for name in ("Write", "Edit"):
        res = call(name, transcript=parent, file_path="x")
        assert res is None or not res.deny
    rec = record(project)
    assert rec["capped"] is True and rec["capped_by"] == "context" and rec["tokens"] == 160000


def test_context_thresholds_come_from_config(call, tmp_path, set_config):
    parent = sub_transcript(tmp_path, "a1", 60000)
    assert call(transcript=parent) is None
    set_config("[agents]\ncontext_warn = 40000\ncontext_cap = 50000\n")
    assert "context cap reached" in call(transcript=parent).deny
    set_config("[agents]\ncontext_warn = 0\ncontext_cap = 0\n")  # 0 turns the check off
    assert call(agent_id="a3", transcript=sub_transcript(tmp_path, "a3", 900000)) is None


def test_a_refusal_says_to_deliver_the_report_now(call, tmp_path, set_config):
    set_config("[agents.turn_caps]\nmine = 1\n")
    call()
    by_turns = call().deny
    by_context = call("Read", agent_id="a2", transcript=sub_transcript(tmp_path, "a2", 160000)).deny
    for text in (by_turns, by_context):
        assert "Stop working and deliver your final report now" in text
        assert "report tool" in text and "final message" in text and "what remains" in text
        assert len(text) < 400
    assert "Only Write and Edit still work" in by_context and "Write" not in by_turns


def test_uncounted_tools_are_not_counted_and_not_refused_by_the_turn_cap(call, set_config, project):
    set_config("[agents.turn_caps]\nmine = 2\n")
    for name in ("ToolSearch", "SubagentHandback", "ToolSearch"):
        assert call(name) is None  # no advisory either
    assert record(project)["turns"] == 0 and record(project)["capped"] is False
    assert call() is None and call() is None
    assert call().deny  # the cap is spent by the two counted calls
    for name in ("ToolSearch", "SubagentHandback"):
        assert call(name, message="my report") is None
    rec = record(project)
    assert rec["turns"] == 2 and rec["capped"] is True and rec["capped_by"] == "turn"
    assert call().deny and call("Write", file_path="x").deny


def test_report_tool_at_a_spent_cap_still_marks_the_agent_capped(call, set_config, project):
    set_config("[agents.turn_caps]\nmine = 1\n")
    assert not call()
    assert call("SubagentHandback", message="done") is None  # first call after the allowance
    assert record(project)["capped"] is True and record(project)["turns"] == 1
    assert "fresh agent" in call(agent_id=None, tool_name="SendMessage", to="a1", message="more").deny


def test_uncounted_tools_pass_the_context_cap(call, tmp_path, project):
    parent = sub_transcript(tmp_path, "a1", 160000)
    assert call("Read", transcript=parent, file_path="x").deny
    for name in ("SubagentHandback", "ToolSearch"):
        assert call(name, transcript=parent) is None
    rec = record(project)
    assert rec["turns"] == 0 and rec["capped_by"] == "context" and rec["tokens"] == 160000


def test_uncounted_tools_come_from_config(call, set_config, project):
    set_config('[agents]\nuncounted_tools = ["Report"]\n[agents.turn_caps]\nmine = 1\n')
    assert call("Report") is None and record(project)["turns"] == 0
    assert not call("SubagentHandback")
    assert record(project)["turns"] == 1  # no longer in the list, so it counts
    assert call("SubagentHandback").deny and call("ToolSearch").deny
    assert call("Report") is None
    set_config("[agents]\nuncounted_tools = []\n[agents.turn_caps]\nmine = 1\n")
    assert call("Report").deny


def test_default_uncounted_tools(project):
    assert project.cfg.get("agents.uncounted_tools") == ["SubagentHandback", "ToolSearch"]


def test_repeated_subagent_stop_never_gives_a_fresh_budget(call, hook, set_config, project):
    set_config("[agents.turn_caps]\nmine = 2\n")
    stop = dict(agent_id="a1", agent_type="mine", last_assistant_message="hi",
                context_window={"context_window_size": 1000000})
    assert not call()
    before = record(project)
    hook("SubagentStop", stop_hook_active=False, **stop)  # an early stop: the agent carries on
    assert record(project) == before
    assert not call("ToolSearch") and not call()
    assert call().deny
    spent = record(project)
    assert spent["turns"] == 2 and spent["capped"] is True
    for active in (False, True, True, True):  # the same stop, reported again and again
        hook("SubagentStop", stop_hook_active=active, **stop)
    assert record(project) == spent
    assert call().deny  # a resumed agent still has nothing left
    assert "fresh agent" in call(agent_id=None, tool_name="SendMessage", to="a1", message="go").deny
    assert record(project)["turns"] == 2 and record(project)["started_at"] == before["started_at"]


def test_live_payload_shape_finds_the_subagents_own_transcript(event, tmp_path, project):
    """The hook hands a subagent the PARENT's transcript_path; its own file sits under
    ``<transcript dir>/<session id>/subagents/agent-<agent_id>.jsonl``."""
    sid, agent_id = "0f3c9a52-7b1e-4c7d-9a41-5d2e8b6f1c33", "b41c07de9a2f3e581"
    folder = tmp_path / "projects" / "-tmp-work"
    folder.mkdir(parents=True)
    parent = write_transcript(folder / (sid + ".jsonl"), 310000)
    own = folder / sid / "subagents" / ("agent-%s.jsonl" % agent_id)
    own.parent.mkdir(parents=True)
    usage_row = {"input_tokens": 8, "cache_read_input_tokens": 22000, "cache_creation_input_tokens": 700,
                 "output_tokens": 40}
    own.write_text(json.dumps({"type": "user", "isSidechain": True, "agentId": agent_id,
                               "message": {"role": "user", "content": "run echo hi"}}) + "\n"
                   + json.dumps({"type": "assistant", "isSidechain": True, "agentId": agent_id,
                                 "message": {"role": "assistant", "content": [], "usage": usage_row}}) + "\n")
    payload = dict(tool("Bash", command="echo hi"), session_id=sid, transcript_path=str(parent),
                   agent_id=agent_id, agent_type="general-purpose", tool_use_id="toolu_01made",
                   permission_mode="auto", prompt_id="p-1", model="some-model", effort={"level": "medium"},
                   context_window={"context_window_size": 1000000})
    assert agentcap.own_transcript(payload) == str(own)
    assert agentcap.on_pre_tool(event("PreToolUse", **payload)) is None  # 310k is the parent's, not charged
    rec = record(project, agent_id)
    assert rec["tokens"] == 22708 and rec["turns"] == 1 and rec["capped"] is False
    assert rec["agent_type"] == "general-purpose" and rec["session_id"] == sid
    for name in ("ToolSearch", "SubagentHandback"):  # the calls the harness makes to end the agent
        assert agentcap.on_pre_tool(event("PreToolUse", **dict(payload, tool_name=name, tool_input={}))) is None
    assert record(project, agent_id)["turns"] == 1


def test_parent_transcript_is_never_charged_to_the_child(call, tmp_path, project):
    parent = write_transcript(tmp_path / "sess.jsonl", 400000)  # no subagent file beside it
    assert call(transcript=parent) is None
    assert record(project)["tokens"] is None
    assert call(agent_id="bad id", transcript=parent) is None
    assert call(transcript="") is None


def test_own_transcript_locations(tmp_path):
    parent = sub_transcript(tmp_path, "a1", 5000)
    own = str(tmp_path / "sess" / "subagents" / "agent-a1.jsonl")
    assert agentcap.own_transcript({"agent_id": "a1", "transcript_path": str(parent)}) == own
    assert agentcap.own_transcript({"agent_id": "zz", "transcript_path": own}) == own
    assert agentcap.own_transcript({"agent_id": "zz", "agent_transcript_path": own}) == own
    assert agentcap.own_transcript({"agent_id": "zz", "transcript_path": str(parent)}) is None
    assert agentcap.own_transcript({"agent_id": "a1"}) is None


def test_parent_cannot_message_a_capped_agent(call, set_config, project):
    set_config("[agents.turn_caps]\nmine = 1\n")
    call()
    assert call(agent_id=None, tool_name="SendMessage", to="a1", message="go on") is None  # not capped yet
    assert call().deny
    for target in ("a1", "agent-a1"):
        res = call(agent_id=None, tool_name="SendMessage", to=target, message="go on")
        assert "fresh agent" in res.deny and "turn cap" in res.deny
    assert call(agent_id=None, tool_name="SendMessage", to="someone-else", message="hi") is None
    assert call(agent_id=None, tool_name="SendMessage", message="no target") is None
    assert call(agent_id=None, tool_name="Bash", command="ls") is None
    assert sorted(p.name for p in (project.state_dir / "agents").iterdir()) == ["a1.json"]


def test_agent_ids_cannot_leave_the_state_directory(call, tmp_path, project):
    parent = sub_transcript(tmp_path, "a1", 160000)
    for agent_id in ("../../evil", "/abs/evil", "a b;c"):
        assert call(agent_id=agent_id, transcript=parent) is None  # no transcript path is built from it
    agents = project.state_dir / "agents"
    assert {p.name for p in agents.iterdir()} == {"_abs_evil.json", "_.._evil.json", "a_b_c.json"}
    assert not (project.state_dir.parent / "evil.json").exists()
    assert call(agent_id=None, tool_name="SendMessage", to="../a1", message="x") is None
    assert call(agent_id=None, tool_name="SendMessage", to=["a1"], message="x") is None


def test_a_damaged_record_or_config_never_raises(call, set_config, project):
    p = state.path(project, "agents", "a1.json")
    p.write_text("[1, 2]\n")                       # valid JSON, not an object
    assert call() is None and record(project)["turns"] == 1
    p.write_text("{not json")
    assert call() is None and record(project)["turns"] == 1
    assert call(agent_id=None, tool_name="SendMessage", to="a1", message="x") is None
    p.write_text("[]\n")
    assert call(agent_id=None, tool_name="SendMessage", to="a1", message="x") is None
    for toml in ('[agents]\nturn_caps = 5\ncontext_cap = "big"\ncontext_warn = true\nuncounted_tools = "x"\n',
                 '[agents.turn_caps]\nmine = "many"\n', "[agents.turn_caps]\nmine = -3\n",
                 "[agents.turn_caps]\nmine = true\n"):
        set_config(toml)
        assert call(agent_id="cfg") is None, toml     # a cap that is not a positive number is no cap


def test_the_type_is_remembered_when_a_later_call_omits_it(call, set_config, project):
    set_config("[agents.turn_caps]\nmine = 1\n")
    assert not call()
    assert "turn cap reached (1 tool calls for mine)" in call(agent_type=None).deny
    assert record(project)["agent_type"] == "mine"


def test_parallel_calls_are_each_counted(call, project):
    import threading
    threads = [threading.Thread(target=call) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert record(project)["turns"] == 8


def test_a_lock_timeout_fails_open_and_is_logged(hook, set_config, project, monkeypatch):
    set_config("[agents.turn_caps]\nmine = 1\n")
    fields = dict(tool("Bash", command="ls"), agent_id="a1", agent_type="mine")
    assert hook("PreToolUse", **fields) is None
    assert hook("PreToolUse", **fields)["hookSpecificOutput"]["permissionDecision"] == "deny"

    def busy(project, name, timeout=None):
        raise state.LockTimeout("another fleet command holds the '%s' lock" % name)
    monkeypatch.setattr(state, "lock", busy)
    assert hook("PreToolUse", **fields) is None    # the dispatcher skips the handler that raised
    assert "agentcap:on_pre_tool raised" in (project.state_dir / "log" / "hooks.log").read_text()


def test_prune_removes_old_records(call, project):
    call(agent_id="old")
    call(agent_id="new")
    old = project.state_dir / "agents" / "old.json"
    stale = time.time() - 8 * 86400
    os.utime(str(old), (stale, stale))
    assert agentcap.prune(project) == [str(old)]
    assert [p.name for p in (project.state_dir / "agents").iterdir()] == ["new.json"]
    assert agentcap.prune(project) == []


def test_prune_without_state(project):
    assert agentcap.prune(project) == []
    assert not Path(project.state_dir / "agents").exists()
