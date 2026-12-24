"""Builder mode: who writes the code, this model or the second model.

The mode is one state file written by one command, so nothing else has to
restate it. Readers: a SessionStart note, ``fleet ask build``, and an optional
guard that sends large edits under ``builder.route_paths`` to the second model.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
from pathlib import Path
from typing import Optional

from . import FleetError, config, session, state

BUILDERS = ("claude", "second")
EDIT_TOOLS = ("Write", "Edit", "MultiEdit")
_RELATIVE = re.compile(r"\+(\d+)([mhd])\Z")
_UNIT = {"m": 60, "h": 3600, "d": 86400}


def current(project) -> dict:
    """``{"builder", "until", "set_at", "set_by"}``. "claude" when unset or when ``until`` has passed."""
    rec = state.read_json(project.state_dir / "mode.json", None)
    out = {"builder": "claude", "until": None, "set_at": None, "set_by": None}
    if not isinstance(rec, dict) or rec.get("builder") not in BUILDERS:
        return out
    until = rec.get("until")
    if isinstance(until, (int, float)) and until <= state.now():
        return out  # the window ended: back to the default without anyone clearing the file
    out.update({k: rec.get(k) for k in out})
    return out


def parse_until(text: str, now: Optional[float] = None) -> float:
    """``+90m``, ``+8h``, ``+2d``, or a local ``YYYY-MM-DD[THH:MM]``, as epoch seconds."""
    now = state.now() if now is None else now
    text = text.strip()
    m = _RELATIVE.match(text)
    if m:
        return now + int(m.group(1)) * _UNIT[m.group(2)]
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            when = datetime.datetime.strptime(text, fmt).timestamp()
        except ValueError:
            continue
        if when <= now:
            raise FleetError("--until %s is in the past" % text)
        return when
    raise FleetError("cannot read --until '%s'. Use +90m, +8h, +2d, or YYYY-MM-DD[THH:MM] "
                     "in local time." % text)


def set_builder(project, builder: str, until: Optional[float] = None, by: Optional[str] = None) -> dict:
    if builder not in BUILDERS:
        raise FleetError("the builder is 'claude' or 'second', not '%s'" % builder)
    rec = {"builder": builder, "until": until if builder == "second" else None,
           "set_at": state.now(), "set_by": by}
    state.write_json(state.path(project, "mode.json"), rec)
    return rec


def _when(ts) -> str:
    return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def on_session_start(ev):
    from .hookio import Result
    cur = current(ev.project)
    if cur["builder"] != "second":
        return None
    until = " until %s" % _when(cur["until"]) if cur["until"] else ""
    return Result(context=["fleetkit: builder mode is 'second'%s. Build and fold work goes to the "
                           "second model with `fleet ask build`. This model keeps design, review "
                           "and decisions." % until])


def _rel_in_project(project, file_path: str) -> Optional[str]:
    """The path relative to the root of its own worktree, when that worktree is one of this repo's."""
    p = Path(os.path.realpath(file_path if os.path.isabs(file_path)
                              else os.path.join(str(project.root), file_path)))
    root = next((d for d in p.parents if (d / ".git").exists()), None)
    if root is None:
        return None
    owner = config.find_project(root)
    if owner is None or owner.primary != project.primary:
        return None
    return p.relative_to(root).as_posix()


def _lines(ev) -> int:
    ti = ev.tool_input
    if ev.tool_name == "Write":
        texts = [ti.get("content")]
    elif ev.tool_name == "MultiEdit":
        edits = ti.get("edits") if isinstance(ti.get("edits"), list) else []
        texts = [e.get("new_string") for e in edits if isinstance(e, dict)]
    else:
        texts = [ti.get("new_string")]
    return sum(len(t.splitlines()) for t in texts if isinstance(t, str))


def on_pre_tool(ev):
    """Optional route guard: in 'second' mode, large edits under the routed paths are refused."""
    from .hookio import Result
    if ev.tool_name not in EDIT_TOOLS or not ev.cfg.get("builder.route_guard"):
        return None
    if current(ev.project)["builder"] != "second":
        return None
    file_path = ev.tool_input.get("file_path")
    if not isinstance(file_path, str) or not file_path:
        return None
    rel = _rel_in_project(ev.project, file_path)
    if rel is None:
        return None
    routed = [os.path.normpath(str(r).strip()).replace(os.sep, "/")
              for r in ev.cfg.get("builder.route_paths") if str(r).strip()]
    if not any(r == "." or rel == r or rel.startswith(r + "/") for r in routed):
        return None
    limit = int(ev.cfg.get("builder.route_max_lines"))
    count = _lines(ev)
    if count <= limit:
        return None
    return Result(deny="fleetkit: builder mode is 'second', so this %d-line %s of %s goes to the "
                       "second model. Write the brief and run `fleet ask build`. Edits of up to %d "
                       "lines are still made here. Do not retry this edit or route it through a "
                       "shell command. `fleet mode show` prints the mode."
                       % (count, ev.tool_name, rel, limit))


def cli(cmd: str, argv: list) -> int:
    ap = argparse.ArgumentParser(prog="fleet " + cmd, description=(
        "Show or switch who builds: this model (claude) or the second model (second)."))
    sub = ap.add_subparsers(dest="verb")
    sp = sub.add_parser("show", help="print the current mode")
    sp.add_argument("--json", action="store_true")
    sp = sub.add_parser("builder", help="set who builds")
    sp.add_argument("who", choices=BUILDERS)
    sp.add_argument("--until", default=None, metavar="TIME",
                    help="+90m, +8h, +2d or YYYY-MM-DD[THH:MM] local; then it reverts to claude")
    args = ap.parse_args(argv)
    if not args.verb:
        ap.print_usage()
        return 2
    project = config.require_project()
    if args.verb == "builder":
        until = parse_until(args.until) if args.until else None
        set_builder(project, args.who, until, session.current_id(None, project))
    cur = current(project)
    if args.verb == "show" and args.json:
        print(json.dumps(cur, indent=2, sort_keys=True))
        return 0
    print("builder: %s%s" % (cur["builder"], ", until %s" % _when(cur["until"]) if cur["until"] else ""))
    if cur["builder"] == "second":
        guard = project.cfg.get("builder.route_guard") and project.cfg.get("builder.route_paths")
        print("build and fold work goes to the second model with `fleet ask build`"
              + ("; the route guard refuses edits over %d lines under: %s"
                 % (project.cfg.get("builder.route_max_lines"),
                    ", ".join(project.cfg.get("builder.route_paths"))) if guard else ""))
    return 0
