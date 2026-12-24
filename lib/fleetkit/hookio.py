"""What a hook handler receives (Event) and returns (Result), and how results are encoded."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

CONTEXT_CAP = 10000  # Claude Code truncates additionalContext beyond this
_CONTEXT_EVENTS = ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "SubagentStart")
_BLOCK_EVENTS = ("Stop", "SubagentStop")


class Event:
    def __init__(self, name: str, payload: dict, project):
        self.name = name
        self.payload = payload or {}
        self.project = project

    @property
    def cfg(self):
        return self.project.cfg

    @property
    def session_id(self) -> Optional[str]:
        sid = self.payload.get("session_id")
        return str(sid) if sid else None

    @property
    def agent_id(self) -> Optional[str]:
        return self.payload.get("agent_id") or None

    @property
    def agent_type(self) -> Optional[str]:
        return self.payload.get("agent_type") or None

    @property
    def is_subagent(self) -> bool:
        return bool(self.payload.get("agent_id"))

    @property
    def tool_name(self) -> Optional[str]:
        return self.payload.get("tool_name") or None

    @property
    def tool_input(self) -> dict:
        value = self.payload.get("tool_input")
        return value if isinstance(value, dict) else {}

    @property
    def cwd(self) -> Path:
        return Path(self.payload.get("cwd") or str(self.project.root))

    @property
    def transcript_path(self) -> Optional[Path]:
        p = self.payload.get("transcript_path")
        return Path(p) if p else None


@dataclass
class Result:
    deny: Optional[str] = None      # PreToolUse: refuse the tool call; the reason goes to the model
    block: Optional[str] = None     # Stop / SubagentStop: keep going; the reason goes to the model
    context: List[str] = field(default_factory=list)  # additionalContext for the model
    system: List[str] = field(default_factory=list)   # systemMessage for the human


def _as_list(value) -> List[str]:
    if not value:
        return []
    if isinstance(value, str):
        return [value]
    return [str(v) for v in value if v]


def merge(results) -> Result:
    """First deny and first block win; context and system are concatenated in order."""
    out = Result()
    for r in results:
        if r is None:
            continue
        if r.deny and not out.deny:
            out.deny = r.deny
        if r.block and not out.block:
            out.block = r.block
        out.context.extend(_as_list(r.context))
        out.system.extend(_as_list(r.system))
    return out


def encode(event_name: str, res: Result) -> Optional[dict]:
    """The JSON object to print on stdout for this event, or None for nothing."""
    out: dict = {}
    specific: dict = {}
    context = "\n\n".join(res.context)
    system = list(res.system)
    if event_name == "PreToolUse" and res.deny:
        specific["permissionDecision"] = "deny"
        specific["permissionDecisionReason"] = res.deny
    if event_name in _BLOCK_EVENTS and res.block:
        out["decision"] = "block"
        out["reason"] = res.block + ("\n\n" + context if context else "")
        context = ""
    if context:
        if event_name in _CONTEXT_EVENTS:
            if len(context) > CONTEXT_CAP:
                context = context[:CONTEXT_CAP - 40].rstrip() + "\n[truncated by fleetkit]"
            specific["additionalContext"] = context
        else:  # this event cannot carry model context: show the human instead
            system.append(context)
    if specific:
        specific["hookEventName"] = event_name
        out["hookSpecificOutput"] = specific
    if system:
        out["systemMessage"] = "\n".join(system)
    return out or None
