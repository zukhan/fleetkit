"""Guarded landing: check a branch, merge it in memory, run the preflights, then move the
protected branch. Also the reference-transaction hook and the optional push after landing.

The merge is built without touching any working tree (``git merge-tree --write-tree`` and
``git commit-tree``). Preflights run in a throwaway worktree of the merged commit.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path
from typing import List, Optional, Tuple

from . import FleetError, config, gitcmd, ledger, session, state

MIN_GIT = "2.38"            # first git with `merge-tree --write-tree`
TAIL_LINES = 30
MIN_REASON = 8              # shortest override reason accepted
MARKER = "# fleetkit-managed reference-transaction hook"
CHAINED = "reference-transaction.fleetkit-chained"
PUSH_LOG_MAX = 256 * 1024
PUSH_TIMEOUT = 120          # seconds `land integrate` and `land status --push` wait for a push
PUSH_GRACE = 120            # a background push with no result after this long has failed
RETRY = "fleet land status --push"
_LABELS = {"ok": "ok", "warned": "warning", "refused": "REFUSED", "overridden": "override",
           "skipped": "skipped"}

HOOK = """#!/bin/sh
%(marker)s. `fleet land uninstall` removes it.
# Only `fleet land integrate` moves refs/heads/%(branch)s. This guards against accidents.
# It is not a security boundary: any process can set FLEETKIT_LANDING=1.
updates=$(cat)
chained="$(dirname "$0")/%(chained)s"
if [ -x "$chained" ]; then
  printf '%%s\\n' "$updates" | "$chained" "$@" || exit $?
fi
[ "$1" = prepared ] || exit 0
[ "${FLEETKIT_LANDING:-}" = 1 ] && exit 0
case "$updates" in
  *" refs/heads/%(branch)s"*) ;;
  *) exit 0 ;;
esac
printf '%%s\\n' "$updates" | while read -r old new ref; do
  [ "$ref" = "refs/heads/%(branch)s" ] || continue
  # A new value of all zeros deletes the branch. This test comes before the no-change test
  # because git gives a forced delete an all-zero old value as well.
  case "$new" in *[!0]*) ;; *)
    # Not a delete: git pack-refs and gc drop the loose copy of a branch they have just packed.
    # They hold no packed-refs lock by then; a real delete does.
    gd=$(git rev-parse --git-common-dir)
    [ ! -e "$gd/packed-refs.lock" ] &&
      grep -F -x -q "$old refs/heads/%(branch)s" "$gd/packed-refs" 2>/dev/null && continue
    exit 1 ;;
  esac
  [ "$old" = "$new" ] && continue
  cur=$(git rev-parse --verify --quiet "refs/heads/%(branch)s") || continue
  [ "$cur" = "$new" ] && continue  # git pack-refs and gc rewrite the value the branch has
  exit 1
