"""The chief's address and the file inbox.

The chief registers once. Any session sends a note with ``fleet inbox send``;
the note is a file, so it is there whether or not the chief is awake. A
SendMessage to the chief's reachable name is only the wake-up.
"""
from __future__ import annotations

import argparse
import json
import os
import time
from typing import List, Optional

from . import FleetError, claims, config, session, state

TEXT_CAP = 4000
DONE_KEEP_DAYS = 14   # a done note is deleted after this
ANY_KEEP_DAYS = 90    # an unread note nobody closed is deleted after this


def chief(project) -> Optional[dict]:
    """``{session_id, name, registered_at}`` of the registered chief, or None."""
    rec = state.read_json(project.state_dir / "chief.json", None)
    return rec if isinstance(rec, dict) and rec.get("session_id") else None


def register(project, sid: Optional[str], name: Optional[str] = None) -> dict:
    """Make ``sid`` the chief: take the ``chief`` claim (a stale one is stolen) and write chief.json."""
    try:
        claim = claims.take(project, "chief", sid, what="chief")
    except FleetError:  # held, or no session id: the second try raises unless the claim is stale
        claim = claims.take(project, "chief", sid, what="chief", steal=True)
    old = chief(project) or {}
    rec = {"session_id": str(sid), "registered_at": state.now(),
           "name": name or (old.get("name") if old.get("session_id") == sid else None) or "chief"}
    state.write_json(state.path(project, "chief.json"), rec)
    rec = dict(rec)
    rec["previous"] = claim.get("previous")
    return rec


def _notes(project) -> List[dict]:
    d = project.state_dir / "inbox"
    if not d.is_dir():
        return []
    recs = [state.read_json(p, None) for p in sorted(d.glob("*.json"))]
    notes = [r for r in recs if isinstance(r, dict) and r.get("id")]
    return sorted(notes, key=lambda n: (float(n.get("sent_at") or 0), n["id"]))  # oldest first


def unread(project) -> List[dict]:
    """Notes not yet marked done, oldest first."""
    return [n for n in _notes(project) if not n.get("done")]


def send(project, text: str, sender: Optional[str] = None) -> dict:
    """Store one note for the chief and return it. ``sender`` defaults to the session's claims."""
    text = str(text or "").strip()
    if not text:
        raise FleetError("an inbox note needs some text")
    sid = session.current_id(None, project)
    if not sender:
        names = [c["name"] for c in claims.for_session(project, sid)]
        sender = ", ".join(names) if names else (sid or "unknown")
    t = state.now()
    note = {"from": str(sender), "session_id": sid, "sent_at": t, "done": False,
            "text": text[:TEXT_CAP], "truncated": len(text) > TEXT_CAP}
    for _ in range(5):  # the short id makes a clash unlikely; retry if it happens
        note["id"] = "%s-%s" % (time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(t)), os.urandom(3).hex())
        if state.create_exclusive(state.path(project, "inbox", note["id"] + ".json"), note):
            return note
    raise FleetError("could not write the inbox note")


def mark_done(project, ident: str) -> List[str]:
    """Mark one note done by id (a unique part of the id is enough), or every note with ``all``."""
    open_notes = unread(project)
    if ident == "all":
        hits = open_notes
    else:
        hits = [n for n in open_notes if n["id"] == ident] or [n for n in open_notes if ident in n["id"]]
        if not hits:
            raise FleetError("no open note matches '%s'. `fleet inbox list` shows the ids." % ident)
        if len(hits) > 1:
            raise FleetError("'%s' matches %d notes: %s" % (ident, len(hits),
                                                              ", ".join(n["id"] for n in hits)))
    for n in hits:
        n["done"] = True
        n["done_at"] = state.now()
        state.write_json(state.path(project, "inbox", n["id"] + ".json"), n)
    return [n["id"] for n in hits]


def on_session_start(ev):
    """Tell a session who the chief is, or tell the chief how many notes are waiting."""
    from .hookio import Result
    if ev.is_subagent or not ev.session_id:
        return None
    ch = chief(ev.project)
    if ch is None:
        return None
    if ch["session_id"] == ev.session_id:
        count = len(unread(ev.project))
        if not count:
            return None
        return Result(context=["fleetkit: you are the registered chief and the inbox holds %d "
                               "unread note%s. Read them with `fleet inbox list`, close each with "
                               "`fleet inbox done <id>`." % (count, "" if count == 1 else "s")])
    return Result(context=["fleetkit: the chief of this fleet is '%s'. Send blocks and questions "
                           "with `fleet inbox send \"<text>\"`; the note is kept until the chief "
                           "reads it. A SendMessage to that name only wakes it." % ch["name"]])


