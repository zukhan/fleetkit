"""One process per hook event: run the handlers, merge their results, print one JSON object.

A handler is ``def handler(ev: Event) -> Result | None``. A handler that
raises is logged to ``<state>/log/hooks.log`` and skipped (fail open).
"""
from __future__ import annotations

import importlib
import json
import os
import sys
import traceback
from typing import List, Optional

from . import config, hookio, session, state

# Order matters only for deny/block precedence: guards, then caps, then context.
HANDLERS = {
    "SessionStart": ["ctx:on_session_start", "inbox:on_session_start", "mode:on_session_start"],
    "UserPromptSubmit": ["ctx:on_prompt", "claims:on_heartbeat"],
    "PreToolUse": ["guards:on_pre_tool", "agentcap:on_pre_tool", "mode:on_pre_tool", "ctx:on_pre_tool"],
    "PostToolUse": ["tidy:on_post_tool"],
    "Stop": ["claims:on_heartbeat", "land:on_stop", "ctx:on_stop"],
    "SubagentStop": ["second:on_subagent_stop"],
}


_OFF = ("", "0", "false", "no", "off")  # FLEETKIT_DISABLE values that leave the hooks on


def _load(spec: str):
    module, func = spec.split(":")
    return getattr(importlib.import_module("fleetkit." + module), func)


def run_handlers(ev: hookio.Event, specs: Optional[List[str]] = None) -> hookio.Result:
    results = []
    for spec in (HANDLERS.get(ev.name, []) if specs is None else specs):
        try:
            results.append(_load(spec)(ev))
        except Exception:
            state.log(ev.project, "hooks", "%s %s raised:\n%s" % (ev.name, spec, traceback.format_exc()))
    return hookio.merge(results)


def run(event_name: str, payload: dict) -> Optional[dict]:
    """Handle one event in-process. Returns the object to print, or None."""
    if os.environ.get("FLEETKIT_DISABLE", "").strip().lower() not in _OFF:
        return None
    payload = payload if isinstance(payload, dict) else {}
    project = config.find_project(payload.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR"))
    if project is None:
        return None
    payload.setdefault("hook_event_name", event_name)
    try:
        session.touch(project, payload)
    except Exception:
        state.log(project, "hooks", "session.touch raised:\n%s" % traceback.format_exc())
    ev = hookio.Event(event_name, payload, project)
    res = run_handlers(ev)
    if event_name == "SessionStart" and project.cfg.error and not ev.is_subagent:
        res.system.append("fleetkit: problem in fleet.toml, defaults used where needed: %s"
                          % project.cfg.error)
    return hookio.encode(event_name, res)


def main(argv: Optional[List[str]] = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        sys.stderr.write("usage: fleetkit.dispatch <Event>  (hook JSON on stdin)\n")
        return 2
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except ValueError:
        payload = {}
    try:
        out = run(argv[0], payload)
    except Exception:  # never break a session because of this plugin
        return 0
    if out:
        sys.stdout.write(json.dumps(out) + "\n")
    return 0


def cli(cmd: str, argv: List[str]) -> int:
    """``fleet hook <Event>``: run the dispatcher by hand, for debugging."""
    if not argv or argv[0] in ("-h", "--help"):
        (sys.stdout if argv else sys.stderr).write("usage: fleet hook <Event>  (hook JSON on stdin)\n")
        return 0 if argv else 2
    return main(argv)


if __name__ == "__main__":
    sys.exit(main())
