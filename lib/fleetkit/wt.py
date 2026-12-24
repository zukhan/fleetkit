"""Per-change worktrees: create one, finish one, list them, sweep the merged ones.

Each change gets its own worktree and branch, so parallel sessions never share
a HEAD or an index. The primary clone stays on the protected branch.
"""
from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path
from typing import List, Optional

from . import FleetError, claims, config, gitcmd, session, state

SLUG = re.compile(r"[a-z0-9][a-z0-9._-]*\Z")
SHOW = 20  # most changed files listed in a refusal


def _protected(project) -> str:
    return project.cfg.get("project.protected_branch")


def path_for(project, slug: str) -> Path:
    prefix = project.cfg.get("project.worktree_prefix") or project.primary.name + "-"
    return project.primary.parent / (prefix + slug)


def _claim(project, slug: str) -> Optional[dict]:
    return next((c for c in claims.all(project) if c["name"] == slug), None)


def _held_by_other(claim: Optional[dict], sid: Optional[str]) -> bool:
    return bool(claim) and not claim["stale"] and claim.get("session_id") != sid


def _status(path) -> List[str]:
    rc, out, _ = gitcmd.run(["status", "--porcelain"], path)
    return [ln for ln in out.splitlines() if ln.strip()] if rc == 0 else ["?? (git status failed)"]


def _listing(lines: List[str]) -> str:
    more = "\n  ... and %d more" % (len(lines) - SHOW) if len(lines) > SHOW else ""
    return "\n".join("  " + ln for ln in lines[:SHOW]) + more


def new(project, slug: str, ref: Optional[str] = None, sid: Optional[str] = None) -> Path:
    """Create ``<parent>/<prefix><slug>`` on a new branch ``slug`` and claim it."""
    main = _protected(project)
    if not SLUG.match(slug) or not gitcmd.ok(["check-ref-format", "--branch", slug], project.primary):
        raise FleetError("'%s' is not a usable slug: lower-case letters, digits, '.', '_' and "
                         "'-', starting with a letter or digit" % slug)
    if slug == main:
        raise FleetError("'%s' is the protected branch" % slug)
    path = path_for(project, slug)
    if gitcmd.branch_exists(project.primary, slug):
        raise FleetError("branch '%s' already exists. Pick another slug, or finish the old one "
                         "with `fleet wt done %s`." % (slug, slug))
    if path.exists():
        raise FleetError("%s already exists. Pick another slug or remove that directory." % path)
    start = ref or main
    if not gitcmd.ok(["rev-parse", "--verify", "--quiet", start + "^{commit}"], project.primary):
        raise FleetError("'%s' is not a commit in this repository" % start)
    if sid:
        claims.take(project, slug, sid, what="worktree", worktree=str(path))
    try:
        gitcmd.git(["worktree", "add", "-q", "-b", slug, str(path), start], project.primary)
    except FleetError:
        if sid:
            claims.release(project, slug, sid)
        raise
    return path


def rows(project) -> List[dict]:
    """Every linked worktree: branch, merged or not, ahead count, claim, last commit time."""
    main = _protected(project)
    held = dict((c["name"], c) for c in claims.all(project))
    primary = os.path.realpath(str(project.primary))
    inside = os.path.realpath(str(project.common_dir or project.state_dir)) + os.sep
    out = []
    for w in gitcmd.worktrees(project.primary):
        path = os.path.realpath(w["path"])
        if path == primary or path.startswith(inside):  # the primary, or fleetkit's own worktrees
            continue
        branch = w["branch"]
        row = {"path": path, "branch": branch, "merged": False, "fresh": False, "ahead": None,
               "last_commit": None, "claim": held.get(branch) if branch else None,
               "present": os.path.isdir(path)}
        tip = branch or w["head"]
        rc, when, _ = gitcmd.run(["log", "-1", "--format=%ct", tip], project.primary)
        row["last_commit"] = int(when) if rc == 0 and when.strip().isdigit() else None
        if branch and branch != main:
            row["merged"] = gitcmd.ok(["merge-base", "--is-ancestor", branch, main], project.primary)
            rc, n, _ = gitcmd.run(["rev-list", "--count", "%s..%s" % (main, branch)], project.primary)
            row["ahead"] = int(n) if rc == 0 and n.strip().isdigit() else None
            rc, log, _ = gitcmd.run(["reflog", "show", "--format=%H", branch], project.primary)
            row["fresh"] = rc == 0 and len(log.split()) == 1  # created, never committed to
        out.append(row)
    return out


