"""``fleet ask``: send a consult, a review or a build job to a second model.

The second model is another command-line tool, run as a fresh process. Reviews
are blind by construction: the reviewer gets the artifact and a fixed prompt
template, in a throwaway worktree, and never the author's own conclusions.

Exit codes: 0 approve (or success for consult and build), 2 changes requested,
3 refused before anything was sent, 4 tool failure or unparseable reply.
"""
from __future__ import annotations

import argparse
import contextlib
import fnmatch
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import List, Optional, Tuple

from . import FleetError, config, gitcmd, state

REVIEW_JOBS = ("review-spec", "review-code", "verify")
EXIT_APPROVE, EXIT_CHANGES, EXIT_REFUSED, EXIT_FAILED = 0, 2, 3, 4
DRYRUN_REPLY = "VERDICT: APPROVE\n\nNo findings.\n"
FILE_CAP = 100000  # bytes of one --file inlined into a consult

# How to run each known tool. Lists are argv fragments; "{...}" is filled in.
# "wrapped" replaces the read-only/write fragment when the outer sandbox is
# active, for a tool whose own sandbox cannot nest inside another one.
PRESETS = {
    "codex": {
        "argv": ["codex", "exec", "-C", "{workdir}", "--skip-git-repo-check", "--ephemeral",
                 "--color", "never", "-o", "{reply_file}"],
        "model": ["-m", "{model}"],
        "effort": ["-c", 'model_reasoning_effort="{effort}"'],
        "read-only": ["-s", "read-only"],
        "write": ["-s", "workspace-write"],
        "wrapped": ["-s", "danger-full-access"],
        # "state": the one directory the tool must write under the outer sandbox ("state_env"
        # names a variable that moves it). "sealed": what stays read-only inside it, because
        # the tool loads and runs it in a later session.
        "state": "~/.codex",
        "state_env": "CODEX_HOME",
        "sealed": ["config.toml", "managed_config.toml", "hooks.json", "hooks", "plugins", "skills",
                   "prompts", "rules", "automations", "shell_snapshots", "AGENTS.md",
                   "AGENTS.override.md"],
    },
    "claude": {
        "argv": ["claude", "-p", "--no-session-persistence"],
        "model": ["--model", "{model}"],
        "effort": ["--effort", "{effort}"],
        "read-only": ["--permission-mode", "plan"],
        "write": ["--permission-mode", "acceptEdits"],
    },  # no "state": its directory holds settings, hooks and shell snapshots that other sessions run
}

# Under the home directory, never writable inside the outer sandbox, even when
# second.sandbox_writable lists a parent: a later session, shell or git command runs them.
SEALED = (".claude/settings.json", ".claude/settings.local.json", ".claude/hooks", ".claude/plugins",
          ".claude/commands", ".claude/agents", ".claude/skills", ".claude/rules",
          ".claude/shell-snapshots", ".claude/CLAUDE.md", ".claude/keybindings.json", ".claude.json",
          ".gitconfig", ".config/git") + tuple(".codex/" + n for n in PRESETS["codex"]["sealed"])
STOP_GRACE = 3.0  # seconds between asking the tool's process group to stop and killing it


class Refusal(FleetError):
    """Nothing was sent (exit 3)."""


class ToolFailure(FleetError):
    """The second model's tool failed, timed out or said nothing (exit 4)."""


REPORT_TOOL = "SubagentHandback"  # the tool a subagent delivers its report through, when it has one


def _dry() -> bool:
    return state.dryrun()


def _ts() -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(state.now()))


def _cap(project) -> int:
    return int(project.cfg.get("second.max_input_bytes", 400000))


def _fresh(project, sub: str, stem: str, ext: str = ".md") -> Path:
    """A path under the state dir that does not exist yet."""
    p, n = state.path(project, sub, stem + ext), 1
    while p.exists():
        n += 1
        p = state.path(project, sub, "%s-%d%s" % (stem, n, ext))
    return p


# --- inputs -----------------------------------------------------------------

def protected_paths(project, workdir=None) -> List[str]:
    """``guards.protected_paths`` as absolute paths. Glob patterns are skipped: a sandbox cannot express them."""
    out: List[str] = []
    for raw in project.cfg.get("guards.protected_paths", []) or []:
        raw = os.path.expanduser(str(raw))
        if not raw or any(c in raw for c in "*?["):
            continue
        roots = [raw] if os.path.isabs(raw) else \
            [os.path.join(str(r), raw) for r in (project.primary, workdir or project.root)]
        for p in roots:
            for q in (os.path.normpath(p), os.path.realpath(p)):
                if q not in out:
                    out.append(q)
    return out


