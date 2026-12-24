"""The failure ledger: test runs, issues and landing audit rows in one SQLite file.

The file is ``<state>/land/ledger.sqlite3`` (WAL mode, created on first use).
``land`` and ``watch`` write to it; ``fleet issues`` is the command for people.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import shutil
import sqlite3
import subprocess
from pathlib import Path
from typing import Any, List, Optional

from . import FleetError, config, state

SCHEMA_VERSION = 1  # stored in SQLite's user_version pragma
RUN_KINDS = ("watch", "preflight", "landing")
RUN_STATUSES = ("green", "red", "error")
ISSUE_STATUSES = ("open", "claimed", "fixed", "resolved")
UNRESOLVED = ("open", "claimed", "fixed")
NOTES_KEEP = 50       # notes kept per issue
LANDINGS_KEEP = 500   # audit rows kept by prune
TMP_KEEP_SECONDS = 24 * 3600

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, sha TEXT NOT NULL, branch TEXT,
    status TEXT NOT NULL, started_at REAL NOT NULL, ended_at REAL, log_path TEXT, detail TEXT);
CREATE INDEX IF NOT EXISTS runs_kind ON runs(kind, id);
CREATE TABLE IF NOT EXISTS issues (
    id INTEGER PRIMARY KEY AUTOINCREMENT, "key" TEXT NOT NULL, title TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open', owner TEXT, run_id INTEGER, sha TEXT, detail TEXT,
    created_at REAL NOT NULL, updated_at REAL NOT NULL, notes TEXT NOT NULL DEFAULT '[]');
CREATE INDEX IF NOT EXISTS issues_key ON issues("key", status);
CREATE TABLE IF NOT EXISTS landings (
    id INTEGER PRIMARY KEY AUTOINCREMENT, branch TEXT NOT NULL, tree TEXT NOT NULL,
    base TEXT NOT NULL, merged_sha TEXT NOT NULL, at REAL NOT NULL, "by" TEXT,
    override_reason TEXT, checks TEXT);
"""
_RUN_FIELDS = ("branch", "started_at", "ended_at", "log_path", "detail")
_ISSUE_FIELDS = ("title", "status", "owner", "run_id", "sha", "detail")


@contextlib.contextmanager
def _db(project, write: bool = False):
    """One connection per call: open, migrate if needed, commit, close."""
    conn = sqlite3.connect(str(state.path(project, "land", "ledger.sqlite3")), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise FleetError("the ledger was written by a newer fleetkit (schema %d, this one "
                             "knows %d). Update the plugin." % (version, SCHEMA_VERSION))
        if version < SCHEMA_VERSION:
            conn.executescript(_SCHEMA)
            conn.execute("PRAGMA user_version = %d" % SCHEMA_VERSION)
            conn.commit()
        if write:
            conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except sqlite3.Error as exc:
        raise FleetError("ledger: %s" % exc)
    finally:
        conn.close()


def _json(text: Any, default: Any) -> Any:
    try:
        return json.loads(text) if text else default
    except ValueError:
        return default


def _run(row) -> dict:
    d = dict(row)
    d["detail"] = _json(d.get("detail"), {})
    return d


def _issue(row) -> dict:
    d = dict(row)
    d["notes"] = _json(d.get("notes"), [])
    return d


def _landing(row) -> dict:
    d = dict(row)
    d["checks"] = _json(d.get("checks"), [])
    return d


def _check_fields(fields: dict, allowed) -> None:
    unknown = sorted(set(fields) - set(allowed))
    if unknown:
        raise ValueError("unknown ledger field(s): %s" % ", ".join(unknown))


# ---------------------------------------------------------------- runs

def record_run(project, kind: str, sha: str, status: str, **fields) -> int:
    """Insert one run row and return its id. Fields: branch, started_at, ended_at, log_path, detail."""
    _check_fields(fields, _RUN_FIELDS)
    if kind not in RUN_KINDS or status not in RUN_STATUSES:
        raise ValueError("run kind must be one of %s and status one of %s" % (RUN_KINDS, RUN_STATUSES))
    t = state.now()
    detail = fields.get("detail")
    with _db(project, write=True) as conn:
        cur = conn.execute(
            "INSERT INTO runs (kind, sha, branch, status, started_at, ended_at, log_path, detail) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (kind, sha, fields.get("branch"), status, fields.get("started_at", t),
             fields.get("ended_at", t), _text(fields.get("log_path")),
             detail if isinstance(detail, str) else json.dumps(detail or {}, sort_keys=True)))
        return int(cur.lastrowid)


