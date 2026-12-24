"""The ledger files (queue, decisions, for-human): lint, prune, and the memory index check.

Row formats, one row per line:

    queue.md      - [ ] <slug>: <what> (lane: <name or ->, tier: <1|2|3>)      "- [x]" when done
    decisions.md  - <YYYY-MM-DD> <who>: <decision>. Why: <reason>
    for-human.md  - [ ] <YYYY-MM-DD> <from>: <what is needed>. Recommendation: <text>   "- [x]" when answered

Two directories, on purpose. ``ledger_dir`` is under the PRIMARY clone: what
has landed, which is what the sweep reads. ``edit_dir`` is under the checkout
the command runs in (``project.root``): in a worktree project the ledger files
are tracked, so ``fleet lint`` and ``fleet prune`` work on the checkout in
front of them and the result lands like any other change.
"""
from __future__ import annotations

import argparse
import datetime
import importlib
import json
import re
from pathlib import Path
from typing import List, Optional

from . import gitcmd, hookio, session, state

FILES = {"queue": "queue.md", "decisions": "decisions.md", "for_human": "for-human.md"}
# Modules whose runtime state `fleet prune` expires: each may expose prune(project) -> list[str].
PRUNERS = ("ctx", "agentcap", "claims", "inbox", "ledger", "second")

_DATE = r"(?P<date>\d{4}-\d{2}-\d{2})"
_PATTERNS = {
    "queue": re.compile(r"^- \[(?P<mark>[ xX])\] (?P<slug>[A-Za-z0-9][A-Za-z0-9._-]*): (?P<what>.+) "
                        r"\(lane: (?P<lane>[^,()]+), tier: (?P<tier>[123])\)$"),
    "decisions": re.compile(r"^- " + _DATE + r" (?P<who>[^:]+): (?P<decision>.+) Why: (?P<reason>.+)$"),
    "for_human": re.compile(r"^- \[(?P<mark>[ xX])\] " + _DATE + r" (?P<who>[^:]+): (?P<what>.+) "
                            r"Recommendation: (?P<recommendation>.+)$"),
}
_FORMATS = {
    "queue": "- [ ] <slug>: <what> (lane: <name or ->, tier: <1|2|3>)",
    "decisions": "- <YYYY-MM-DD> <who>: <decision>. Why: <reason>",
    "for_human": "- [ ] <YYYY-MM-DD> <from>: <what is needed>. Recommendation: <text>",
}


def ledger_dir(project) -> Path:
    """Where the LANDED ledger files live: ``<primary>/<ledgers.dir>``. For reads (the sweep)."""
    return Path(project.primary) / project.cfg.get("ledgers.dir", "fleet")


def edit_dir(project) -> Path:
    """Where this checkout's ledger files live: ``<root>/<ledgers.dir>``. For lint and for writes."""
    return Path(project.root) / project.cfg.get("ledgers.dir", "fleet")


