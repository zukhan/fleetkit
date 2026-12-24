"""The chief's sweep: what changed since the last sweep, and what still needs someone.

A cursor (``sweep/cursor.json``) records what the last sweep saw, so each
sweep prints only the difference. Empty sections are left out.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from typing import List, Tuple

from . import config, gitcmd, state

LANDINGS_SHOWN = 20
ROWS_SHOWN = 20
NOTE_CHARS = 200


def _short(text, limit: int = NOTE_CHARS) -> str:
    flat = " ".join(str(text).split())
    return flat if len(flat) <= limit else flat[:limit - 3].rstrip() + "..."


def _hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:12]


def _landings(project, old) -> Tuple[List[str], int, str]:
    """(lines, how many landings, the protected branch's sha now)."""
    main = project.cfg.get("project.protected_branch")
    rc, sha, _ = gitcmd.run(["rev-parse", "--verify", "--quiet", "refs/heads/" + main], project.primary)
    sha = sha.strip()
    if rc != 0 or not sha or sha == old:
        return [], 0, sha or (old or "")
    if old and not gitcmd.ok(["merge-base", "--is-ancestor", old, sha], project.primary):
        return ["%s no longer contains %s, the commit the last sweep saw: it was rewound or "
                "rewritten" % (main, old[:10])], 1, sha
    args = ["log", "--first-parent", "--oneline"]
    args += ["%s..%s" % (old, sha)] if old else ["-n", str(LANDINGS_SHOWN), sha]
    rc, out, _ = gitcmd.run(args, project.primary)
    lines = out.splitlines() if rc == 0 else []
    total = len(lines)
    if total > LANDINGS_SHOWN:
        lines = lines[:LANDINGS_SHOWN] + ["... and %d more" % (total - LANDINGS_SHOWN)]
    return lines, total, sha


def _claims(project, seen) -> Tuple[List[str], int, dict, list]:
    """(lines, how many changes, the claim state now, every claim). ``seen`` None lists them all."""
    from . import claims
    every = claims.all(project)
    now = dict((c["name"], {"session_id": c.get("session_id"), "stale": c["stale"]}) for c in every)
    lines = []
    for c in every:
        was = (seen or {}).get(c["name"])
        who = "session %s%s" % (c.get("session_id"), " (%s)" % c["what"] if c.get("what") else "")
        if c["stale"]:
            lines.append("stale: %s, %s, no heartbeat for %d min" % (c["name"], who, c["idle_minutes"]))
        elif was is None:
            lines.append("%s: %s, %s" % ("held" if seen is None else "new", c["name"], who))
        elif was.get("session_id") != c.get("session_id"):
            lines.append("new holder: %s, %s (was session %s)" % (c["name"], who, was.get("session_id")))
    for name, was in sorted((seen or {}).items()):
        if name not in now:
            lines.append("released: %s (was session %s)" % (name, was.get("session_id")))
    return lines, len(lines), now, every


def _quiet(project, every: list) -> List[str]:
    """Worktrees with a live claim and no commit for ``sweep.quiet_hours``."""
    limit = float(project.cfg.get("sweep.quiet_hours")) * 3600
    lines = []
    for c in every:
        path = c.get("worktree")
        if c["stale"] or not path or not os.path.isdir(path):
            continue
        rc, when, _ = gitcmd.run(["log", "-1", "--format=%ct"], path)
        last = max(int(when) if rc == 0 and when.strip().isdigit() else 0,
                   float(c.get("claimed_at") or 0))  # a new worktree starts its clock at the claim
        idle = state.now() - last
        if idle > limit:
            lines.append("%s: no commit for %.1f h (session %s, %s)"
                         % (c["name"], idle / 3600, c.get("session_id"), path))
    return lines


def _new_rows(rows, seen, everything: bool) -> List[str]:
    fresh = [r for r in rows if everything or _hash(r) not in seen]
    lines = [_short(r) for r in fresh[:ROWS_SHOWN]]
    if len(fresh) > ROWS_SHOWN:
        lines.append("... and %d more" % (len(fresh) - ROWS_SHOWN))
    return lines


def collect(project, everything: bool = False) -> Tuple[dict, dict]:
    """(report, next cursor). The report is ``{"sections": [...], "summary", "unavailable", "since"}``."""
    from . import inbox
    cursor = state.read_json(project.state_dir / "sweep" / "cursor.json", None)
    cursor = cursor if isinstance(cursor, dict) else {}
    first = everything or not cursor
    sections, counts, unavailable = [], [], []

    def add(title: str, lines: List[str], count_text: str = "") -> None:
        if lines:
            sections.append({"title": title, "lines": lines})
            if count_text:
                counts.append(count_text)

    main = project.cfg.get("project.protected_branch")
    lines, n, sha = _landings(project, None if first else cursor.get("sha"))
    add("landings on %s (%d)" % (main, n) if cursor.get("sha") and not first
        else "latest landings on %s" % main, lines, "%d landing%s" % (n, "" if n == 1 else "s"))

    lines, n, claim_state, every = _claims(project, None if first else cursor.get("claims") or {})
    add("claims", lines, "%d claim line%s" % (n, "" if n == 1 else "s"))

    notes = inbox.unread(project)
    seen_ids = set() if first else set(cursor.get("inbox_ids") or [])
    new = [x for x in notes if x["id"] not in seen_ids]
    add("inbox (%d new, %d unread): `fleet inbox list`" % (len(new), len(notes)),
        ["%s from %s: %s" % (x["id"], x.get("from"), _short(x.get("text", ""))) for x in new],
        "%d new note%s" % (len(new), "" if len(new) == 1 else "s"))

    row_hashes = cursor.get("rows") or []
    try:  # another subsystem: the sweep still prints the rest without it
        from . import tidy
        rows = tidy.open_rows(project)
        seen_rows = set(row_hashes)
        for key, title in (("queue", "queue"), ("for_human", "for the human")):
            items = [str(r) for r in rows.get(key) or []]
            lines = _new_rows(items, seen_rows, first)
            add("%s (%d open)" % (title, len(items)), lines, "%d open %s" % (len(items), title))
        row_hashes = [_hash(str(r)) for k in ("queue", "for_human") for r in rows.get(k) or []]
    except ImportError:
        unavailable.append("queue and for-human items (the tidy module is not installed)")
    except Exception as exc:
        unavailable.append("queue and for-human items (%s)" % _short(exc, 120))

    lines = _quiet(project, every)
    add("quiet worktrees", lines, "%d quiet" % len(lines))

    try:
        from . import ledger
        run = ledger.latest_run(project) or {}
        issues = len(ledger.open_issues(project))
        lines = []
        if run.get("status") == "red":
            lines.append("the latest watch run is RED at %s: `fleet watch status`"
                         % str(run.get("sha") or "?")[:10])
        if issues:
            lines.append("%d open issue%s: `fleet issues list`" % (issues, "" if issues == 1 else "s"))
        add(main, lines, ("%s is red, " % main if run.get("status") == "red" else "")
            + "%d open issue%s" % (issues, "" if issues == 1 else "s"))
    except ImportError:
        unavailable.append("watch runs and issues (the ledger module is not installed)")
    except Exception as exc:
        unavailable.append("watch runs and issues (%s)" % _short(exc, 120))

    report = {"sections": sections, "unavailable": unavailable,
              "since": None if first else cursor.get("time"),
              "summary": ", ".join(counts) if sections else "nothing changed"}
    nxt = {"time": state.now(), "sha": sha, "claims": claim_state,
           "inbox_ids": [x["id"] for x in notes], "rows": row_hashes}
    return report, nxt


def render(report: dict) -> str:
    out = []
    for s in report["sections"]:
        out.append(s["title"] + ":")
        out += ["  " + ln for ln in s["lines"]]
    out += ["unavailable: " + u for u in report["unavailable"]]
    since = " since %s" % state.stamp(report["since"]) if report["since"] else ""
    out.append(("sweep: " if report["sections"] else "") + report["summary"] + since)
    return "\n".join(out)


def cli(cmd: str, argv: list) -> int:
    ap = argparse.ArgumentParser(prog="fleet " + cmd, description=(
        "Print what changed since the last sweep: landings, claims, inbox notes, open rows, "
        "quiet worktrees and a red protected branch."))
    ap.add_argument("--all", action="store_true", help="ignore the cursor and print everything")
    ap.add_argument("--peek", action="store_true", help="do not move the cursor")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    project = config.require_project()
    report, cursor = collect(project, everything=args.all)
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else render(report))
    if not args.peek:
        state.write_json(state.path(project, "sweep", "cursor.json"), cursor)
    return 0