def set_run(project, run_id: int, **fields) -> None:
    """Update fields of a run, for example the log path once the run id is known."""
    _check_fields(fields, _RUN_FIELDS + ("status",))
    if not fields:
        return
    if "detail" in fields and not isinstance(fields["detail"], str):
        fields["detail"] = json.dumps(fields["detail"] or {}, sort_keys=True)
    if "log_path" in fields:
        fields["log_path"] = _text(fields["log_path"])
    names = sorted(fields)
    with _db(project, write=True) as conn:
        conn.execute("UPDATE runs SET %s WHERE id=?" % ", ".join("%s=?" % n for n in names),
                     [fields[n] for n in names] + [run_id])


def runs(project, kind: Optional[str] = None, status: Optional[str] = None, limit: int = 5) -> List[dict]:
    """The newest runs first, optionally of one kind or status."""
    where, args = [], []  # type: ignore[var-annotated]
    for column, value in (("kind", kind), ("status", status)):
        if value:
            where.append(column + "=?")
            args.append(value)
    sql = "SELECT * FROM runs" + (" WHERE " + " AND ".join(where) if where else "")
    with _db(project) as conn:
        return [_run(r) for r in conn.execute(sql + " ORDER BY id DESC LIMIT ?", args + [limit])]


def latest_run(project, kind: str = "watch") -> Optional[dict]:
    found = runs(project, kind=kind, limit=1)
    return found[0] if found else None


def _text(value: Any) -> Optional[str]:
    return None if value is None else str(value)


# -------------------------------------------------------------- issues

def _append_note(notes: list, text: str) -> str:
    notes = list(notes) + [{"at": state.now(), "text": str(text)}]
    return json.dumps(notes[-NOTES_KEEP:])


def file_issue(project, key: str, title: str, **fields) -> int:
    """File an issue, or update the unresolved row with the same key. Returns the issue id.

    A row marked fixed that is filed again goes back to open: the fix did not hold.
    Fields: detail, owner, run_id, sha.
    """
    _check_fields(fields, ("detail", "owner", "run_id", "sha"))
    t = state.now()
    with _db(project, write=True) as conn:
        row = conn.execute('SELECT * FROM issues WHERE "key"=? AND status IN (?, ?, ?) '
                           "ORDER BY id DESC LIMIT 1", (key,) + UNRESOLVED).fetchone()
        if row is None:
            cur = conn.execute(
                'INSERT INTO issues ("key", title, status, owner, run_id, sha, detail, created_at, '
                "updated_at, notes) VALUES (?, ?, 'open', ?, ?, ?, ?, ?, ?, '[]')",
                (key, title, fields.get("owner"), fields.get("run_id"), fields.get("sha"),
                 fields.get("detail"), t, t))
            return int(cur.lastrowid)
        seen = "seen again" + (" in run %s" % fields["run_id"] if fields.get("run_id") else "")
        status = row["status"]
        if status == "fixed":
            status, seen = "open", "reopened: " + seen + " after it was marked fixed"
        sets = {"title": title, "status": status, "updated_at": t,
                "notes": _append_note(_json(row["notes"], []), seen)}
        sets.update({k: v for k, v in fields.items() if v is not None})
        names = sorted(sets)
        conn.execute("UPDATE issues SET %s WHERE id=?" % ", ".join("%s=?" % n for n in names),
                     [sets[n] for n in names] + [row["id"]])
        return int(row["id"])


def issues(project, include_resolved: bool = False, owner: Optional[str] = None,
           key_prefix: str = "") -> List[dict]:
    """Issues oldest first: unresolved ones, or every row with ``include_resolved``."""
    with _db(project) as conn:
        rows = [_issue(r) for r in conn.execute("SELECT * FROM issues ORDER BY id")]
    return [r for r in rows
            if (include_resolved or r["status"] in UNRESOLVED)
            and (owner is None or r["owner"] == owner)
            and r["key"].startswith(key_prefix)]


def open_issues(project) -> List[dict]:
    """Issues that still need someone: open or claimed."""
    return [r for r in issues(project) if r["status"] in ("open", "claimed")]


def get_issue(project, issue_id: int) -> Optional[dict]:
    with _db(project) as conn:
        row = conn.execute("SELECT * FROM issues WHERE id=?", (issue_id,)).fetchone()
    return _issue(row) if row is not None else None