def _read(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _rows(text: str) -> list:
    """(line number, line) for each line that should be a row: not blank, a heading or a comment."""
    out, in_comment = [], False
    for no, raw in enumerate(text.splitlines(), 1):
        line = raw.rstrip()
        if in_comment:
            in_comment = "-->" not in line
            continue
        if line.lstrip().startswith("<!--"):
            in_comment = "-->" not in line
            continue
        if not line.strip() or line.startswith("#"):
            continue
        out.append((no, line))
    return out


def parse_row(kind: str, line: str) -> Optional[dict]:
    """The fields of one row, with ``done`` for checkbox rows. None when it does not parse."""
    m = _PATTERNS[kind].match(line.rstrip())
    if not m:
        return None
    row = m.groupdict()
    if "date" in row:
        try:
            row["date"] = datetime.datetime.strptime(row["date"], "%Y-%m-%d").date()
        except ValueError:
            return None
    if "mark" in row:
        row["done"] = row.pop("mark") != " "
    return row


def _is_done(line: str) -> bool:
    return line[:5].lower() == "- [x]"


def open_rows(project) -> dict:
    """Open rows as landed in the primary clone: ``{"queue": [text], "for_human": [text]}``."""
    out = {"queue": [], "for_human": []}
    for kind in out:
        text = _read(ledger_dir(project) / FILES[kind])
        if text:
            out[kind] = [line[6:].strip() for _, line in _rows(text) if line.startswith("- [ ] ")]
    return out


# ---- lint ---------------------------------------------------------------------------------

def lint(project) -> List[dict]:
    """Problems in this checkout's ledger files: ``[{file, line, problem}]``."""
    cfg = project.cfg
    max_line, max_bytes = cfg.get("ledgers.max_line", 400), cfg.get("ledgers.max_bytes", 60000)
    problems: List[dict] = []
    for kind, name in FILES.items():
        text = _read(edit_dir(project) / name)
        if text is None:
            continue
        size = len(text.encode("utf-8"))
        if size > max_bytes:
            problems.append({"file": name, "line": None, "problem":
                             "%d bytes, over the %d limit: run `fleet prune`" % (size, max_bytes)})
        slugs: dict = {}
        for no, line in _rows(text):
            if len(line) > max_line:
                problems.append({"file": name, "line": no, "problem":
                                 "%d characters, over the %d limit" % (len(line), max_line)})
            row = parse_row(kind, line)
            if row is None:
                problems.append({"file": name, "line": no,
                                 "problem": "not a row; expected: " + _FORMATS[kind]})
            elif kind == "queue":
                if row["slug"] in slugs:
                    problems.append({"file": name, "line": no, "problem": "duplicate slug '%s' "
                                     "(first on line %d)" % (row["slug"], slugs[row["slug"]])})
                slugs.setdefault(row["slug"], no)
    return problems


def index_problems(path, cfg) -> List[dict]:
    """Problems in a memory index file: too many lines, or lines that are too long."""
    text = _read(Path(path))
    if text is None:
        return [{"file": str(path), "line": None, "problem": "cannot read the file"}]
    max_lines = cfg.get("memory.index_max_lines", 150)
    max_chars = cfg.get("memory.index_max_line_chars", 200)
    name, lines = Path(path).name, text.splitlines()
    problems = []
    if len(lines) > max_lines:
        problems.append({"file": name, "line": None,
                         "problem": "%d lines, over the %d limit" % (len(lines), max_lines)})
    for no, line in enumerate(lines, 1):
        if len(line) > max_chars:
            problems.append({"file": name, "line": no, "problem":
                             "%d characters, over the %d limit" % (len(line), max_chars)})
    return problems


# ---- prune --------------------------------------------------------------------------------

def _dirties_primary(project) -> bool:
    """True when editing the ledger files here would leave the primary clone dirty."""
    if project.common_dir is None or Path(project.root) != Path(project.primary):
        return False
    if not project.cfg.get("project.worktrees", True):
        return False
    return any(gitcmd.is_tracked(project.root, str(edit_dir(project) / n)) for n in FILES.values())


def archive_rows(project, dry_run: bool = False, today: Optional[datetime.date] = None) -> dict:
    """Move done queue rows, answered for-human rows and old decisions to ``archive/``.

    Returns how many rows moved per file. Finished rows go to the current
    month's archive file; a decision goes to the file for its own month.
    """
    today = today or datetime.date.today()
    cutoff = today - datetime.timedelta(days=project.cfg.get("ledgers.decisions_keep_days", 30))
    base = edit_dir(project)
    moved = {}
    for kind, name in FILES.items():
        moved[kind] = 0
        text = _read(base / name)
        if text is None:
            continue
        row_lines = dict(_rows(text))
        keep, out = [], {}  # out: archive month -> rows
        for no, raw in enumerate(text.splitlines(), 1):
            line, month = row_lines.get(no), None
            if line is not None and kind == "decisions":
                row = parse_row(kind, line)
                if row is not None and row["date"] < cutoff:
                    month = row["date"].strftime("%Y-%m")
            elif line is not None and _is_done(line):
                month = today.strftime("%Y-%m")
            if month is None:
                keep.append(raw)
            else:
                out.setdefault(month, []).append(line)
        moved[kind] = sum(len(rows) for rows in out.values())
        if dry_run or not moved[kind]:
            continue
        stem = name[:-len(".md")]
        (base / "archive").mkdir(parents=True, exist_ok=True)
        for month, rows in sorted(out.items()):  # append to the archive first: never lose a row
            with open(str(base / "archive" / ("%s-%s.md" % (stem, month))), "a", encoding="utf-8") as fh:
                fh.write("".join(r + "\n" for r in rows))
        state.write_text(base / name, "".join(k + "\n" for k in keep))
    return moved


def prune_state(project) -> dict:
    """Call ``prune(project)`` in every module that has one. ``{"removed": {...}, "errors": [...]}``."""
    removed, errors = {}, []
    for name in PRUNERS:
        try:
            module = importlib.import_module("fleetkit." + name)
        except ImportError:
            continue  # that subsystem is not installed
        func = getattr(module, "prune", None)
        if func is None:
            continue
        try:
            removed[name] = [str(x) for x in (func(project) or [])]
        except Exception as exc:  # one failing module must not stop the others
            errors.append("%s: %s" % (name, exc))
    try:
        count = session.prune(project)
        removed["session"] = ["%d session record(s)" % count] if count else []
    except Exception as exc:
        errors.append("session: %s" % exc)
    return {"removed": removed, "errors": errors}


def prune(project, dry_run: bool = False, today: Optional[datetime.date] = None) -> dict:
    """Everything ``fleet prune`` does. ``{"archived", "skipped", "removed", "errors"}``."""
    skipped = _dirties_primary(project)
    archived = archive_rows(project, dry_run=dry_run or skipped, today=today)
    result = {"archived": archived, "skipped": skipped, "removed": {}, "errors": []}
    if not dry_run:
        result.update(prune_state(project))
    return result


# ---- hook and CLI -------------------------------------------------------------------------

def on_post_tool(ev):
    """PostToolUse: after MEMORY.md is written, say so when it is over the index limits."""
    if ev.tool_name not in ("Write", "Edit") or not ev.cfg.get("memory.enabled", True):
        return None
    target = ev.tool_input.get("file_path")
    if not target or Path(str(target)).name != "MEMORY.md":
        return None
    path = Path(str(target))
    if not path.is_absolute():
        path = ev.cwd / path
    if not path.is_file():
        return None
    problems = index_problems(path, ev.cfg)
    if not problems:
        return None
    lines = [p for p in problems if p["line"] is None]
    longs = len(problems) - len(lines)
    what = [lines[0]["problem"]] if lines else []
    if longs:
        what.append("%d line(s) over %d characters" % (longs, ev.cfg.get("memory.index_max_line_chars", 200)))
    return hookio.Result(context=[
        "fleetkit: MEMORY.md is over the index limit (%s). It is loaded into every session, so it "
        "should point to notes, not hold them: move detail into a note file and keep one short "
        "line per note." % "; ".join(what)])


def _show(problem: dict) -> str:
    where = problem["file"] + (":%d" % problem["line"] if problem["line"] else "")
    return "%s: %s" % (where, problem["problem"])


def _cli_lint(project, args) -> int:
    problems = lint(project)
    if args.memory_index:
        problems += index_problems(args.memory_index, project.cfg)
    if args.json:
        print(json.dumps({"dir": str(edit_dir(project)), "problems": problems}, indent=2))
    elif problems:
        print("\n".join(_show(p) for p in problems))
        print("%d problem(s) in %s" % (len(problems), edit_dir(project)))
    else:
        found = [n for n in FILES.values() if (edit_dir(project) / n).is_file()]
        print("ok: %d ledger file(s) checked in %s" % (len(found), edit_dir(project)))
    return 1 if problems else 0


def _cli_prune(project, args) -> int:
    result = prune(project, dry_run=args.dry_run)
    if args.json:
        print(json.dumps(result, indent=2))
        return 1 if result["errors"] else 0
    verb = "would archive" if (args.dry_run or result["skipped"]) else "archived"
    for kind, count in result["archived"].items():
        if count:
            print("%s %d row(s) from %s" % (verb, count, FILES[kind]))
    if not any(result["archived"].values()):
        print("ledger files: nothing to archive")
    elif result["skipped"] and not args.dry_run:
        print("not archived: these are tracked files and this is the primary clone. "
              "Run `fleet prune` in a worktree (`fleet wt new <slug>`) and land the result.")
    if args.dry_run:
        print("runtime state: not touched in a dry run")
    for name, items in result["removed"].items():
        if items:
            print("%s: removed %d item(s)" % (name, len(items)))
            print("".join("  %s\n" % item for item in items[:10]), end="")
    for err in result["errors"]:
        print("prune failed in %s" % err)
    return 1 if result["errors"] else 0


def cli(cmd: str, argv: list) -> int:
    from . import config
    parser = argparse.ArgumentParser(prog="fleet " + cmd, description={
        "lint": "Check this checkout's queue, decisions and for-human files.",
        "prune": "Archive finished rows and old decisions, then delete expired runtime state.",
    }.get(cmd))
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    if cmd == "lint":
        parser.add_argument("--memory-index", metavar="PATH",
                            help="also check this memory index file (MEMORY.md) against the memory limits")
    else:
        parser.add_argument("--dry-run", action="store_true",
                            help="report what would be archived; change nothing")
    args = parser.parse_args(argv)
    project = config.require_project()
    return _cli_lint(project, args) if cmd == "lint" else _cli_prune(project, args)
