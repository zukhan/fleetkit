"""The continuous watch: run the project's test command on the protected branch when it moves.

A red run files one issue and, when an earlier green run exists, bisects over first-parent
commits to name the landing that broke it. A green run resolves the issues it covers.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import time
from pathlib import Path
from typing import Optional

from . import FleetError, config, gitcmd, land, ledger, state

KEY_PREFIX = "watch:"
DETAIL_LINES = 40
DEFAULT_LOOP_MINUTES = 5
_FAIL_LINE = re.compile(r"\b(FAILED|FAIL|ERROR|Error|error|failed|not ok|panicked|Traceback)\b")
_FIRST_BAD = re.compile(r"^([0-9a-f]{40,64}) is the first bad commit", re.M)


def _protected(project) -> str:
    return str(project.cfg.get("project.protected_branch", "main"))


def _tree(project, sha: str) -> Path:
    """The dedicated watch worktree, detached at ``sha``. Created once and reused."""
    primary = project.primary
    path = state.path(project, "land", "watch-tree")
    if (path / ".git").exists():
        gitcmd.run(["bisect", "reset"], path)  # in case an earlier bisect was cut short
        if gitcmd.ok(["checkout", "--detach", "--force", "--quiet", sha], path):
            return path
    gitcmd.run(["worktree", "remove", "--force", str(path)], primary)
    shutil.rmtree(str(path), ignore_errors=True)
    gitcmd.run(["worktree", "prune"], primary)
    gitcmd.git(["worktree", "add", "--detach", "--quiet", str(path), sha], primary)
    return path


def _title(log_text: str, timed_out: bool, minutes: float) -> str:
    if timed_out:
        return "tests timed out after %g minutes" % minutes
    for line in log_text.splitlines()[1:]:  # the first line is the command itself
        if _FAIL_LINE.search(line):
            return line.strip()[:160]
    return "tests failed"


def _bisect(project, tree: Path, test: str, bad: str, run_id: int) -> Optional[str]:
    """The first bad first-parent commit between the last green run and ``bad``, or None."""
    good = next((r["sha"] for r in ledger.runs(project, kind="watch", status="green", limit=1)), None)
    if not good or good == bad or not gitcmd.ok(["merge-base", "--is-ancestor", good, bad], tree):
        return None
    minutes = float(project.cfg.get("watch.timeout_minutes", 60))
    budget = float(project.cfg.get("watch.bisect_timeout_minutes", 4 * minutes)) * 60
    log = state.path(project, "land", "logs", "watch-%d-bisect.log" % run_id)
    try:
        if not gitcmd.ok(["bisect", "start", "--first-parent", bad, good], tree):
            return None
        land.run_logged("git bisect run sh -c %r" % test, tree, log, budget,
                        argv=["git", "bisect", "run", "sh", "-c", test])
    finally:
        gitcmd.run(["bisect", "reset"], tree)
        gitcmd.run(["checkout", "--detach", "--force", "--quiet", bad], tree)
    try:
        found = _FIRST_BAD.search(log.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return None
    return found.group(1) if found else None


def _landing_of(project, sha: str) -> Optional[dict]:
    return next((row for row in ledger.landings(project, 200) if row["merged_sha"] == sha), None)


def run(project, force: bool = False) -> int:
    """One watch pass. Returns 0 when green or skipped, 1 when red."""
    test = str(project.cfg.get("watch.test", "") or "").strip()
    if not test:
        raise FleetError("watch.test is empty. Set the test command in fleet.toml, for example:\n"
                         "[watch]\ntest = \"pytest -q\"")
    if project.common_dir is None:
        raise FleetError("the watch needs a git repository.")
    primary, branch = project.primary, _protected(project)
    sha = gitcmd.git(["rev-parse", "refs/heads/" + branch], primary)
    last = ledger.latest_run(project, "watch")
    if last and not force:
        if last["sha"] == sha:
            print("skipped: %s has not moved since watch run %s (%s)." % (branch, last["id"], last["status"]))
            return 0
        gap = float(project.cfg.get("watch.min_gap_minutes", 60)) * 60
        since = state.now() - float(last.get("ended_at") or last["started_at"])
        if since < gap:
            print("skipped: the last watch run ended %d minutes ago and watch.min_gap_minutes is %g. "
                  "Use --force to run now." % (since // 60, gap / 60))
            return 0
    try:
        with state.lock(project, "watch", timeout=0):
            return _run_locked(project, test, branch, sha)
    except state.LockTimeout:
        print("skipped: another watch run is in progress.")
        return 0


def _run_locked(project, test: str, branch: str, sha: str) -> int:
    minutes = float(project.cfg.get("watch.timeout_minutes", 60))
    tree = _tree(project, sha)
    running = state.path(project, "land", "logs", "watch-running.log")
    if running.exists():
        running.unlink()
    print("watch: running `%s` on %s at %s" % (test, branch, sha[:10]))
    started = state.now()
    rc, timed_out, _ = land.run_logged(test, tree, running, minutes * 60,
                                       env={"FLEETKIT_HEAD": sha, "FLEETKIT_BRANCH": branch})
    status = "green" if rc == 0 else "red"
    run_id = ledger.record_run(project, "watch", sha, status, branch=branch, started_at=started,
                               ended_at=state.now(),
                               detail={"exit": rc, "test": test, "timed_out": timed_out})
    log = running.with_name("watch-%d.log" % run_id)
    os.replace(str(running), str(log))
    ledger.set_run(project, run_id, log_path=log)
    took = state.now() - started
    if status == "green":
        covered = ledger.issues(project, key_prefix=KEY_PREFIX)
        for issue in covered:
            ledger.set_issue(project, issue["id"], status="resolved",
                             note="resolved: watch run %d was green on %s" % (run_id, sha[:10]))
        print("watch run %d: green on %s in %.0fs%s" % (
            run_id, sha[:10], took, ", %d issue(s) resolved" % len(covered) if covered else ""))
        return 0
    text = land.tail(log, 400)
    issue_id = ledger.file_issue(project, KEY_PREFIX + branch, _title(text, timed_out, minutes),
                                 detail="\n".join(text.splitlines()[-DETAIL_LINES:]), run_id=run_id)
    print("watch run %d: RED on %s in %.0fs. Issue %d, log: %s" % (run_id, sha[:10], took, issue_id, log))
    issue = ledger.get_issue(project, issue_id) or {}
    if project.cfg.get("watch.bisect", True) and not timed_out and not issue.get("sha"):
        blamed = _bisect(project, tree, test, sha, run_id)
        if blamed:
            subject = gitcmd.run(["log", "-1", "--format=%s", blamed], tree)[1].strip()
            landing = _landing_of(project, blamed)
            where = " (landed from %s by %s)" % (landing["branch"], landing["by"] or "unknown") \
                if landing else ""
            ledger.set_issue(project, issue_id, sha=blamed,
                             note="bisect blames %s %s%s" % (blamed[:10], subject, where))
            print("bisect blames %s %s%s" % (blamed[:10], subject, where))
    return 1


def loop(project, interval_minutes: float, max_passes: Optional[int] = None, sleep=time.sleep) -> int:
    """Call ``run`` forever, sleeping between passes. Ctrl-C ends it cleanly."""
    passes = 0
    try:
        while max_passes is None or passes < max_passes:
            passes += 1
            try:
                project = config.find_project(project.primary) or project  # pick up config changes
                run(project)
            except FleetError as exc:
                print("watch: %s" % exc)
            if max_passes is None or passes < max_passes:
                sleep(interval_minutes * 60)
    except KeyboardInterrupt:
        print("watch: stopped.")
    return 0


def cli(cmd: str, argv: list) -> int:
    parser = argparse.ArgumentParser(
        prog="fleet " + cmd, description="Run the tests on the protected branch when it moves.")
    sub = parser.add_subparsers(dest="verb")
    p = sub.add_parser("run", help="one pass: run watch.test if the branch moved and the gap elapsed")
    p.add_argument("--force", action="store_true", help="run even if nothing moved or the gap has not elapsed")
    p = sub.add_parser("status", help="the last five watch runs")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("loop", help="run forever with sleeps, for a spare terminal or a service")
    p.add_argument("--interval", type=float, default=DEFAULT_LOOP_MINUTES, metavar="MINUTES",
                   help="minutes between passes (default %d)" % DEFAULT_LOOP_MINUTES)
    args = parser.parse_args(argv)
    if not args.verb:
        parser.print_usage()
        return 2
    project = config.require_project()
    if args.verb == "run":
        return run(project, force=args.force)
    if args.verb == "loop":
        if not str(project.cfg.get("watch.test", "") or "").strip():
            raise FleetError("watch.test is empty. Set the test command in fleet.toml first.")
        return loop(project, max(args.interval, 0.1))
    rows = ledger.runs(project, kind="watch", limit=5)
    if args.json:
        print(json.dumps(rows, indent=2, sort_keys=True))
    elif not rows:
        print("no watch runs yet. Start one with: fleet watch run")
    for r in [] if args.json else rows:
        took = float(r.get("ended_at") or r["started_at"]) - float(r["started_at"])
        print("run %-4d %-5s %s  %s  %4.0fs  %s" % (r["id"], r["status"], str(r["sha"])[:10],
                                                   state.stamp(r.get("ended_at")), took,
                                                   r.get("log_path") or ""))
    return 0