def _read_input(project, path, what: str, cap: Optional[int] = None) -> str:
    """Text of a file that will be sent. Refuses a missing, empty, oversized or protected file."""
    real = os.path.realpath(str(path))
    for prot in protected_paths(project):
        if real == prot or real.startswith(prot.rstrip(os.sep) + os.sep):
            raise Refusal("%s %s is under guards.protected_paths and is never sent" % (what, path))
    try:
        data = Path(real).read_bytes()
    except OSError as exc:
        raise Refusal("cannot read %s %s: %s" % (what, path, exc.strerror or exc))
    if not data.strip():
        raise Refusal("%s %s is empty" % (what, path))
    if cap is not None and len(data) > cap:
        return data[:cap].decode("utf-8", errors="replace") + "\n[truncated at %d bytes]\n" % cap
    if len(data) > _cap(project):
        raise Refusal("%s %s is %d bytes, over second.max_input_bytes (%d): send a smaller piece"
                      % (what, path, len(data), _cap(project)))
    return data.decode("utf-8", errors="replace")


def render(project, job: str, values: dict) -> str:
    """Fill ``{{name}}`` placeholders in the job's prompt template (one pass: inserted text is not rescanned)."""
    name = job + ".md"
    override = str(project.cfg.get("second.prompts_dir", "") or "")
    path = Path(__file__).resolve().parents[2] / "prompts" / name
    if override and (project.primary / override / name).is_file():
        path = project.primary / override / name
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        raise Refusal("prompt template %s is missing" % path)
    text = re.sub(r"\{\{(\w+)\}\}", lambda m: str(values.get(m.group(1), "")), text).strip() + "\n"
    if len(text.encode("utf-8")) > _cap(project):
        raise Refusal("the prompt is %d bytes, over second.max_input_bytes (%d): send less"
                      % (len(text.encode("utf-8")), _cap(project)))
    return text


# --- sandbox ----------------------------------------------------------------

_DEVICES = ("/dev/null", "/dev/zero", "/dev/random", "/dev/urandom", "/dev/tty", "/dev/stdout",
            "/dev/stderr", "/dev/dtracehelper", "/dev/fd/0", "/dev/fd/1", "/dev/fd/2")


def _preset(cfg) -> Optional[dict]:
    """The selected preset's table; None when ``second.command`` replaces it or the name is unknown."""
    if str(cfg.get("second.command", "") or "").strip():
        return None
    name = str(cfg.get("second.preset", "codex"))
    table = (cfg.get("second.presets", {}) or {}).get(name) or PRESETS.get(name)
    return table if isinstance(table, dict) and table.get("argv") else None


def _under(home: str, raw: str, key: str) -> str:
    if raw == "~" or raw.startswith("~/"):
        return os.path.join(home, raw[2:])
    if not os.path.isabs(raw):
        raise Refusal("%s: '%s' must be an absolute path or start with ~/" % (key, raw))
    return raw


def _forms(path: str) -> List[str]:
    """A path as the sandbox sees it: the entry itself (even when it is a link), and what it resolves to."""
    parent, leaf = os.path.split(os.path.normpath(path))
    return list(dict.fromkeys([os.path.join(os.path.realpath(parent), leaf), os.path.realpath(path)]))


def sandbox_rules(project, workdir, write: bool, jobdir=None, home=None, temp=None) -> List[Tuple[str, str]]:
    """Ordered file rules for the outer sandbox; a later rule wins over an earlier one.

    ``allow`` lets the second model write below a path, ``deny`` takes that back, ``hide``
    denies reading as well. Writable: the temp directories, the tool's own state directory,
    ``second.sandbox_writable``, the working directory of a build, and the job's own
    directory in the state dir. Never writable: the rest of the project, a build
    directory's ``.git``, and configuration that something runs later.
    """
    cfg = project.cfg
    home = str(home or os.path.expanduser("~"))
    roots = [str(t) for t in temp] if temp is not None else ["/tmp", tempfile.gettempdir()]
    sealed = [os.path.join(home, name) for name in SEALED]
    table = _preset(cfg) or {}
    tool = os.environ.get(str(table.get("state_env") or "-"), "") or str(table.get("state") or "")
    if tool:
        tool = _under(home, tool, "the preset's state directory")
        roots.append(tool)
        sealed += [os.path.join(tool, str(name)) for name in table.get("sealed", []) or []]
    roots += [_under(home, str(p), "second.sandbox_writable")
              for p in cfg.get("second.sandbox_writable", []) or []]
    work = os.path.realpath(str(workdir))
    rules = [("allow", os.path.realpath(p)) for p in roots]
    # the project stays read-only even when it sits under a writable root such as /tmp
    rules += [("deny", os.path.realpath(str(p))) for p in (project.primary, project.common_dir) if p]
    rules += [("allow", work), ("deny", os.path.join(work, ".git"))] if write else [("deny", work)]
    if jobdir:
        rules.append(("allow", os.path.realpath(str(jobdir))))
    rules += [("deny", q) for p in sealed for q in _forms(p)]
    rules += [("hide", p) for p in protected_paths(project, workdir)]
    return list(reversed(list(dict.fromkeys(reversed(rules)))))  # of two equal rules, keep the later