def set_issue(project, issue_id: int, note: Optional[str] = None, **fields) -> dict:
    """Change fields of an issue (title, status, owner, run_id, sha, detail), with an optional note."""
    _check_fields(fields, _ISSUE_FIELDS)
    if fields.get("status") is not None and fields["status"] not in ISSUE_STATUSES:
        raise FleetError("issue status must be one of: %s" % ", ".join(ISSUE_STATUSES))
    with _db(project, write=True) as conn:
        row = conn.execute("SELECT * FROM issues WHERE id=?", (issue_id,)).fetchone()
        if row is None:
            raise FleetError("no issue %s. `fleet issues list --all` shows every row." % issue_id)
        sets = dict(fields, updated_at=state.now())
        if note:
            sets["notes"] = _append_note(_json(row["notes"], []), note)
        names = sorted(sets)
        conn.execute("UPDATE issues SET %s WHERE id=?" % ", ".join("%s=?" % n for n in names),
                     [sets[n] for n in names] + [issue_id])
        return _issue(conn.execute("SELECT * FROM issues WHERE id=?", (issue_id,)).fetchone())


def add_note(project, issue_id: int, text: str) -> dict:
    return set_issue(project, issue_id, note=text)


# ------------------------------------------------------------ landings

def check_writable(project) -> None:
    """Raise FleetError now if the ledger cannot take a write (locked, full disk, newer schema)."""
    with _db(project, write=True):
        pass

def record_landing(project, branch: str, tree: str, base: str, merged_sha: str, by: str = "",
                   override_reason: Optional[str] = None, checks: Optional[list] = None) -> int:
    """The audit row for one landing: exactly this tree on exactly this base."""
    with _db(project, write=True) as conn:
        cur = conn.execute(
            'INSERT INTO landings (branch, tree, base, merged_sha, at, "by", override_reason, checks) '
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (branch, tree, base, merged_sha, state.now(), by, override_reason,
             json.dumps(checks or [], sort_keys=True)))
        return int(cur.lastrowid)


def landings(project, limit: int = 5) -> List[dict]:
    with _db(project) as conn:
        return [_landing(r) for r in conn.execute("SELECT * FROM landings ORDER BY id DESC LIMIT ?",
                                                  (limit,))]


# --------------------------------------------------------------- prune

