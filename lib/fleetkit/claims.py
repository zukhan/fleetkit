"""Claims on lanes, roles and worktrees: one JSON file per claim, created exclusively.

A claim says "this session is working on this name". Identity is the session
id. A hook refreshes the heartbeat; a claim whose heartbeat is older than
``claims.ttl_minutes`` is stale and can be taken with ``--steal``.
"""
from __future__ import annotations

import argparse
import json
import socket
from typing import List, Optional

from . import FleetError, config, session, state

PRUNE_DAYS = 7  # a claim stale for this long is removed by `fleet prune`
NO_SESSION = ("cannot tell which session this is. Run the command from inside a Claude Code "
              "session, or set FLEETKIT_SESSION_ID.")


def _norm(name: str) -> str:
    text = str(name or "").strip()
    if not text:
        raise FleetError("a claim needs a name, for example lane-1, fixer or a worktree slug")
    return state.safe_name(text)[:80]


def _file(project, name: str):
    return state.path(project, "claims", name + ".json")


def _ttl(project) -> float:
    return float(project.cfg.get("claims.ttl_minutes")) * 60


def _view(project, rec: dict) -> dict:
    """The stored claim plus ``stale``, ``age_minutes`` and ``idle_minutes``."""
    t = state.now()
    out = dict(rec)
    idle = t - float(rec.get("heartbeat") or 0)
    out["stale"] = idle > _ttl(project)
    out["age_minutes"] = int((t - float(rec.get("claimed_at") or 0)) // 60)
    out["idle_minutes"] = int(idle // 60)
    return out


def _describe(c: dict) -> str:
    what = " (%s)" % c["what"] if c.get("what") else ""
    return "session %s%s, claimed %d min ago, last heartbeat %d min ago" % (
        c.get("session_id"), what, c["age_minutes"], c["idle_minutes"])


def all(project) -> List[dict]:
    """Every claim, sorted by name, each with ``stale`` and ``age_minutes``."""
    d = project.state_dir / "claims"
    if not d.is_dir():
        return []
    recs = [state.read_json(p, None) for p in sorted(d.glob("*.json"))]
    return [_view(project, r) for r in recs if isinstance(r, dict) and r.get("name")]


def for_session(project, sid: Optional[str]) -> List[dict]:
    return [c for c in all(project) if sid and c.get("session_id") == sid]


def take(project, name: str, sid: Optional[str], what: str = "", worktree=None,
         steal: bool = False) -> dict:
    """Claim ``name`` for session ``sid``. FleetError when another session holds it.

    Taking a claim the session already holds refreshes it. ``steal`` works
    only on a stale claim; the returned claim then carries ``previous``.
    """
    if not sid:
        raise FleetError(NO_SESSION)
    name = _norm(name)
    t = state.now()
    new = {"name": name, "session_id": str(sid), "what": what or "",
           "worktree": str(worktree) if worktree else None,
           "host": socket.gethostname(), "claimed_at": t, "heartbeat": t}
    p = _file(project, name)
    with state.lock(project, "claims", timeout=10):
        if state.create_exclusive(p, new):
            return _view(project, new)
        cur = state.read_json(p, None)
        if not isinstance(cur, dict) or not cur.get("session_id"):  # unreadable: replace it
            state.write_json(p, new)
            return _view(project, new)
        if cur["session_id"] == str(sid):
            cur["heartbeat"] = t
            cur["what"] = what or cur.get("what") or ""
            cur["worktree"] = new["worktree"] or cur.get("worktree")
            state.write_json(p, cur)
            return _view(project, cur)
        held = _view(project, cur)
        ttl = int(_ttl(project) // 60)
        if not held["stale"]:
            raise FleetError("'%s' is held by %s. It is live (claims go stale after %d min "
                             "without a heartbeat), so it cannot be taken%s."
                             % (name, _describe(held), ttl, " with --steal" if steal else ""))
        if not steal:
            raise FleetError("'%s' is held by %s. It is stale: take it with --steal."
                             % (name, _describe(held)))
        state.write_json(p, new)
        out = _view(project, new)
        out["previous"] = held
        return out


def release(project, name: str, sid: Optional[str] = None) -> bool:
    """Remove a claim. False when there is none. ``sid=None`` releases whoever holds it."""
    name = _norm(name)
    p = _file(project, name)
    with state.lock(project, "claims", timeout=10):
        cur = state.read_json(p, None)
        if cur is None and not p.exists():
            return False
        if sid and isinstance(cur, dict) and cur.get("session_id") not in (None, str(sid)):
            raise FleetError("'%s' is held by %s, not by this session. Its holder releases it, "
                             "or use --force." % (name, _describe(_view(project, cur))))
        try:
            p.unlink()
        except OSError:
            return False
        return True


def on_heartbeat(ev):
    """Stop and UserPromptSubmit: refresh the heartbeat of this session's claims."""
    if ev.is_subagent or not ev.session_id:
        return None
    mine = for_session(ev.project, ev.session_id)
    if not mine:
        return None
    try:
        with state.lock(ev.project, "claims", timeout=2):
            for c in mine:
                p = _file(ev.project, c["name"])
                cur = state.read_json(p, None)
                if isinstance(cur, dict) and cur.get("session_id") == ev.session_id:
                    cur["heartbeat"] = state.now()
                    state.write_json(p, cur)
    except state.LockTimeout:
        pass  # the next event refreshes it
    return None


def prune(project) -> List[str]:
    """Remove claims that have been stale for more than PRUNE_DAYS. Returns what was removed."""
    removed = []
    limit = _ttl(project) + PRUNE_DAYS * 86400
    for c in all(project):
        if state.now() - float(c.get("heartbeat") or 0) > limit and release(project, c["name"]):
            removed.append("claim %s (session %s, idle %d days)"
                           % (c["name"], c.get("session_id"), c["idle_minutes"] // 1440))
    return removed


def _table(rows: List[dict]) -> str:
    if not rows:
        return "no claims"
    lines = ["%-20s %-6s %-9s %-24s %s" % ("NAME", "STATE", "IDLE", "SESSION", "WHAT")]
    for c in rows:
        what = c.get("what") or ""
        if c.get("worktree"):
            what = (what + "  " if what else "") + c["worktree"]
        lines.append("%-20s %-6s %-9s %-24s %s" % (
            c["name"], "stale" if c["stale"] else "live", "%d min" % c["idle_minutes"],
            c.get("session_id"), what))
    return "\n".join(lines)


def cli(cmd: str, argv: list) -> int:
    ap = argparse.ArgumentParser(prog="fleet " + cmd, description=(
        "Claim, release and list lanes, roles and worktrees."))
    sub = ap.add_subparsers(dest="verb")
    sp = sub.add_parser("take", help="claim a name for this session")
    sp.add_argument("name")
    sp.add_argument("--what", default="", help="one line on what the claim is for")
    sp.add_argument("--worktree", default=None, help="the worktree path this claim covers")
    sp.add_argument("--steal", action="store_true", help="take a stale claim from its holder")
    sp = sub.add_parser("release", help="give a claim up")
    sp.add_argument("name")
    sp.add_argument("--force", action="store_true", help="release another session's claim")
    for verb, text in (("list", "every claim"), ("mine", "this session's claims")):
        sp = sub.add_parser(verb, help=text)
        sp.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if not args.verb:
        ap.print_usage()
        return 2
    project = config.require_project()
    sid = session.current_id(None, project)
    if args.verb == "list":
        rows = all(project)
    elif not sid and not (args.verb == "release" and args.force):
        raise FleetError(NO_SESSION)
    if args.verb == "take":
        c = take(project, args.name, sid, what=args.what, worktree=args.worktree, steal=args.steal)
        print("claimed '%s' for session %s" % (c["name"], sid))
        if c.get("previous"):
            print("taken from %s" % _describe(c["previous"]))
        return 0
    if args.verb == "release":
        if release(project, args.name, None if args.force else sid):
            print("released '%s'" % _norm(args.name))
            return 0
        print("no claim named '%s'" % _norm(args.name))
        return 1
    if args.verb == "mine":
        rows = for_session(project, sid)
    print(json.dumps(rows, indent=2, sort_keys=True) if args.json else _table(rows))
    return 0