def _safe(path: str) -> str:
    if '"' in path or "\\" in path or any(ord(c) < 32 or ord(c) == 127 for c in path):
        raise Refusal("path cannot be written into a sandbox profile: %r" % path)
    return path


def seatbelt_profile(rules: List[Tuple[str, str]]) -> str:
    """macOS sandbox profile: everything is allowed except file writes, then the rules in order."""
    lines = ["(version 1)", "(allow default)", "(deny file-write*)"]
    lines += ['(allow file-write* (literal "%s"))' % d for d in _DEVICES]
    for action, path in rules:
        path = _safe(path)
        if action == "allow":
            lines.append('(allow file-write* (subpath "%s"))' % path)
            continue
        if action == "hide":
            lines.append('(deny file-read* (subpath "%s"))' % path)
        lines.append('(deny file-write* (subpath "%s"))' % path)
    return "\n".join(lines) + "\n"


def sandbox_tool() -> Optional[str]:
    """The outer sandbox exists on macOS only."""
    if sys.platform == "darwin" and shutil.which("sandbox-exec"):
        return "sandbox-exec"
    return None


def sandbox(project, workdir, write: bool, jobdir=None, warn: bool = True) -> Tuple[List[str], dict]:
    """(argv prefix, record). An empty prefix means no outer sandbox: the command runs after one warning."""
    setting = str(project.cfg.get("second.sandbox", "auto")).lower()
    kind = None if setting == "off" else sandbox_tool()
    if kind is None:
        why = "second.sandbox is off" if setting == "off" else \
            "sandbox-exec was not found" if sys.platform == "darwin" else "the outer sandbox exists on macOS only"
        if warn:
            sys.stderr.write("fleet ask: warning: running without a sandbox (%s); only the tool's own "
                             "settings limit what the second model can read and write, and "
                             "guards.protected_paths are not sealed from it.\n" % why)
        return [], {"kind": "none", "profile": ""}
    profile = seatbelt_profile(sandbox_rules(project, workdir, write, jobdir))
    return [kind, "-p", profile], {"kind": kind, "profile": profile}


# --- running the tool -------------------------------------------------------

def build_argv(cfg, fill: dict, write: bool, wrapped: bool) -> List[str]:
    """The tool's argv from ``second.command`` (when set) or the preset."""
    def sub(token: str) -> str:
        for key, value in fill.items():
            token = token.replace("{" + key + "}", value)
        return token

    command = str(cfg.get("second.command", "") or "").strip()
    if command:
        try:
            argv = [sub(t) for t in shlex.split(command)]
        except ValueError as exc:
            raise Refusal("second.command cannot be parsed: %s" % exc)
        if not argv:
            raise Refusal("second.command is empty after parsing")
        return argv
    table = _preset(cfg)
    if table is None:
        raise Refusal("unknown second.preset '%s' (known: %s); or set second.command"
                      % (cfg.get("second.preset", "codex"), ", ".join(sorted(PRESETS))))
    parts = list(table["argv"])
    if wrapped and table.get("wrapped"):
        parts += table["wrapped"]
    else:
        parts += table.get("write" if write else "read-only", [])
    for key in ("model", "effort"):
        if fill[key]:
            parts += table.get(key, [])
    return [sub(str(t)) for t in parts]