def prune(project, dry_run: bool = False) -> List[str]:
    """Delete resolved issues, runs and logs older than ``land.retain_days``. Returns what went.

    The newest run of each kind is kept whatever its age, so the last verdict stays known.
    Landing audit rows are kept by count, and leftover throwaway trees are removed after a day.
    """
    cutoff = state.now() - float(project.cfg.get("land.retain_days", 14)) * 86400
    removed: List[str] = []
    logs: List[str] = []
    with _db(project, write=True) as conn:
        old_runs = conn.execute(
            "SELECT id, log_path FROM runs WHERE COALESCE(ended_at, started_at) < ? AND id NOT IN "
            "(SELECT MAX(id) FROM runs GROUP BY kind)", (cutoff,)).fetchall()
        old_issues = conn.execute("SELECT id FROM issues WHERE status='resolved' AND updated_at < ?",
                                  (cutoff,)).fetchall()
        old_landings = conn.execute("SELECT id FROM landings ORDER BY id DESC LIMIT -1 OFFSET ?",
                                    (LANDINGS_KEEP,)).fetchall()
        logs = [r["log_path"] for r in old_runs if r["log_path"]]
        for table, rows in (("runs", old_runs), ("issues", old_issues), ("landings", old_landings)):
            if rows:
                removed.append("%d old %s from the ledger" % (len(rows), table))
                if not dry_run:
                    conn.executemany("DELETE FROM %s WHERE id=?" % table, [(r["id"],) for r in rows])
    land_dir = state.path(project, "land", "x").parent
    doomed = {Path(p) for p in logs}
    if (land_dir / "logs").is_dir():  # logs no run points at any more
        doomed.update(p for p in (land_dir / "logs").iterdir() if _mtime(p) < cutoff)
    if (land_dir / "tmp").is_dir():
        doomed.update(p for p in (land_dir / "tmp").iterdir()
                      if _mtime(p) < state.now() - TMP_KEEP_SECONDS)
    for p in sorted(doomed):
        try:
            inside = land_dir in p.resolve().parents
        except OSError:
            inside = False
        if not inside or not (p.exists() or p.is_symlink()):
            continue  # never delete outside our own directory
        removed.append("land/%s" % p.relative_to(land_dir) if land_dir in p.parents else str(p))
        if dry_run:
            continue
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(str(p), ignore_errors=True)
        else:
            with contextlib.suppress(OSError):
                p.unlink()
    if not dry_run and any(r.startswith("land/tmp") for r in removed) and project.common_dir is not None:
        # a removed throwaway tree is still registered with git until this runs
        with contextlib.suppress(Exception):
            subprocess.run(["git", "worktree", "prune"], cwd=str(project.primary),
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return removed


def _mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:
        return float("inf")


# ----------------------------------------------------------------- CLI

def _age_hours(issue: dict) -> str:
    return "%.1fh" % max(0.0, (state.now() - float(issue["created_at"])) / 3600)


def _show(issue: dict) -> str:
    lines = ["issue %d  [%s]  %s" % (issue["id"], issue["status"], issue["title"]),
             "key: %s" % issue["key"], "owner: %s" % (issue["owner"] or "-"),
             "age: %s  (updated %s)" % (_age_hours(issue), state.stamp(issue["updated_at"]))]
    if issue.get("run_id"):
        lines.append("run: %s" % issue["run_id"])
    if issue.get("sha"):
        lines.append("blamed commit: %s" % issue["sha"])
    if issue.get("detail"):
        lines += ["", issue["detail"].rstrip()]
    if issue["notes"]:
        lines += ["", "notes:"] + ["  %s  %s" % (state.stamp(n.get("at")), n.get("text", ""))
                                   for n in issue["notes"]]
    return "\n".join(lines)


def cli(cmd: str, argv: list) -> int:
    parser = argparse.ArgumentParser(prog="fleet " + cmd, description="The failure ledger.")
    sub = parser.add_subparsers(dest="verb")
    p = sub.add_parser("file", help="file an issue, or update the unresolved one with the same key")
    p.add_argument("--key", required=True)
    p.add_argument("--title", required=True)
    p.add_argument("--detail")
    p.add_argument("--owner")
    p = sub.add_parser("list", help="unresolved issues (open, claimed, fixed)")
    p.add_argument("--all", action="store_true", help="include resolved issues")
    p.add_argument("--owner")
    p.add_argument("--json", action="store_true")
    for verb, text in (("show", "print one issue with its notes"),
                       ("claim", "take an issue: --owner says who works on it"),
                       ("fixed", "a fix exists; a green watch run resolves issues the watch filed "
                                 "(key `watch:...`), close any other with `resolve`"),
                       ("resolve", "close an issue by hand"),
                       ("reassign", "hand an issue to another owner"),
                       ("note", "add a note to an issue")):
        p = sub.add_parser(verb, help=text)
        p.add_argument("id", type=int)
        if verb in ("claim", "reassign"):
            p.add_argument("--owner", required=True)
        if verb == "fixed":
            p.add_argument("--sha", help="the commit that fixes it")
        if verb == "note":
            p.add_argument("text")
        if verb == "show":
            p.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if not args.verb:
        parser.print_usage()
        return 2
    project = config.require_project()
    if args.verb == "file":
        issue_id = file_issue(project, args.key, args.title, detail=args.detail, owner=args.owner)
        print("issue %d: %s" % (issue_id, args.title))
        return 0
    if args.verb == "list":
        rows = issues(project, include_resolved=args.all, owner=args.owner)
        if args.json:
            print(json.dumps(rows, indent=2, sort_keys=True))
        elif not rows:
            print("no issues" if args.all else "no unresolved issues")
        else:
            print("%4s  %-8s %-12s %8s  %s" % ("id", "status", "owner", "age", "key: title"))
            for r in rows:
                print("%4d  %-8s %-12s %8s  %s: %s" % (r["id"], r["status"], r["owner"] or "-",
                                                      _age_hours(r), r["key"], r["title"]))
        return 0
    if args.verb == "show":
        issue = get_issue(project, args.id)
        if issue is None:
            raise FleetError("no issue %s. `fleet issues list --all` shows every row." % args.id)
        print(json.dumps(issue, indent=2, sort_keys=True) if args.json else _show(issue))
        return 0
    if args.verb == "claim":
        issue = set_issue(project, args.id, status="claimed", owner=args.owner,
                          note="claimed by %s" % args.owner)
    elif args.verb == "fixed":
        issue = set_issue(project, args.id, status="fixed",
                          note="marked fixed" + (" by commit %s" % args.sha if args.sha else ""))
    elif args.verb == "resolve":
        issue = set_issue(project, args.id, status="resolved", note="resolved by hand")
    elif args.verb == "reassign":
        issue = set_issue(project, args.id, owner=args.owner, note="reassigned to %s" % args.owner)
    else:
        issue = add_note(project, args.id, args.text)
    print("issue %d  [%s]  owner %s" % (issue["id"], issue["status"], issue["owner"] or "-"))
    return 0