done || {
  echo "fleetkit: refs/heads/%(branch)s is protected. Land with: fleet land integrate <branch>" >&2
  echo "fleetkit: to move it by hand on purpose, set FLEETKIT_LANDING=1 for that one command." >&2
  exit 1
}
exit 0
"""


# ------------------------------------------------------- running commands

def _kill(proc) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (AttributeError, OSError):
        with contextlib.suppress(OSError):
            proc.kill()
    with contextlib.suppress(Exception):
        proc.wait(timeout=10)


def run_logged(command: str, cwd, log_path, timeout: Optional[float], env: Optional[dict] = None,
               argv: Optional[list] = None) -> Tuple[int, bool, int]:
    """Run ``sh -c <command>`` with its output appended to ``log_path``.

    Returns (exit code, timed out, log offset where this command's output starts).
    The command gets its own process group, which is killed on a timeout or Ctrl-C.
    """
    full_env = dict(os.environ)
    full_env.update(env or {})
    with open(str(log_path), "ab") as fh:
        fh.write(("$ %s\n" % command).encode("utf-8"))
        fh.flush()
        offset = fh.tell()
        try:
            proc = subprocess.Popen(argv or ["sh", "-c", command], cwd=str(cwd), env=full_env,
                                    stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT,
                                    start_new_session=True)
        except OSError as exc:
            fh.write(("could not start: %s\n" % exc).encode("utf-8"))
            return 127, False, offset
        try:
            return proc.wait(timeout=timeout), False, offset
        except subprocess.TimeoutExpired:
            _kill(proc)
            return 124, True, offset
        except BaseException:
            _kill(proc)
            raise


def tail(log_path, lines: int = TAIL_LINES, offset: int = 0) -> str:
    """The last ``lines`` lines of a log, reading no further back than ``offset``."""
    try:
        with open(str(log_path), "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(offset, fh.tell() - 128 * 1024))
            data = fh.read()
    except OSError:
        return ""
    return "\n".join(data.decode("utf-8", "replace").splitlines()[-lines:])


# ------------------------------------------------------------- the checks

class Report:
    """The result of every check for one branch, printed as it is built."""

    def __init__(self, branch: str, protected: str, quiet: bool = False):
        self.branch, self.protected, self.quiet = branch, protected, quiet
        self.checks: List[dict] = []
        self.base = self.head = self.tree = self.merged = None  # type: Optional[str]
        self.nothing = False
        self.log: Optional[Path] = None

    def add(self, name: str, status: str, detail: str, output: str = "") -> None:
        self.checks.append({"name": name, "status": status, "detail": detail})
        if not self.quiet:
            print("%-8s %s: %s" % (_LABELS[status], name, detail))
            if output:
                print("\n".join("    " + line for line in output.splitlines()))

    @property
    def refusals(self) -> List[dict]:
        return [c for c in self.checks if c["status"] == "refused"]


def _protected(project) -> str:
    return str(project.cfg.get("project.protected_branch", "main"))


def _primary_problem(project) -> Optional[str]:
    primary, protected = project.primary, _protected(project)
    current = gitcmd.current_branch(primary)
    if current != protected:
        return "the primary clone %s is on %s, not %s. Check out %s there first." % (
            primary, current or "a detached HEAD", protected, protected)
    if not gitcmd.is_clean(primary):
        return ("the primary clone %s has uncommitted changes to tracked files. Commit them on a "
                "branch or discard them first." % primary)
    return None


def _merge_tree(primary, base: str, head: str) -> Tuple[str, List[str]]:
    """(tree, conflicted files) of merging ``head`` into ``base``, without touching a worktree."""
    rc, out, err = gitcmd.run(["merge-tree", "--write-tree", "--name-only", "--no-messages",
                               base, head], primary)
    lines = out.splitlines()
    if rc == 0 and lines:
        return lines[0].strip(), []
    if rc == 1 and lines:
        files: List[str] = []
        for line in lines[1:]:
            if line.strip() and line not in files:
                files.append(line)
        return lines[0].strip(), files
    raise FleetError("git could not build the merge in memory: %s. fleetkit needs git %s or newer "
                     "(`git merge-tree --write-tree`); this is %s."
                     % (err.strip() or "exit %d" % rc, MIN_GIT,
                        gitcmd.run(["--version"], primary)[1].strip() or "an unknown git"))


@contextlib.contextmanager
def _throwaway(project, sha: str):
    """A detached worktree of ``sha`` under the state dir, always removed afterwards."""
    path = state.path(project, "land", "tmp", "%s-%d" % (time.strftime("%Y%m%d-%H%M%S"), os.getpid()))
    gitcmd.git(["worktree", "add", "--detach", "--quiet", str(path), sha], project.primary)
    try:
        yield path
    finally:
        if not gitcmd.ok(["worktree", "remove", "--force", str(path)], project.primary):
            shutil.rmtree(str(path), ignore_errors=True)
            gitcmd.run(["worktree", "prune"], project.primary)


def _stop_the_line(project, rep: Report, override: bool) -> None:
    mode = str(project.cfg.get("land.stop_the_line", "warn")).lower()
    if mode == "off":
        return
    latest = ledger.latest_run(project, "watch")
    if not latest or latest.get("status") != "red":
        rep.add("stop-the-line", "ok", "the latest watch run is not red")
        return
    text = "the latest watch run on %s is red (run %s at %s). See `fleet issues list`." % (
        rep.protected, latest["id"], str(latest.get("sha"))[:10])
    if mode != "refuse":
        rep.add("stop-the-line", "warned", text)
    else:
        rep.add("stop-the-line", "overridden" if override else "refused",
                text + " Landing is refused until a watch run is green.")


def _run_commands(project, rep: Report, commands: List[Tuple[str, str]], override: bool, kind: str) -> None:
    timeout = float(project.cfg.get("land.preflight_timeout", 600))
    rep.log = state.path(project, "land", "logs", "%s-%s-%s.log" % (
        kind, time.strftime("%Y%m%d-%H%M%S"), state.safe_name(rep.branch)))
    env = {"FLEETKIT_BASE": rep.base or "", "FLEETKIT_HEAD": rep.merged or "",
           "FLEETKIT_BRANCH": rep.branch}
    started, failed = state.now(), False
    with _throwaway(project, rep.merged or "") as tree:
        for name, command in commands:
            t0 = time.time()
            rc, timed_out, offset = run_logged(command, tree, rep.log, timeout, env=env)
            if rc == 0:
                rep.add(name, "ok", "%s (%.1fs)" % (command, time.time() - t0))
                continue
            failed = True
            why = "timed out after %ds" % timeout if timed_out else "exit %d" % rc
            rep.add(name, "overridden" if override else "refused",
                    "%s: %s. Log: %s" % (command, why, rep.log), tail(rep.log, TAIL_LINES, offset))
    ledger.record_run(project, kind, rep.merged or "", "red" if failed else "green",
                      branch=rep.branch, started_at=started, ended_at=state.now(),
                      log_path=rep.log, detail={"checks": rep.checks})


def evaluate(project, branch: str, override: bool = False, kind: str = "preflight",
             quiet: bool = False) -> Report:
    """Run every check for ``branch`` and return the report. Nothing is landed."""
    primary, protected = project.primary, _protected(project)
    rep = Report(branch, protected, quiet)
    if project.common_dir is None:
        raise FleetError("landing needs a git repository.")
    if not gitcmd.branch_exists(primary, protected):
        raise FleetError("the protected branch %s does not exist. Set project.protected_branch "
                         "in fleet.toml." % protected)
    if branch == protected:
        rep.add("branch", "refused", "%s is the protected branch itself" % branch)
        return rep
    if not gitcmd.branch_exists(primary, branch):
        rep.add("branch", "refused", "no local branch named %s" % branch)
        return rep
    rep.base = gitcmd.git(["rev-parse", "refs/heads/" + protected], primary)
    rep.head = gitcmd.git(["rev-parse", "refs/heads/" + branch], primary)
    if gitcmd.ok(["merge-base", "--is-ancestor", rep.head, rep.base], primary):
        rep.nothing = True
        return rep
    rep.add("branch", "ok", "%s is at %s" % (branch, rep.head[:10]))
    problem = _primary_problem(project)
    rep.add("primary", "refused" if problem else "ok",
            problem or "the primary clone is on %s and clean" % protected)
    if gitcmd.ok(["merge-base", "--is-ancestor", rep.base, rep.head], primary):
        rep.merged = rep.head
        rep.tree = gitcmd.git(["rev-parse", rep.head + "^{tree}"], primary)
        rep.add("merge", "ok", "fast-forward to %s, no merge commit" % rep.head[:10])
    else:
        tree, conflicts = _merge_tree(primary, rep.base, rep.head)
        if conflicts:
            rep.add("merge", "refused", "conflicts with %s in: %s. Merge %s into %s, resolve, "
                    "commit, and run again." % (protected, ", ".join(conflicts), protected, branch))
        else:
            rep.tree = tree
            rep.merged = gitcmd.git(["commit-tree", tree, "-p", rep.base, "-p", rep.head,
                                     "-m", "Merge %s" % branch], primary)
            rep.add("merge", "ok", "conflict-free, merge commit %s" % rep.merged[:10])
    _stop_the_line(project, rep, override)
    if rep.merged is None:
        return rep
    for wt in gitcmd.worktrees(primary):
        if wt.get("branch") == branch and not gitcmd.is_clean(wt["path"]):
            rep.add("worktree", "warned", "%s has uncommitted changes. They are not part of "
                    "this landing." % wt["path"])
    commands: List[Tuple[str, str]] = []
    scan = str(project.cfg.get("land.secret_scan", "") or "").strip()
    if scan:
        scan = scan.replace("{range}", "%s..%s" % (rep.base, rep.merged))
        commands.append(("secret-scan", scan.replace("{base}", rep.base).replace("{head}", rep.merged)))
    else:
        rep.add("secret-scan", "skipped", "land.secret_scan is empty")
    commands += [("preflight", str(c)) for c in project.cfg.get("land.preflight", []) or []
                 if str(c).strip()]
    if commands:
        _run_commands(project, rep, commands, override, kind)
    return rep


# ---------------------------------------------------------------- landing

def integrate(project, branch: str, override: Optional[Tuple[str, str]] = None,
              push_after: bool = True) -> int:
    """Run the checks and, when none refuses, move the protected branch. Returns the exit code."""
    primary, protected = project.primary, _protected(project)
    with state.lock(project, "land", timeout=float(project.cfg.get("land.lock_timeout", 1800))):
        rep = evaluate(project, branch, override=override is not None, kind="landing")
        if rep.nothing:
            print("nothing to land: %s is already merged into %s." % (branch, protected))
            return 0
        if rep.refusals or rep.merged is None:
            print("%d refusal(s). Nothing was landed." % len(rep.refusals))
            return 1
        now = gitcmd.git(["rev-parse", "refs/heads/" + protected], primary)
        if now != rep.base:
            raise FleetError("%s moved while the checks ran (from %s to %s). Nothing was landed. "
                             "Run the command again." % (protected, rep.base[:10], now[:10]))
        problem = _primary_problem(project)
        if problem:
            raise FleetError(problem + " Nothing was landed.")
        ledger.check_writable(project)  # an unusable ledger refuses here, before anything moves
        rc, _, err = gitcmd.run(["merge", "--ff-only", "--quiet", rep.merged], primary,
                                env=dict(os.environ, FLEETKIT_LANDING="1"))
        if rc != 0:
            raise FleetError("git merge --ff-only failed, nothing was landed: %s" % err.strip())
        by = override[1] if override else (session.current_id(None, project)
                                           or os.environ.get("USER") or "")
        try:
            ledger.record_landing(project, branch, rep.tree or "", rep.base, rep.merged, by=by,
                                  override_reason=override[0] if override else None,
                                  checks=rep.checks)
        except FleetError as exc:  # the branch has landed; say so instead of reporting a failure
            print("warning: the audit row for this landing could not be written: %s" % exc)
    print("landed %s on %s as %s%s" % (branch, protected, rep.merged,
                                      " (override by %s)" % override[1] if override else ""))
    print("tidy up with: fleet wt done %s" % branch)
    if project.cfg.get("land.auto_push", False):
        if not push_after:  # remember the sha so the Stop hook does not push it either
            state.write_json(state.path(project, "land", "pushed.json"),
                             {"sha": rep.merged, "at": state.now(), "result": "skipped"})
            return 0
        try:  # a push problem never fails or undoes the landing
            record = push(project, wait=True, retry=True) or {}
        except (FleetError, OSError) as exc:
            record = {"result": "failed", "error": str(exc)}
        remote = str(project.cfg.get("project.remote", "origin"))
        if record.get("result") == "failed":
            print("the landing is local only: the push to %s failed (%s). Retry with: %s"
                  % (remote, record.get("error"), RETRY))
        else:
            print({"ok": "pushed %s to %s" % (protected, remote),
                   "dryrun": "dry run: the push to %s was recorded, not run" % remote}.get(
                       record.get("result"), "not pushed: there is no remote named %s" % remote))
    return 0


def _refs(project) -> Tuple[Optional[str], Optional[str]]:
    """(protected branch sha, remote-tracking sha) in one git call."""
    protected, remote = _protected(project), str(project.cfg.get("project.remote", "origin"))
    names = ["refs/heads/" + protected, "refs/remotes/%s/%s" % (remote, protected)]
    rc, out, _ = gitcmd.run(["for-each-ref", "--format=%(refname) %(objectname)"] + names,
                            project.primary)
    found = dict(line.split(" ", 1) for line in out.splitlines() if " " in line) if rc == 0 else {}
    return found.get(names[0]), found.get(names[1])


def _last_error(log, offset: int) -> str:
    lines = [ln.strip() for ln in tail(log, TAIL_LINES, offset).splitlines() if ln.strip()]
    marked = [ln for ln in lines if ln.startswith(("fatal:", "error:", "!"))]
    return (marked or lines or ["no output, see %s" % log])[-1]


def push(project, wait: bool = False, retry: bool = False) -> Optional[dict]:
    """Push the protected branch if it is ahead of the remote. A plain push, never forced.

    One attempt per commit unless ``retry``. With ``wait`` the push runs to its end; without, it
    starts in the background and ``push_state`` works the result out later. The result goes to
    ``<state>/land/pushed.json`` as ``result``: ok, failed (with ``error``), started, dryrun or
    skipped. Returns that record, or None when there was nothing to push or nowhere to push to.
    """
    local, remote_sha = _refs(project)
    if not local or local == remote_sha:
        return None
    marker = state.path(project, "land", "pushed.json")
    last = state.read_json(marker, None) or {}
    if last.get("sha") == local and not retry and (last.get("result") != "dryrun" or state.dryrun()):
        return None  # a record left by a dry run does not hold back the real push
    primary, remote = project.primary, str(project.cfg.get("project.remote", "origin"))
    command = ["git", "push", remote, _protected(project)]
    record = {"sha": local, "at": state.now(), "command": command, "result": "started"}
    if state.dryrun():
        record["result"] = "dryrun"
        path = state.path(project, "land", "dryrun.json")
        state.write_json(path, ((state.read_json(path, None) or []) + [command])[-20:])
    elif remote_sha and not gitcmd.ok(["merge-base", "--is-ancestor", remote_sha, local], primary):
        record.update(result="failed", error="%s/%s has commits that the local branch lacks. Bring "
                      "them in first; fleetkit never forces a push." % (remote, _protected(project)))
    elif not remote_sha and not gitcmd.ok(["remote", "get-url", remote], primary):
        return None
    else:
        log = state.path(project, "land", "logs", "push.log")
        if log.exists() and log.stat().st_size > PUSH_LOG_MAX:
            log.write_bytes(b"")
        env = {"GIT_TERMINAL_PROMPT": "0"}  # fail instead of asking for a password
        if wait:
            rc, timed_out, offset = run_logged(" ".join(command), primary, log, PUSH_TIMEOUT,
                                               env=env, argv=command)
            if rc == 0:
                record["result"] = "ok"
            else:
                record.update(result="failed", error="timed out after %d seconds" % PUSH_TIMEOUT
                              if timed_out else _last_error(log, offset))
        else:
            with open(str(log), "ab") as fh:
                fh.write(("$ %s\n" % " ".join(command)).encode("utf-8"))
                fh.flush()
                record["log_offset"] = fh.tell()
                try:
                    subprocess.Popen(command, cwd=str(primary), env=dict(os.environ, **env),
                                     stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT,
                                     start_new_session=True)
                except OSError as exc:
                    record.update(result="failed", error=str(exc))
    state.write_json(marker, record)
    return record


def push_state(project) -> dict:
    """Whether the protected branch is on the remote, judged by the refs and not by a marker.

    ``state`` is pushed, no-remote, pushing, failed, dryrun, skipped or unpushed. ``ahead`` lists
    the commits the remote-tracking branch lacks.
    """
    local, remote_sha = _refs(project)
    primary, remote = project.primary, str(project.cfg.get("project.remote", "origin"))
    info = {"state": "pushed", "remote": "%s/%s" % (remote, _protected(project)), "sha": local,
            "ahead": [], "error": "", "at": None}
    if not local or local == remote_sha:
        return info
    if not remote_sha and not gitcmd.ok(["remote", "get-url", remote], primary):
        return dict(info, state="no-remote")
    rc, out, _ = gitcmd.run(["rev-list", "--max-count=1000", local]
                            + (["^" + remote_sha] if remote_sha else []), primary)
    info["ahead"] = out.split() if rc == 0 else []
    last = state.read_json(state.path(project, "land", "pushed.json"), None) or {}
    if last.get("sha") != local:
        return dict(info, state="unpushed")
    info.update(state=str(last.get("result") or "started"), error=str(last.get("error") or ""),
                at=last.get("at"))
    if info["state"] == "ok":       # recorded as pushed, yet the remote-tracking branch is behind
        info["state"] = "unpushed"
    elif info["state"] == "started" and state.now() - float(last.get("at") or 0) <= PUSH_GRACE:
        info["state"] = "pushing"
    elif info["state"] == "started":  # a background push that never moved the remote-tracking ref
        log = state.path(project, "land", "logs", "push.log")
        info.update(state="failed", error=_last_error(log, int(last.get("log_offset") or 0)))
    return info


def _push_line(info: dict, protected: str) -> str:
    if info["state"] == "pushed":
        return "push: %s is up to date" % info["remote"]
    if info["state"] == "no-remote":
        return "push: there is no remote for %s" % info["remote"]
    more = {"pushing": "A push started %d seconds ago." % (state.now() - float(info["at"] or 0)),
            "failed": "The last push FAILED: %s. Retry with: %s" % (info["error"], RETRY),
            "dryrun": "Dry run: the push was recorded, not run.",
            "skipped": "--no-push was given. Push with: %s" % RETRY}
    return "push: NOT PUSHED. %s is %d commit(s) ahead of %s. %s" % (
        protected, len(info["ahead"]), info["remote"],
        more.get(info["state"], "Push with: %s" % RETRY))


def on_stop(ev):
    """Stop hook: push the protected branch when it is ahead and ``land.auto_push`` is on."""
    if not ev.cfg.get("land.auto_push", False) or ev.is_subagent or ev.project.common_dir is None:
        return None
    push(ev.project)
    return None


# --------------------------------------------------------------- the hook

def _hook_path(project) -> Path:
    if project.common_dir is None:
        raise FleetError("the protected-branch hook needs a git repository.")
    hooks = project.common_dir / "hooks"
    rc, out, _ = gitcmd.run(["config", "--get", "core.hooksPath"], project.primary)
    custom = out.strip() if rc == 0 else ""
    if custom:
        custom_dir = Path(os.path.expanduser(custom))
        if not custom_dir.is_absolute():
            custom_dir = project.primary / custom_dir
        if os.path.realpath(str(custom_dir)) != os.path.realpath(str(hooks)):
            raise FleetError(
                "core.hooksPath is set to %s, so git ignores %s. fleetkit does not write into a "
                "hooks directory it did not set up. Either unset core.hooksPath, or save the "
                "output of `fleet land install --print` as reference-transaction in that "
                "directory yourself." % (custom, hooks))
    return hooks / "reference-transaction"


def hook_script(project) -> str:
    branch = _protected(project)
    if not re.match(r"^[A-Za-z0-9._/-]+$", branch):
        raise FleetError("the protected branch name %r has characters the hook cannot carry." % branch)
    return HOOK % {"marker": MARKER, "branch": branch, "chained": CHAINED}


def hook_state(project) -> str:
    """"installed", "outdated" (ours, other content), "foreign" (someone else's) or "missing"."""
    try:
        path = _hook_path(project)
        text = path.read_text(encoding="utf-8", errors="replace")
    except (OSError, FleetError):
        return "missing"
    if MARKER not in text:
        return "foreign"
    return "installed" if text == hook_script(project) and os.access(str(path), os.X_OK) else "outdated"


def install(project) -> str:
    path = _hook_path(project)
    script = hook_script(project)
    chained = path.with_name(CHAINED)
    current = hook_state(project)
    if current == "foreign":
        if chained.exists():
            raise FleetError("%s exists and so does %s. Remove one of them by hand first."
                             % (path, chained.name))
        os.replace(str(path), str(chained))
    state.write_text(path, script)
    os.chmod(str(path), 0o755)
    return "installed %s%s" % (path, " (your existing hook now runs first, as %s)" % chained.name
                               if chained.exists() else "")


def uninstall(project) -> str:
    path = _hook_path(project)
    if hook_state(project) not in ("installed", "outdated"):
        return "the fleetkit hook is not installed; nothing to remove"
    path.unlink()
    chained = path.with_name(CHAINED)
    if chained.exists():
        os.replace(str(chained), str(path))
        return "removed the fleetkit hook and restored your previous reference-transaction hook"
    return "removed %s" % path


def status(project) -> dict:
    info = push_state(project)
    rows = ledger.landings(project, 5)
    for row in rows:  # None when there is no remote to compare with
        row["pushed"] = None if info["state"] == "no-remote" else row["merged_sha"] not in info["ahead"]
    return {"protected_branch": _protected(project), "hook": hook_state(project),
            "stop_the_line": project.cfg.get("land.stop_the_line", "warn"),
            "landings": rows, "watch": ledger.latest_run(project, "watch"), "push": info}


# -------------------------------------------------------------------- CLI

def cli(cmd: str, argv: list) -> int:
    parser = argparse.ArgumentParser(
        prog="fleet " + cmd, description="Land a branch on the protected branch, with checks.")
    sub = parser.add_subparsers(dest="verb")
    p = sub.add_parser("check", help="run every check and report all refusals; lands nothing")
    p.add_argument("branch")
    p = sub.add_parser("integrate", help="run the checks, then land the branch")
    p.add_argument("branch")
    p.add_argument("--override", metavar="REASON",
                   help="land despite a failed preflight, secret scan or stop-the-line")
    p.add_argument("--by", metavar="NAME", help="who authorized the override")
    p.add_argument("--no-push", action="store_true", help="do not push after landing")
    p = sub.add_parser("install", help="install the hook that protects the branch")
    p.add_argument("--print", action="store_true", dest="show", help="print the hook, write nothing")
    sub.add_parser("uninstall", help="remove the hook and restore the one it replaced")
    p = sub.add_parser("status", help="hook state, recent landings, latest watch run")
    p.add_argument("--json", action="store_true")
    p.add_argument("--push", action="store_true",
                   help="push the protected branch now if the remote is behind, then report")
    args = parser.parse_args(argv)
    if not args.verb:
        parser.print_usage()
        return 2
    project = config.require_project()
    if args.verb == "check":
        rep = evaluate(project, args.branch)
        if rep.nothing:
            print("nothing to land: %s is already merged into %s." % (args.branch, rep.protected))
            return 0
        if rep.refusals:
            print("%d refusal(s). Fix them, then run the check again." % len(rep.refusals))
            return 1
        print("all checks passed. Land it with: fleet land integrate %s" % args.branch)
        return 0
    if args.verb == "integrate":
        if bool(args.override) != bool(args.by):
            parser.error("--override \"<reason>\" and --by <name> go together")
        if args.override and len(args.override.strip()) < MIN_REASON:
            parser.error("the override reason must say why, in at least %d characters" % MIN_REASON)
        override = (args.override.strip(), args.by.strip()) if args.override else None
        return integrate(project, args.branch, override=override, push_after=not args.no_push)
    if args.verb == "install":
        print(hook_script(project) if args.show else install(project), end="\n" if not args.show else "")
        return 0
    if args.verb == "uninstall":
        print(uninstall(project))
        return 0
    if args.push:
        push(project, wait=True, retry=True)
    info = status(project)
    code = 1 if args.push and info["push"]["state"] == "failed" else 0
    if args.json:
        print(json.dumps(info, indent=2, sort_keys=True))
        return code
    hints = {"installed": "installed", "missing": "not installed (run `fleet land install`)",
             "outdated": "installed but out of date (run `fleet land install`)",
             "foreign": "another reference-transaction hook is in place (run `fleet land install` "
                        "to chain it)"}
    print("protected branch: %s" % info["protected_branch"])
    print("hook: %s" % hints[info["hook"]])
    print("stop-the-line: %s" % info["stop_the_line"])
    watch = info["watch"]
    print("latest watch run: %s" % ("none" if not watch else "%s on %s (run %s, %s)" % (
        watch["status"], str(watch["sha"])[:10], watch["id"], state.stamp(watch.get("ended_at")))))
    print("last landings:" if info["landings"] else "last landings: none")
    for row in info["landings"]:
        print("  %s  %s  %s  by %s%s%s" % (state.stamp(row["at"]), row["merged_sha"][:10],
                                          row["branch"], row["by"] or "-",
                                          "  NOT PUSHED" if row["pushed"] is False else "",
                                          "  OVERRIDE: %s" % row["override_reason"]
                                          if row["override_reason"] else ""))
    print(_push_line(info["push"], info["protected_branch"]))
    return code
