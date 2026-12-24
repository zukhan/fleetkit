"""Subagent caps: a context warning, a context cap and a per-type turn cap.

Inside a subagent every PreToolUse is counted in ``agents/<agent-id>.json``.
In the parent, ``SendMessage`` to an agent recorded as capped is refused,
because it would resume the same full context.

A tool named in ``agents.uncounted_tools`` is never counted and never refused:
the list holds the calls Claude Code makes for the agent (loading tool schemas,
delivering the final report), so a spent agent can still hand in its report.

There is no SubagentStop handler on purpose. That event fires several times for
one agent, sometimes before the agent has finished, and the agent can be resumed
later. The count therefore lives until ``prune`` removes it by age, so no stop
or resume gives an agent a fresh budget.

Payload fields relied on: ``agent_id`` (required: without it the event is not
treated as a subagent), ``agent_type`` (for the turn cap) and
``transcript_path`` (to find the subagent's own transcript for the context
measure). When one is missing the matching check does nothing.
"""
from __future__ import annotations

import os
import re
from typing import List, Optional

from . import state, usage
from .hookio import Event, Result

KEEP_DAYS = 7
OPEN_AT_CAP = ("Write", "Edit")  # still allowed at the context cap, so work can be saved
_AGENT_ID = re.compile(r"^[A-Za-z0-9_-]+$")
REPORT_NOW = ("Stop working and deliver your final report now, through your report tool if you "
              "have one, otherwise as your final message. Say what is finished, where unfinished "
              "work is, and what remains.")


def _file(project, agent_id: str):
    return state.path(project, "agents", state.safe_name(agent_id) + ".json")


def own_transcript(payload: dict) -> Optional[str]:
    """The subagent's own transcript, or None when it cannot be proven.

    Some Claude Code versions pass the parent session's ``transcript_path`` to a
    subagent's hooks. The subagent's file is then
    ``<dir>/<session>/subagents/agent-<agent_id>.jsonl`` beside it. The parent's
    transcript is never used as a stand-in: it would charge the parent's context
    to the child.
    """
    explicit = payload.get("agent_transcript_path")
    if explicit and os.path.isfile(str(explicit)):
        return str(explicit)
    declared = str(payload.get("transcript_path") or "")
    if not declared:
        return None
    base = os.path.basename(declared)
    if base.startswith("agent-") and base.endswith(".jsonl"):
        return declared
    agent_id = str(payload.get("agent_id") or "")
    if not _AGENT_ID.match(agent_id):
        return None
    stem = base[:-len(".jsonl")] if base.endswith(".jsonl") else base
    own = os.path.join(os.path.dirname(declared), stem, "subagents", "agent-%s.jsonl" % agent_id)
    return own if os.path.isfile(own) else None


def _tokens(payload: dict) -> Optional[int]:
    path = own_transcript(payload)
    return usage.from_transcript(path, include_sidechain=True) if path else None


def _limit(value) -> int:
    """A positive whole number, or 0 for "no limit"."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return int(value) if value > 0 else 0


def _k(tokens: int) -> str:
    return "%dk" % (tokens // 1000)


def _uncounted(cfg) -> tuple:
    names = cfg.get("agents.uncounted_tools", [])
    return tuple(names) if isinstance(names, (list, tuple)) else ()


def _subagent(ev: Event) -> Optional[Result]:
    cfg = ev.cfg
    agent_id = str(ev.agent_id)
    tokens = _tokens(ev.payload)
    warn_at = _limit(cfg.get("agents.context_warn", 0))
    cap_at = _limit(cfg.get("agents.context_cap", 0))
    caps = cfg.get("agents.turn_caps", {})
    free = ev.tool_name in _uncounted(cfg)  # neither counted nor refused, whatever the caps say
    p = _file(ev.project, agent_id)
    with state.lock(ev.project, "agents", timeout=5):  # parallel tool calls run this hook concurrently
        rec = state.read_json(p, None)
        if not isinstance(rec, dict):
            rec = {"agent_id": agent_id, "turns": 0, "capped": False, "started_at": state.now()}
        agent_type = ev.agent_type or rec.get("agent_type") or ""
        turn_cap = _limit(caps.get(agent_type)) if isinstance(caps, dict) else 0
        turns = int(rec.get("turns") or 0)
        deny = advice = None
        if turn_cap and turns >= turn_cap:
            rec["capped"], rec["capped_by"] = True, "turn"
            if not free:
                deny = "fleetkit: turn cap reached (%d tool calls for %s). %s" % (
                    turn_cap, agent_type, REPORT_NOW)
        elif cap_at and tokens is not None and tokens >= cap_at:
            rec["capped"], rec["capped_by"] = True, "context"
            if not free and ev.tool_name not in OPEN_AT_CAP:
                deny = ("fleetkit: context cap reached (%s of %s). %s Only Write and Edit still "
                        "work, to save files first." % (_k(tokens), _k(cap_at), REPORT_NOW))
        if not deny and not free:
            turns += 1
            left = turn_cap - turns if turn_cap else None
            if warn_at and tokens is not None and tokens >= warn_at and not rec.get("warned"):
                rec["warned"] = True
                advice = ("fleetkit: this subagent's context is at %s%s. Write your files and "
                          "report now, before the cap cuts you off."
                          % (_k(tokens), " of %s" % _k(cap_at) if cap_at else ""))
            elif left is not None and left == max(3, turn_cap // 10):
                advice = ("fleetkit: %d tool calls left before the turn cap (%d). Write your "
                          "files and get ready to report." % (left, turn_cap))
        rec.update({"agent_type": agent_type, "session_id": ev.session_id, "turns": turns,
                    "tokens": tokens, "updated_at": state.now()})
        state.write_json(p, rec)
    if deny:
        return Result(deny=deny)
    return Result(context=[advice]) if advice else None


def _parent(ev: Event) -> Optional[Result]:
    if ev.tool_name != "SendMessage":
        return None
    target = str(ev.tool_input.get("to") or "")
    if target.startswith("agent-"):
        target = target[len("agent-"):]
    if not _AGENT_ID.match(target):
        return None
    p = ev.project.state_dir / "agents" / (state.safe_name(target) + ".json")
    rec = state.read_json(p, None)
    if not isinstance(rec, dict) or not rec.get("capped"):
        return None
    return Result(deny=(
        "fleetkit: agent %s has spent its %s cap, and a message would resume the same full "
        "context. Start a fresh agent with a short brief that says what is done and what "
        "remains." % (target, rec.get("capped_by") or "turn or context")))


def on_pre_tool(ev: Event) -> Optional[Result]:
    return _subagent(ev) if ev.is_subagent else _parent(ev)


def prune(project, max_age_days: float = KEEP_DAYS) -> List[str]:
    """Delete agent records not updated for ``max_age_days``. Returns the paths removed."""
    d = project.state_dir / "agents"
    if not d.is_dir():
        return []
    cutoff = state.now() - max_age_days * 86400
    removed = []
    for p in sorted(d.glob("*.json")):
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink()
                removed.append(str(p))
        except OSError:
            pass
    return removed