def prune(project) -> List[str]:
    """Delete done notes older than DONE_KEEP_DAYS, and any note older than ANY_KEEP_DAYS."""
    removed = []
    t = state.now()
    for n in _notes(project):
        if n.get("done"):
            old = t - float(n.get("done_at") or n.get("sent_at") or 0) > DONE_KEEP_DAYS * 86400
        else:
            old = t - float(n.get("sent_at") or 0) > ANY_KEEP_DAYS * 86400
        if old:
            try:
                (project.state_dir / "inbox" / (n["id"] + ".json")).unlink()
                removed.append("inbox note %s" % n["id"])
            except OSError:
                pass
    return removed


def _show(n: dict) -> str:
    mins = max(int(state.now() - float(n.get("sent_at") or 0)) // 60, 0)
    age = "%d min ago" % mins if mins < 120 else "%d h ago" % (mins // 60)
    head = "%s  from %s, %s%s" % (n["id"], n.get("from"), age, "  [done]" if n.get("done") else "")
    return head + "\n" + "\n".join("    " + ln for ln in str(n.get("text", "")).splitlines())


def _cli_chief(args, project) -> int:
    if args.verb == "register":
        rec = register(project, session.current_id(None, project), args.name)
        print("this session is now the chief, reachable as '%s'" % rec["name"])
        if rec.get("previous"):
            print("the previous chief was session %s (stale)" % rec["previous"].get("session_id"))
        return 0
    ch = chief(project)
    if ch is None:
        print("no chief is registered. The chief session runs `fleet chief register`.")
        return 1
    claim = next((c for c in claims.all(project) if c["name"] == "chief"), None)
    live = "no claim" if claim is None or claim.get("session_id") != ch["session_id"] else (
        "stale" if claim["stale"] else "live")
    print("chief: '%s', session %s, registered %s, %s" % (
        ch["name"], ch["session_id"], state.stamp(ch.get("registered_at")), live))
    return 0


def cli(cmd: str, argv: list) -> int:
    ap = argparse.ArgumentParser(prog="fleet " + cmd, description=(
        "Register this session as the chief, or show who the chief is." if cmd == "chief" else
        "Send a note to the chief, or read the chief's inbox."))
    sub = ap.add_subparsers(dest="verb")
    if cmd == "chief":
        sp = sub.add_parser("register", help="make this session the chief")
        sp.add_argument("--name", default=None, help="the name other sessions can message")
        sub.add_parser("show", help="who the chief is")
    else:
        sp = sub.add_parser("send", help="leave a note for the chief")
        sp.add_argument("text")
        sp.add_argument("--from", dest="sender", default=None, help="who the note is from")
        sp = sub.add_parser("list", help="unread notes, oldest first")
        sp.add_argument("--all", action="store_true", help="include notes already done")
        sp.add_argument("--json", action="store_true")
        sp = sub.add_parser("done", help="mark a note done")
        sp.add_argument("id", help="a note id, a unique part of one, or `all`")
    args = ap.parse_args(argv)
    if not args.verb:
        ap.print_usage()
        return 2
    project = config.require_project()
    if cmd == "chief":
        return _cli_chief(args, project)
    if args.verb == "send":
        note = send(project, args.text, args.sender)
        print("sent note %s%s" % (note["id"], " (cut to %d characters)" % TEXT_CAP
                                  if note["truncated"] else ""))
        ch = chief(project)
        print("the chief is reachable as '%s': a SendMessage to that name wakes it sooner"
              % ch["name"] if ch else "no chief is registered yet; the note waits in the inbox")
        return 0
    if args.verb == "done":
        for ident in mark_done(project, args.id):
            print("done %s" % ident)
        return 0
    notes = _notes(project) if args.all else unread(project)
    if args.json:
        print(json.dumps(notes, indent=2, sort_keys=True))
    else:
        print("\n".join(_show(n) for n in notes) if notes else "the inbox is empty")
    return 0