def _child_env() -> dict:
    """The tool's environment: no forge tokens, and git never prompts."""
    env = dict(os.environ)
    for key in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"):
        env.pop(key, None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _stop(proc) -> None:
    """Stop the tool and everything it started: ask the process group to end, wait briefly, kill."""
    for sig in (signal.SIGTERM, getattr(signal, "SIGKILL", signal.SIGTERM)):
        try:
            os.killpg(proc.pid, sig)
        except (AttributeError, OSError):  # no process groups on this platform, or the group is gone
            with contextlib.suppress(OSError):
                proc.send_signal(sig)
        with contextlib.suppress(subprocess.TimeoutExpired, OSError, ValueError):
            proc.communicate(timeout=STOP_GRACE)


def _raise_exit(signum, frame) -> None:
    raise SystemExit(128 + signum)


def _execute(argv: List[str], cwd, prompt: str, timeout: float) -> Tuple[int, str, str]:
    """Run the tool in its own process group. It never outlives this call: a timeout, Ctrl-C,
    a termination signal or any other error while waiting stops the whole group."""
    restore = {}
    for name in ("SIGTERM", "SIGHUP"):  # so that being terminated unwinds through the cleanup below
        with contextlib.suppress(AttributeError, ValueError, OSError):  # main thread only
            restore[getattr(signal, name)] = signal.signal(getattr(signal, name), _raise_exit)
    try:
        try:
            proc = subprocess.Popen(argv, cwd=str(cwd), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, universal_newlines=True, env=_child_env(),
                                    start_new_session=True)
        except OSError as exc:
            raise ToolFailure("cannot start %s: %s" % (argv[0], exc.strerror or exc))
        try:
            out, err = proc.communicate(prompt, timeout=timeout)
        except subprocess.TimeoutExpired:
            _stop(proc)
            raise ToolFailure("timed out after %g minutes (second.timeout_minutes)" % (timeout / 60.0))
        except BaseException:
            _stop(proc)
            raise
        return proc.returncode, out or "", err or ""
    finally:
        for signum, old in restore.items():
            with contextlib.suppress(ValueError, OSError, TypeError):
                signal.signal(signum, old)


def run_tool(project, job: str, prompt: str, workdir, write: bool = False) -> Tuple[str, str, List[str]]:
    """Send ``prompt`` to the second model in ``workdir``.

    Returns (reply, the command as shown in records, the sandbox prefix that was used)."""
    cfg = project.cfg
    # the job's own directory: the only place in the state dir a sandboxed tool may write
    tmp = Path(tempfile.mkdtemp(prefix=job + "-", dir=str(state.path(project, "reviews", "jobs", "x").parent)))
    try:
        (tmp / "prompt.md").write_text(prompt, encoding="utf-8")
        reply_file = tmp / "reply.md"
        fill = {"prompt_file": str(tmp / "prompt.md"), "reply_file": str(reply_file),
                "workdir": str(workdir), "mode": "write" if write else "read-only",
                "model": str((cfg.get("second.models", {}) or {}).get(job, "") or ""),
                "effort": str((cfg.get("second.efforts", {}) or {}).get(job, "") or "")}
        prefix, record = sandbox(project, workdir, write, tmp)
        argv = build_argv(cfg, fill, write, wrapped=bool(prefix))
        shown = "%s  (prompt on stdin, %d bytes)" % (" ".join(shlex.quote(a) for a in argv),
                                                    len(prompt.encode("utf-8")))
        if _dry():
            state.write_json(state.path(project, "reviews", "dryrun-%d.json" % _next_dryrun(project)),
                             {"job": job, "argv": argv, "cwd": str(workdir), "mode": fill["mode"],
                              "sandbox": record, "prompt": prompt})
            return os.environ.get("FLEETKIT_DRYRUN_REPLY", DRYRUN_REPLY), shown, prefix
        program = shutil.which(argv[0])
        if program is None:
            raise Refusal("'%s' is not on PATH: install it, or change second.preset or second.command"
                          % argv[0])
        timeout = float(cfg.get("second.timeout_minutes", 30)) * 60
        # the resolved path, so that a .cmd launcher on Windows starts without a shell
        rc, out, err = _execute(prefix + [program] + argv[1:], workdir, prompt, timeout)
        if rc != 0:
            who = argv[0]
            if prefix and err.lstrip().startswith(prefix[0]):  # the wrapper failed, not the tool
                who = "%s (the sandbox wrapper, before %s started)" % (prefix[0], argv[0])
            raise ToolFailure("%s exited %d: %s" % (who, rc, (err.strip() or out.strip())[-1500:]
                                                    or "no output"))
        reply = out
        with contextlib.suppress(OSError):
            reply = reply_file.read_text(encoding="utf-8", errors="replace") or out
        if not reply.strip():
            raise ToolFailure("%s returned no output" % argv[0])
        return reply, shown, prefix
    finally:
        shutil.rmtree(str(tmp), ignore_errors=True)


def _next_dryrun(project) -> int:
    d = project.state_dir / "reviews"
    used = [int(m.group(1)) for m in (re.match(r"dryrun-(\d+)\.json$", f.name) for f in d.glob("dryrun-*.json")) if m]
    return max(used or [0]) + 1


# --- verdicts ---------------------------------------------------------------

_VERDICT_RE = re.compile(r"^[\s>#*_`\-]*VERDICT[\s*_`]*:[\s*_`]*(APPROVED?|CHANGES[\s_\-]*REQUESTED)\b", re.I)
_ECHO_RE = re.compile(r"APPROVED?\s*(\||/|or)\s*CHANGES|REQUESTED\s*(\||/|or)\s*APPROVE", re.I)
_FINDING_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)]|#+)?\s*([\[(*_`]*)(BLOCKING|BLOCKER|NOTE)\b(.*)$", re.I)
_NONE_RE = re.compile(r"^(?:findings?|count|issues?)?[\s:=\-]*(?:none|0|n/a|nothing)\b", re.I)


