"""``fleet init`` (opt a project in) and ``fleet doctor`` (check that everything works)."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path
from typing import List, Optional, Tuple

from . import FleetError, __version__, config, gitcmd, state

PLUGIN_ROOT = Path(__file__).resolve().parents[2]
TEMPLATES = PLUGIN_ROOT / "templates"
START, END = "<!-- fleetkit:start -->", "<!-- fleetkit:end -->"
LEDGER_FILES = ("queue.md", "decisions.md", "for-human.md")
MIN_GIT_LAND = (2, 38)
COMMIT_MESSAGE = "Set up fleetkit"
IN_PROGRESS = (("MERGE_HEAD", "A merge"), ("rebase-merge", "A rebase"), ("rebase-apply", "A rebase"),
               ("CHERRY_PICK_HEAD", "A cherry-pick"), ("REVERT_HEAD", "A revert"))


def _template(name: str) -> str:
    try:
        return (TEMPLATES / name).read_text(encoding="utf-8")
    except OSError:
        raise FleetError("template %s is missing from the fleetkit install at %s" % (name, PLUGIN_ROOT))


def _write_block(path: Path, block: str) -> str:
    """Put ``block`` between the fleetkit markers in ``path``: replace an old block or append."""
    wrapped = "%s\n%s\n%s\n" % (START, block.strip(), END)
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    if START in old and END in old:
        head, rest = old.split(START, 1)
        new = head + wrapped + rest.split(END, 1)[1].lstrip("\n")
        verb = "updated the fleetkit section in"
    else:
        new = (old.rstrip("\n") + "\n\n" if old.strip() else "") + wrapped
        verb = "added a fleetkit section to"
    path.write_text(new, encoding="utf-8")
    return "%s %s" % (verb, path.name)


def _check_can_commit(project) -> None:
    """Refuse ``fleet init --commit`` before anything is written when a commit cannot be made."""
    root = project.primary
    if project.common_dir is None:
        raise FleetError("%s is not a git repository, so there is nothing to commit to. "
                         "Run `fleet init` without --commit." % root)
    git_dir = Path(gitcmd.git(["rev-parse", "--absolute-git-dir"], root))
    for name, what in IN_PROGRESS:
        if (git_dir / name).exists():
            raise FleetError("%s is in progress in %s. Finish or abort it, then run "
                             "`fleet init --commit` again. Nothing was written." % (what, root))
    if gitcmd.current_branch(root) is None:
        raise FleetError("HEAD is detached in %s. Check out a branch, then run "
                         "`fleet init --commit` again. Nothing was written." % root)


def _commit(root: Path, paths: List[Path]) -> Optional[str]:
    """Commit the files init owns, and only those, on the current branch.

    Other staged content stays staged: the commit names its paths. Returns the line to print, or
    None when every file is already committed and unchanged.
    """
    changed: List[str] = []
    for path in paths:
        rel = path.relative_to(root).as_posix()
        if not path.is_file():
            continue
        if gitcmd.git(["status", "--porcelain", "--untracked-files=all", "--", rel], root):
            changed.append(rel)
        elif not gitcmd.is_tracked(root, rel):
            raise FleetError("%s is ignored by git, so it cannot be committed. Remove the ignore "
                             "rule, then run `fleet init --commit` again." % rel)
    if not changed:
        return None
    gitcmd.git(["add", "--"] + changed, root)
    # The landing hook (`fleet land install`) refuses any other update of the protected branch.
    # This is the switch `fleet land integrate` uses for its own update.
    rc, out, err = gitcmd.run(["commit", "--quiet", "-m", COMMIT_MESSAGE, "--"] + changed, root,
                              env=dict(os.environ, FLEETKIT_LANDING="1"))
    if rc != 0:
        raise FleetError("git commit failed, nothing was committed: %s\nThe files are staged. Fix "
                         "the problem, then run `fleet init --commit` again."
                         % ((err or out).strip() or "no output"))
    return "committed on %s (%s): %s" % (gitcmd.current_branch(root),
                                         gitcmd.git(["rev-parse", "--short", "HEAD"], root),
                                         ", ".join(changed))


def init(argv: List[str]) -> int:
    ap = argparse.ArgumentParser(prog="fleet init", description="Opt this project in to fleetkit.")
    ap.add_argument("--force", action="store_true", help="overwrite an existing fleet.toml")
    ap.add_argument("--claude-md", action="store_true", help="add the fleetkit rules to CLAUDE.md")
    ap.add_argument("--agents-md", action="store_true", help="add the fleetkit rules to AGENTS.md")
    ap.add_argument("--commit", action="store_true",
                    help="commit the files init writes, and only those, on the current branch")
    args = ap.parse_args(argv)

    project = config.find_project(require_config=False)
    root = project.primary
    if args.commit:
        _check_can_commit(project)
    done: List[str] = []
    if project.common_dir is None:
        print("note: %s is not a git repository. Context autopilot and guards work; "
              "worktrees and landing need git." % root)
    elif project.root != root:
        print("note: fleet.toml lives in the primary clone, so files are written to %s" % root)

    cfg_path = root / config.CONFIG_NAME
    owned: List[Path] = [cfg_path]
    if cfg_path.exists() and not args.force:
        print("kept the existing %s (use --force to replace it)" % cfg_path.name)
    else:
        cfg_path.write_text(_template("fleet.toml"), encoding="utf-8")
        done.append("wrote %s" % cfg_path.name)

    cfg = config.find_project(root, require_config=False).cfg
    ledger_dir = root / str(cfg.get("ledgers.dir"))
    ledger_dir.mkdir(parents=True, exist_ok=True)
    for name in LEDGER_FILES + ("RESUME_STATE.md",):
        target = ledger_dir / ("RESUME_STATE.template.md" if name == "RESUME_STATE.md" else name)
        owned.append(target)
        if not target.exists():
            target.write_text(_template(name), encoding="utf-8")
            done.append("wrote %s/%s" % (ledger_dir.name, target.name))

    if args.claude_md:
        done.append(_write_block(root / "CLAUDE.md", _template("CLAUDE.md")))
        owned.append(root / "CLAUDE.md")
    if args.agents_md:
        done.append(_write_block(root / "AGENTS.md", _template("AGENTS.md")))
        owned.append(root / "AGENTS.md")

    for line in done or ["no files written: the fleetkit files already exist"]:
        print(line)
    if args.commit:
        line = _commit(root, owned)
        print(line or "nothing to commit: the fleetkit files are already committed and unchanged")
        protected = cfg.get("project.protected_branch")
        branch = gitcmd.current_branch(root)
        if line and branch != protected:
            print("note: '%s' is not the protected branch '%s'. Land or merge this commit there."
                  % (branch, protected))

    steps = ["Read fleet.toml and change what does not fit this project."]
    if args.commit:
        steps[0] += " After an edit by hand,\n     `fleet init --commit` again commits it."
    else:
        steps.append("Commit fleet.toml and %s/: run `fleet init --commit`, or commit them yourself "
                     "in your own terminal.\n     A Claude session cannot `git add` or `git commit` "
                     "in the primary clone: the guard refuses that on purpose." % ledger_dir.name)
    if not args.claude_md:
        steps.append("Optional: `fleet init --claude-md` adds the working rules to CLAUDE.md.")
    steps.append("Optional: `fleet land install` makes `fleet land integrate` the only way to move "
                 "the protected branch.")
    steps.append("`fleet doctor` checks the setup. New Claude Code sessions pick the config up at start.")
    print("\nNext:")
    for number, step in enumerate(steps, 1):
        print("  %d. %s" % (number, step))
    return 0


def _git_version() -> Tuple[int, ...]:
    rc, out, _ = gitcmd.run(["--version"], os.getcwd())
    if rc != 0:
        return ()
    # "git version 2.50.1 (Apple Git-155)": the version is the first token that starts with a digit
    token = next((t for t in out.split() if t[:1].isdigit()), "")
    nums = []
    for part in token.split("."):
        if not part.isdigit():
            break
        nums.append(int(part))
    return tuple(nums)


def checks() -> List[Tuple[str, str, str]]:
    """Every check as (level, name, message). Levels: ok, info, warn, fail."""
    out: List[Tuple[str, str, str]] = []

    def add(level: str, name: str, message: str) -> None:
        out.append((level, name, message))

    add("ok" if sys.version_info >= (3, 9) else "fail", "python",
        "Python %d.%d.%d" % sys.version_info[:3] + ("" if sys.version_info >= (3, 9) else " (3.9 or newer is required)"))
    gv = _git_version()
    if not gv:
        add("fail", "git", "git is not installed or not on PATH")
    elif gv < MIN_GIT_LAND:
        add("warn", "git", "git %s: `fleet land` needs %d.%d or newer" % (".".join(map(str, gv)), MIN_GIT_LAND[0], MIN_GIT_LAND[1]))
    else:
        add("ok", "git", "git %s" % ".".join(map(str, gv)))

    project = config.find_project()
    if project is None:
        add("warn", "project", "no fleet.toml for this directory: every hook is a no-op here. Run `fleet init`.")
        return out
    add("ok", "project", "%s (state in %s)" % (project.primary, project.state_dir))
    if project.cfg.error:
        add("fail", "config", "fleet.toml: %s" % project.cfg.error)
    else:
        unknown = sorted(set(project.cfg.data) - set(config.DEFAULTS))
        add("warn" if unknown else "ok", "config",
            "unknown sections ignored: %s" % ", ".join(unknown) if unknown else "fleet.toml parses")

    try:
        probe = state.path(project, "log", ".doctor")
        probe.write_text("ok")
        probe.unlink()
        add("ok", "state", "state directory is writable")
    except OSError as exc:
        add("fail", "state", "cannot write to %s: %s" % (project.state_dir, exc))

    from . import session
    seen = [s for s in session.all(project) if state.now() - s.get("last_seen", 0) < 86400]
    if seen:
        add("ok", "hooks", "%d session(s) seen in the last day: hooks are firing" % len(seen))
    else:
        add("warn", "hooks", "no session has been seen here. Is the plugin enabled in Claude Code? "
                             "(`/plugin`, or start with `claude --plugin-dir <fleetkit>`)")

    log = project.state_dir / "log" / "hooks.log"
    errors = []
    if log.is_file():
        errors = [l for l in log.read_text(encoding="utf-8", errors="replace").splitlines() if " raised:" in l]
    if errors:
        add("warn", "hook errors", "%d logged in %s; latest: %s" % (len(errors), log, errors[-1][:160]))
    else:
        add("ok", "hook errors", "none logged")

    cfg = project.cfg
    if cfg.get("context.enabled"):
        try:
            soft, hard = int(cfg.get("context.soft") or 0), int(cfg.get("context.hard") or 0)
        except (TypeError, ValueError):
            soft = hard = 0
        if hard and (hard <= soft or hard < 100000):  # 0 switches the hard line off
            add("warn", "context lines",
                "context.hard = %d is %s; a session would be stopped before it can do useful "
                "work. Raise context.hard in fleet.toml, or set it to 0 to switch the hard line off"
                % (hard, "not above context.soft (%d)" % soft if hard <= soft else "below 100000"))
        try:
            from . import typers
            kind, why = typers.choose(session._term(), cfg.get("context.typer"))
            add("ok" if kind else "info", "context",
                "/clear will be typed through %s: the terminal was checked to host this session" % kind
                if kind else
                "/clear is not typed here, you will be asked to type it yourself: %s" % why)
        except Exception as exc:  # the typer must never break the doctor
            add("warn", "context", "typer check failed: %s" % exc)

    preset = cfg.get("second.preset")
    if cfg.get("second.command"):
        add("info", "second model", "custom command configured")
    elif shutil.which(str(preset)):
        add("ok", "second model", "`%s` is on PATH" % preset)
    else:
        add("info", "second model", "`%s` is not on PATH: `fleet ask` will not work until it is installed "
                                    "or second.preset changes" % preset)

    if project.common_dir is not None:
        hook = project.common_dir / "hooks" / "reference-transaction"
        installed = hook.is_file() and "fleetkit" in hook.read_text(encoding="utf-8", errors="replace")
        add("info", "landing hook", "installed" if installed else
            "not installed (`fleet land install` protects the protected branch from stray merges)")
        branch = cfg.get("project.protected_branch")
        if not gitcmd.branch_exists(project.primary, branch):
            add("fail", "protected branch", "branch '%s' does not exist; set project.protected_branch" % branch)

    ledger_dir = project.primary / str(cfg.get("ledgers.dir"))
    missing = [n for n in LEDGER_FILES if not (ledger_dir / n).is_file()]
    add("warn" if missing else "ok", "ledgers",
        "missing in %s: %s (run `fleet init`)" % (ledger_dir, ", ".join(missing)) if missing else "queue, decisions and for-human files exist")
    return out


def doctor(argv: List[str]) -> int:
    ap = argparse.ArgumentParser(prog="fleet doctor", description="Check the fleetkit setup for this project.")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    results = checks()
    if args.json:
        print(json.dumps([{"level": l, "check": n, "message": m} for l, n, m in results], indent=2))
    else:
        print("fleetkit %s" % __version__)
        marks = {"ok": "ok  ", "info": "info", "warn": "WARN", "fail": "FAIL"}
        for level, name, message in results:
            print("  %s  %-16s %s" % (marks[level], name, message))
    return 1 if any(level == "fail" for level, _, _ in results) else 0


def cli(cmd: str, argv: List[str]) -> int:
    return init(argv) if cmd == "init" else doctor(argv)