def done(project, slug: str, discard_untracked: bool = False, sid: Optional[str] = None) -> List[str]:
    """Remove a merged, clean worktree, its branch and its claim. Returns what was removed."""
    main = _protected(project)
    if slug == main:
        raise FleetError("'%s' is the protected branch" % slug)
    row = next((r for r in rows(project) if r["branch"] == slug), None)
    if row is None and not gitcmd.branch_exists(project.primary, slug):
        raise FleetError("no worktree or branch named '%s'. `fleet wt list` shows them." % slug)
    if not gitcmd.ok(["merge-base", "--is-ancestor", slug, main], project.primary):
        raise FleetError("branch '%s' is not merged into %s, so its work would be lost. Land it "
                         "with `fleet land integrate %s` first." % (slug, main, slug))
    claim = _claim(project, slug)
    if _held_by_other(claim, sid):
        raise FleetError("'%s' is claimed by session %s, which is live. Ask it to finish the "
                         "worktree, or release the claim with `fleet claim release %s --force`."
                         % (slug, claim.get("session_id"), slug))
    removed = []
    if row is not None and row["present"]:
        here = os.path.realpath(os.getcwd()) + os.sep
        if here.startswith(row["path"] + os.sep):
            raise FleetError("this shell is inside %s. `cd %s` first, then run it again."
                             % (row["path"], project.primary))
        status = _status(row["path"])
        tracked = [ln for ln in status if not ln.startswith("??")]
        if tracked:
            raise FleetError("%s has uncommitted changes. Commit and land them, or restore the "
                             "files:\n%s" % (row["path"], _listing(tracked)))
        if status and not discard_untracked:
            raise FleetError("%s has untracked files. Move what you need, then pass "
                             "--discard-untracked:\n%s" % (row["path"], _listing(status)))
        args = ["worktree", "remove"] + (["--force"] if status else []) + [row["path"]]
        gitcmd.git(args, project.primary)
        removed.append("worktree %s" % row["path"])
    gitcmd.run(["worktree", "prune"], project.primary)
    if gitcmd.branch_exists(project.primary, slug):
        # -d checks against HEAD or the upstream; the merge into the protected branch is verified above
        if not gitcmd.ok(["branch", "-d", slug], project.primary):
            gitcmd.git(["branch", "-D", slug], project.primary)
        removed.append("branch %s" % slug)
    if claims.release(project, slug):
        removed.append("claim %s" % slug)
    return removed


def _skip_reason(row: dict, sid: Optional[str]) -> Optional[str]:
    """Why the sweep leaves this worktree alone, or None when it can be finished."""
    if not row["branch"]:
        return "detached HEAD"
    if not row["merged"]:
        return "not merged"
    if row["fresh"]:
        return "new, no commits yet"
    if _held_by_other(row["claim"], sid):
        return "claimed by live session %s" % row["claim"].get("session_id")
    if row["present"] and _status(row["path"]):
        return "merged, but has uncommitted or untracked files"
    return None


def _age(ts: Optional[int]) -> str:
    if not ts:
        return "-"
    mins = max(int(state.now() - ts) // 60, 0)
    return "%dm" % mins if mins < 120 else "%dh" % (mins // 60) if mins < 2880 else "%dd" % (mins // 1440)


def cli(cmd: str, argv: list) -> int:
    ap = argparse.ArgumentParser(prog="fleet " + cmd, description=(
        "Create, finish and sweep per-change worktrees."))
    sub = ap.add_subparsers(dest="verb")
    sp = sub.add_parser("new", help="create a worktree and branch for one change")
    sp.add_argument("slug")
    sp.add_argument("--from", dest="ref", default=None, help="start point (default: the protected branch)")
    sp = sub.add_parser("done", help="remove a merged worktree, its branch and its claim")
    sp.add_argument("slug")
    sp.add_argument("--discard-untracked", action="store_true", help="delete untracked files too")
    sp = sub.add_parser("list", help="every linked worktree")
    sp.add_argument("--json", action="store_true")
    sp = sub.add_parser("sweep", help="list, or with --apply finish, every merged and clean worktree")
    sp.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)
    if not args.verb:
        ap.print_usage()
        return 2
    project = config.require_project()
    if project.common_dir is None:
        raise FleetError("worktrees need a git repository")
    sid = session.current_id(None, project)
    if args.verb == "new":
        path = new(project, args.slug, args.ref, sid)
        print("created %s on branch %s" % (path, args.slug))
        print("claimed '%s' for this session" % args.slug if sid else
              "no session id, so no claim was taken (set FLEETKIT_SESSION_ID to claim)")
        print("next: cd %s and make every edit for this change there. Land it with "
              "`fleet land integrate %s`, then `fleet wt done %s`." % (path, args.slug, args.slug))
        return 0
    if args.verb == "done":
        for item in done(project, args.slug, args.discard_untracked, sid):
            print("removed %s" % item)
        return 0
    found = rows(project)
    if args.verb == "list":
        if args.json:
            print(json.dumps(found, indent=2, sort_keys=True))
            return 0
        for r in found:
            c = r["claim"]
            state_ = "merged" if r["merged"] and not r["fresh"] else "new" if r["fresh"] else "open"
            print("%-24s %-7s ahead %-4s last commit %-5s %s  %s" % (
                r["branch"] or "(detached)", state_, "-" if r["ahead"] is None else r["ahead"],
                _age(r["last_commit"]),
                "claimed by %s%s" % (c.get("session_id"), " (stale)" if c["stale"] else "") if c
                else "unclaimed", r["path"]))
        if not found:
            print("no linked worktrees")
        return 0
    failed = 0
    for r in found:  # sweep
        reason = _skip_reason(r, sid)
        if reason:
            print("keep    %-24s %s" % (r["branch"] or r["path"], reason))
        elif not args.apply:
            print("remove  %-24s merged and clean (run with --apply)" % r["branch"])
        else:
            try:
                done(project, r["branch"], False, sid)
                print("removed %-24s worktree, branch and claim" % r["branch"])
            except FleetError as exc:
                failed += 1
                print("failed  %-24s %s" % (r["branch"], exc))
    if not found:
        print("no linked worktrees")
    return 1 if failed else 0