def parse_verdict(reply: str) -> dict:
    """{"verdict": "APPROVE" | "CHANGES_REQUESTED" | None, "blocking", "notes", "why"}.

    Tolerant of case, markdown and position (first 10 non-blank lines), but it
    never guesses: a missing or contradictory verdict line gives None.
    """
    lines = reply.splitlines()
    found = set()
    for line in [ln for ln in lines if ln.strip()][:10]:
        m = _VERDICT_RE.match(line)
        if m and not _ECHO_RE.search(line):  # "APPROVE | CHANGES_REQUESTED" is the format echoed back
            found.add("APPROVE" if m.group(1).upper().startswith("APPROVE") else "CHANGES_REQUESTED")
    blocking = notes = 0
    for line in lines:
        m = _FINDING_RE.match(line)
        if not m:
            continue
        mark, word, tail = m.groups()
        # a label, not a sentence that starts with the word: capitals, markup, or "word:" / "word |"
        if not (word.isupper() or mark or tail.lstrip()[:1] in (":", "|")):
            continue
        rest = tail.lstrip("])*_`:|- \t").strip()
        if not rest or _NONE_RE.match(rest):
            continue
        if word.upper() == "NOTE":
            notes += 1
        else:
            blocking += 1
    out = {"verdict": None, "blocking": blocking, "notes": notes, "why": ""}
    if len(found) != 1:
        out["why"] = "conflicting VERDICT lines" if found else "no VERDICT line in the first 10 lines"
        return out
    verdict = found.pop()
    if verdict == "APPROVE" and blocking:  # the only adjustment, and it is away from approve
        verdict, out["why"] = "CHANGES_REQUESTED", "approve with BLOCKING findings: changes requested"
    out["verdict"] = verdict
    return out


def _header(kind: str, fields: dict) -> str:
    rows = ["%s: %s" % (k, str(v).replace("-->", "->").replace("\n", " ")) for k, v in fields.items()]
    return "<!-- fleetkit %s\n%s\n-->\n\n" % (kind, "\n".join(rows))


def split_header(text: str) -> Tuple[dict, str]:
    """(header fields, body) of a file written by this module; ({}, text) for any other file."""
    m = re.match(r"<!-- fleetkit \w+\n(.*?)\n-->\n*", text, re.S)
    if not m:
        return {}, text
    fields = dict(row.split(": ", 1) for row in m.group(1).splitlines() if ": " in row)
    return fields, text[m.end():]


# --- jobs -------------------------------------------------------------------

def _sha(project, ref: str) -> str:
    rc, out, _ = gitcmd.run(["rev-parse", "--verify", "--quiet", ref + "^{commit}"], project.root)
    if rc != 0 or not out.strip():
        raise Refusal("'%s' is not a commit in this repository" % ref)
    return out.strip()


def _diff(project, args) -> Tuple[str, str, str, str]:
    """(merge base, head sha, stat, diff) for a code review. Refuses an empty or oversized diff."""
    if project.common_dir is None:
        raise Refusal("a code review needs a git repository")
    head = _sha(project, args.head or "HEAD")
    base = args.base or project.cfg.get("project.protected_branch")
    rc, out, _ = gitcmd.run(["merge-base", _sha(project, base), head], project.root)
    if rc != 0 or not out.strip():
        raise Refusal("'%s' and '%s' share no history" % (base, args.head or "HEAD"))
    mb = out.strip()
    spec = ["--no-color", "--no-ext-diff", mb, head, "--"] + list(args.paths or [])
    diff = gitcmd.git(["diff"] + spec, project.root)
    if not diff.strip():
        raise Refusal("nothing to review: no difference between %s and %s%s"
                      % (base, args.head or "HEAD", " in the given paths" if args.paths else ""))
    size = len(diff.encode("utf-8"))
    if size > _cap(project):
        raise Refusal("the diff is %d bytes, over second.max_input_bytes (%d): split the change, "
                      "or narrow the review with `-- <path>`" % (size, _cap(project)))
    if not args.head and not gitcmd.is_clean(project.root):
        sys.stderr.write("fleet ask: note: uncommitted changes are not part of this review.\n")
    return mb, head, gitcmd.git(["diff", "--stat"] + spec, project.root), diff


@contextlib.contextmanager
def review_tree(project, sha: Optional[str], job: str):
    """A detached throwaway worktree of ``sha`` under the state dir, removed afterwards."""
    if project.common_dir is None or not sha:
        yield project.root
        return
    path = state.path(project, "reviews", "tmp", "%s-%s-%d" % (job, _ts(), os.getpid()))
    gitcmd.git(["worktree", "add", "--detach", "--quiet", str(path), sha], project.primary)
    try:
        yield path
    finally:
        _drop_tree(project, path)


