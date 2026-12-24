"""Session identity and the session registry.

Identity is the Claude Code session id. The registry (``sessions/<id>.json``)
records where each session runs and how to reach its terminal.
"""
from __future__ import annotations

import os
from typing import List, Optional

from . import state

TOUCH_EVERY = 30  # seconds between registry writes on high-frequency events
_ALWAYS = ("SessionStart", "UserPromptSubmit", "Stop")


def _term() -> dict:
    env = os.environ
    return {
        "tmux_pane": env.get("TMUX_PANE") or None,
        "tmux": env.get("TMUX") or None,
        "iterm_session": env.get("ITERM_SESSION_ID") or None,
        "program": env.get("TERM_PROGRAM") or None,
    }


def _file(project, sid: str):
    return state.path(project, "sessions", state.safe_name(sid) + ".json")


def current_id(payload: Optional[dict] = None, project=None) -> Optional[str]:
    """Hook payload, then FLEETKIT_SESSION_ID, CLAUDE_CODE_SESSION_ID, then the registry by CLAUDE_PID."""
    if payload and payload.get("session_id"):
        return str(payload["session_id"])
    for var in ("FLEETKIT_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
        if os.environ.get(var):
            return os.environ[var]
    pid = os.environ.get("CLAUDE_PID")
    if pid and project is not None:
        matches = [s for s in all(project) if str(s.get("host_pid")) == pid]
        if matches:
            return max(matches, key=lambda s: s.get("last_seen", 0))["session_id"]
    return None


def touch(project, payload: dict) -> None:
    """Record that a session is alive. Called by the dispatcher on every event."""
    sid = payload.get("session_id")
    if not sid:
        return
    event = payload.get("hook_event_name") or ""
    p = _file(project, sid)
    rec = state.read_json(p, None)
    rec = rec if isinstance(rec, dict) else None
    t = state.now()
    if rec and event not in _ALWAYS and t - rec.get("last_seen", 0) < TOUCH_EVERY:
        return
    if not rec:
        rec = {"session_id": str(sid), "started_at": t}
    rec["last_seen"] = t
    rec["last_event"] = event
    if not payload.get("agent_id"):  # a subagent's cwd and transcript are not the session's
        rec["cwd"] = payload.get("cwd") or rec.get("cwd")
        rec["transcript_path"] = payload.get("transcript_path") or rec.get("transcript_path")
        if payload.get("model"):
            rec["model"] = payload["model"]
    pid = os.environ.get("CLAUDE_PID")
    rec["host_pid"] = int(pid) if pid and pid.isdigit() else rec.get("host_pid")
    term = _term()
    if any(term.values()) or "term" not in rec:
        rec["term"] = term
    state.write_json(p, rec)


def load(project, sid: str) -> dict:
    rec = state.read_json(_file(project, sid), None)
    return rec if isinstance(rec, dict) else {}


def all(project) -> List[dict]:
    d = project.state_dir / "sessions"
    if not d.is_dir():
        return []
    out = [state.read_json(p, None) for p in sorted(d.glob("*.json"))]
    return [s for s in out if isinstance(s, dict) and s.get("session_id")]


def prune(project, max_age_days: float = 7) -> int:
    """Delete registry entries not seen for ``max_age_days``. Returns how many."""
    cutoff = state.now() - max_age_days * 86400
    removed = 0
    for s in all(project):
        if s.get("last_seen", 0) < cutoff:
            try:
                _file(project, s["session_id"]).unlink()
                removed += 1
            except OSError:
                pass
    return removed