def _drop_tree(project, path) -> None:
    gitcmd.run(["worktree", "remove", "--force", str(path)], project.primary)
    shutil.rmtree(str(path), ignore_errors=True)
    gitcmd.run(["worktree", "prune"], project.primary)


def _check_round(project, args) -> int:
    limit = int(project.cfg.get("second.max_rounds", 2))
    if args.round < 1:
        raise Refusal("--round starts at 1")
    if args.round > limit and not args.force_round:
        raise Refusal("round %d is over the budget of %d (second.max_rounds): more rounds rarely "
                      "converge, so decide the remaining findings yourself and record the decision "
                      "(--force-round overrides)." % (args.round, limit))
    return args.round


def _review(project, args) -> int:
    job = args.job
    base = head = ""
    if job == "review-spec":
        rnd = _check_round(project, args)
        values = {"round": rnd, "spec_path": args.spec, "spec": _read_input(project, args.spec, "spec")}
        if project.common_dir is not None:
            head = _sha(project, "HEAD")
    else:
        if job == "verify":
            fields, findings = split_header(_read_input(project, args.review, "review"))
            rnd = int(fields["round"]) if str(fields.get("round", "")).isdigit() else 1
        else:
            rnd = _check_round(project, args)
        base, head, stat, diff = _diff(project, args)
        values = {"round": rnd, "base": base, "head": head, "stat": stat, "diff": diff}
        if job == "verify":
            values["findings"] = findings.strip()
        else:
            values["spec"] = _read_input(project, args.spec, "spec") if args.spec else \
                "(no spec was supplied; judge the change on its own terms)"
    prompt = render(project, job, values)
    with review_tree(project, head, job) as tree:
        reply, shown, _ = run_tool(project, job, prompt, tree)
    v = parse_verdict(reply)
    label = v["verdict"] or "UNPARSEABLE"
    path = _fresh(project, "reviews", "%s-%s-r%d" % (job, _ts(), rnd))
    dry = _dry()  # the verdict of a dry run is the canned reply's: mark it wherever it is shown
    state.write_text(path, _header("review", {
        "job": job, "base": base or "-", "head": head or "-", "round": rnd, "verdict": label,
        "blocking": v["blocking"], "notes": v["notes"], "command": shown,
        **({"dryrun": "yes, no model was asked"} if dry else {})}) + reply.rstrip() + "\n")
    code = {"APPROVE": EXIT_APPROVE, "CHANGES_REQUESTED": EXIT_CHANGES}.get(label, EXIT_FAILED)
    if args.json:
        print(json.dumps({"job": job, "round": rnd, "verdict": label, "blocking": v["blocking"],
                          "notes": v["notes"], "why": v["why"], "path": str(path), "exit": code,
                          "dryrun": dry}))
        return code
    print("saved: %s" % path)
    print("VERDICT: %s (%d blocking, %d notes)%s%s"
          % (label, v["blocking"], v["notes"], " [%s]" % v["why"] if v["why"] else "",
             " [dry run: no model was asked]" if dry else ""))
    return code


def _consult(project, args) -> int:
    context = ""
    for name in args.file or []:
        context += "\n--- %s ---\n%s\n" % (name, _read_input(project, name, "file", cap=FILE_CAP).rstrip())
    prompt = render(project, "consult", {"question": args.question.strip(),
                                         "context": context.strip() or "(none)"})
    reply, shown, _ = run_tool(project, "consult", prompt, project.root)
    slug = state.safe_name("-".join(args.question.split()[:6]))[:48]
    path = _fresh(project, "consults", "%s-%s" % (_ts(), slug))
    state.write_text(path, _header("consult", {"when": state.stamp(), "command": shown})
                     + "## Question\n\n%s\n\n## Answer\n\n%s\n" % (args.question.strip(), reply.strip()))
    if args.out:
        state.write_text(args.out, reply.rstrip() + "\n")
    print(reply.rstrip())
    sys.stderr.write("saved: %s\n" % path)
    return 0


def _builder_mode(project) -> str:
    try:
        from . import mode
        return str(mode.current(project).get("builder") or "")
    except Exception:  # the mode module is optional here
        return ""


def _build(project, args) -> int:
    workdir = Path(os.path.realpath(args.workdir or str(project.root)))
    if not workdir.is_dir():
        raise Refusal("--workdir %s is not a directory" % workdir)
    if project.cfg.get("project.worktrees", True) and project.is_primary(workdir):
        raise Refusal("a build never runs in the primary clone. Create a worktree with "
                      "`fleet wt new <slug>` and run this there, or pass --workdir.")
    prompt = render(project, "build", {"brief": _read_input(project, args.prompt, "brief").rstrip()})
    if _builder_mode(project) == "claude":
        print("fleet ask build: builder mode is 'claude' (this session builds); "
              "sending to the second model anyway, as asked.")
    before = _git_entry(workdir)
    reply, shown, prefix = run_tool(project, "build", prompt, workdir, write=True)
    path = _fresh(project, "reviews", "build-%s" % _ts())
    state.write_text(path, _header("build", {"job": "build", "workdir": workdir, "command": shown})
                     + reply.rstrip() + "\n")
    print(reply.rstrip())
    print(_inspect(project, workdir, before, prefix))
    print("\nsaved: %s\nNothing was committed: read the diff, run the tests, then commit it yourself." % path)
    return 0


# The build directory was writable by the second model, so git runs there with care: no
# file-system monitor, hooks, pager, external diff or text conversion program, no submodules.
_GIT_CAREFUL = ["--no-pager", "--no-optional-locks", "-c", "core.fsmonitor=false",
                "-c", "core.hooksPath=/dev/null", "-c", "core.pager=cat"]
_INSPECT = (("git status --short", ["status", "--short", "--ignore-submodules=all"]),
            ("git diff --stat", ["diff", "--stat", "--no-ext-diff", "--no-textconv", "--ignore-submodules=all"]))


def _git_entry(workdir) -> Tuple[str, bytes]:
    """What ``.git`` in a build directory is: a pointer file and its text, or a directory and its config."""
    entry = Path(str(workdir)) / ".git"
    try:
        if entry.is_symlink():
            return "link", os.readlink(str(entry)).encode("utf-8", "replace")
        if entry.is_file():
            return "file", entry.read_bytes()
        if entry.is_dir():
            return "dir", (entry / "config").read_bytes()
    except OSError:
        pass
    return "none", b""


def _inspect(project, workdir, before, prefix: List[str]) -> str:
    """``git status`` and ``git diff --stat`` of a build directory, as text to print."""
    if _git_entry(workdir) != before:
        return ("\nThe .git entry or the git config of %s changed during the build, so git was not "
                "run there. Look at that directory by hand before running any git command in it." % workdir)
    wrap: List[str] = []
    if prefix and not _dry():  # inside the sandbox, read-only this time; a dry run executed nothing
        wrap = sandbox(project, workdir, False, warn=False)[0]
    parts = []
    for label, cmd in _INSPECT:
        try:
            proc = subprocess.run(wrap + ["git"] + _GIT_CAREFUL + cmd, cwd=str(workdir), env=_child_env(),
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  universal_newlines=True, timeout=120)
            text = proc.stdout.rstrip() if proc.returncode == 0 else \
                "(git failed, exit %d: %s)" % (proc.returncode, proc.stderr.strip()[-300:] or "no output")
        except (OSError, subprocess.TimeoutExpired) as exc:
            text = "(could not run git: %s)" % exc
        parts.append("\n$ %s\n%s" % (label, text or "(nothing)"))
    return "\n".join(parts)


# --- CLI --------------------------------------------------------------------

class _Parser(argparse.ArgumentParser):
    def error(self, message):  # exit 3, not 2: here 2 means "changes requested"
        self.print_usage(sys.stderr)
        self.exit(EXIT_REFUSED, "%s: error: %s\n" % (self.prog, message))


def _parser(cmd: str) -> argparse.ArgumentParser:
    p = _Parser(prog="fleet " + cmd, description="Ask the second model. Exit codes: 0 approve or "
                "success, 2 changes requested, 3 refused before sending, 4 tool failure or unparseable reply.")
    sub = p.add_subparsers(dest="job", metavar="consult|review-spec|review-code|verify|build")
    sub.required = True

    def rounds(sp):
        sp.add_argument("--round", type=int, default=1, help="which review round this is (default 1)")
        sp.add_argument("--force-round", action="store_true", help="go past second.max_rounds")

    def diffs(sp):
        sp.add_argument("--base", help="compare against this ref (default: the protected branch)")
        sp.add_argument("--head", help="review this commit (default: HEAD of this worktree)")
        sp.add_argument("paths", nargs="*", help="after `--`: limit the diff to these paths")
        sp.add_argument("--json", action="store_true", help="print one JSON object")

    c = sub.add_parser("consult", help="ask a free-form question (read-only)")
    c.add_argument("question")
    c.add_argument("--file", action="append", metavar="F", help="inline this file as context (repeatable)")
    c.add_argument("--out", metavar="PATH", help="also write the answer here")
    s = sub.add_parser("review-spec", help="blind review of a spec or design note")
    s.add_argument("spec")
    s.add_argument("--json", action="store_true", help="print one JSON object")
    rounds(s)
    r = sub.add_parser("review-code", help="blind review of the diff between base and head")
    r.add_argument("--spec", help="the spec this change implements, sent as context")
    rounds(r)
    diffs(r)
    v = sub.add_parser("verify", help="re-check that an earlier review's blocking findings were fixed")
    v.add_argument("review", help="the saved review file")
    diffs(v)
    b = sub.add_parser("build", help="let the second model build from a brief, in a worktree")
    b.add_argument("--prompt", required=True, metavar="BRIEF", help="the brief file")
    b.add_argument("--workdir", help="worktree to build in (default: the current one)")
    return p


def cli(cmd: str, argv: List[str]) -> int:
    args = _parser(cmd).parse_args(argv)
    try:
        project = config.require_project()
        if args.job == "consult":
            return _consult(project, args)
        if args.job == "build":
            return _build(project, args)
        return _review(project, args)
    except ToolFailure as exc:
        sys.stderr.write("fleet %s %s: %s\n" % (cmd, args.job, exc))
        return EXIT_FAILED
    except FleetError as exc:
        sys.stderr.write("fleet %s %s: refused: %s\n" % (cmd, args.job, exc))
        return EXIT_REFUSED


# --- consult autosave and retention -----------------------------------------

def _assistant_content(path, own: bool):
    """Content of each assistant row in the tail of a transcript, newest first. ``own`` is False
    for a parent session's transcript, where only the subagent's (sidechain) rows count."""
    try:
        with open(str(path), "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - 512 * 1024))
            rows = fh.read().decode("utf-8", errors="replace").splitlines()
    except (OSError, TypeError):
        return
    for line in reversed(rows):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("type") != "assistant" or not (own or row.get("isSidechain")):
            continue
        yield (row.get("message") or {}).get("content")


def _last_assistant_text(path, own: bool) -> str:
    """The last assistant text in the tail of a transcript."""
    for content in _assistant_content(path, own):
        text = content if isinstance(content, str) else "".join(
            b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")
        if text.strip():
            return text
    return ""


def _handback_text(path) -> str:
    """The report a subagent delivered through its hand-back tool, from its own transcript.

    Newer Claude Code has a subagent deliver its report as a tool call. Whatever it says after
    that is not the report, and the stop event fires once per such remark."""
    for content in _assistant_content(path, True):
        for block in reversed(content if isinstance(content, list) else []):
            if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") == REPORT_TOOL:
                message = (block.get("input") or {}).get("message")
                if isinstance(message, str) and message.strip():
                    return message
    return ""


def on_subagent_stop(ev):
    """Save a consult subagent's final message under ``consults/`` so it outlives the session's context."""
    kind = ev.agent_type or ""
    patterns = ev.cfg.get("second.autosave_agent_types", []) or []
    if not kind or not any(fnmatch.fnmatchcase(kind, str(p)) for p in patterns):
        return None
    own = ev.payload.get("agent_transcript_path")
    text = (_handback_text(own) if own else "") or ev.payload.get("last_assistant_message") or \
        _last_assistant_text(own or ev.payload.get("transcript_path"), bool(own))
    if not isinstance(text, str) or not text.strip():
        return None
    name = "agent-%s-%s.md" % (state.safe_name(kind), state.safe_name(ev.agent_id or _ts()))
    state.write_text(state.path(ev.project, "consults", name), _header("consult", {
        "when": state.stamp(), "agent_type": kind, "session": ev.session_id or "-"}) + text.strip() + "\n")
    return None


def prune(project, dry_run: bool = False) -> List[str]:
    """Delete review and consult files past ``second.retain_days`` and leftover review worktrees."""
    removed: List[str] = []
    cutoff = state.now() - float(project.cfg.get("second.retain_days", 30)) * 86400
    for sub in ("reviews", "consults"):
        folder = project.state_dir / sub
        for f in sorted(folder.iterdir()) if folder.is_dir() else []:
            if f.is_file() and f.stat().st_mtime < cutoff:
                removed.append("second: %s/%s" % (sub, f.name))
                if not dry_run:
                    with contextlib.suppress(OSError):
                        f.unlink()
    # a job still running owns its directories: only ones older than twice the timeout are leftovers
    stale = state.now() - 2 * 60 * float(project.cfg.get("second.timeout_minutes", 30))
    for sub, drop in (("tmp", lambda t: _drop_tree(project, t)),
                      ("jobs", lambda t: shutil.rmtree(str(t), ignore_errors=True))):
        folder = project.state_dir / "reviews" / sub
        for tree in sorted(folder.iterdir()) if folder.is_dir() else []:
            if tree.is_dir() and tree.stat().st_mtime < stale:
                removed.append("second: leftover reviews/%s/%s" % (sub, tree.name))
                if not dry_run:
                    drop(tree)
    return removed
