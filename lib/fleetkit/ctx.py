"""Context autopilot: measure, advise, hard stop, staged handoff, clear, resume.

State (all under ``ctx/`` in the state dir):
  <session-id>.json     floor, last advisory time, hard-stop time, the staged handoff
  term/<hash>.json      which session staged a handoff in this place (see
                        ``term_keys``). ``/clear`` starts a new session id, so the
                        fresh session finds the handoff by place, not by id.
  typer/<session>.json  result of the last detached typer run
  dryrun.log            what would have been typed under FLEETKIT_DRYRUN=1

A handoff moves staged -> typing -> consumed. A typer that finds the terminal
is no longer this session's puts it back to staged. See docs/context-autopilot.md.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import List, Optional

from . import FleetError, config, hookio, session, state, typers, usage
from .hookio import Event, Result

HANDOFF_TTL = 3600           # a staged handoff nobody resumed within the hour is dropped
SESSION_TTL = 7 * 86400
RETYPE_AFTER = 120           # seconds before another Stop may start the typer again
DRYRUN_LOG_MAX = 256 * 1024
RESUME_BUDGET = hookio.CONTEXT_CAP - 1000  # leave room for other SessionStart notes
GATED_TOOLS = ("Bash", "Agent", "Task", "SendMessage")
PLUGIN_ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = PLUGIN_ROOT / "templates" / "RESUME_STATE.md"
CONTRACT = (
    "fleetkit: this session was cleared and resumes from a checkpoint. Resume contract:\n"
    "1. Before your first tool call, restate the next actions from the checkpoint.\n"
    "2. Read only what the checkpoint lists under required reads.\n"
    "3. After those reads, run `fleet ctx floor` once.\n"
    "4. Tell the human anything the checkpoint marks for them.\n"
    "5. Do not redo or reopen decisions the checkpoint records as made.")
MANUAL = "fleetkit: a context handoff is staged. Type /clear to continue from the checkpoint."

_ENV_PREFIX = r"(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*"
_FLEET_CTX = re.compile(r"^" + _ENV_PREFIX + r"[\"']?(?:[^\s\"']*/)?fleet[\"']?\s+ctx(?:\s|$)")
_CD = re.compile(r"^cd\s+(?:\"[^\"]*\"|'[^']*'|\S+)$")
_SHELL_META = re.compile(r"[;|&`<>\n]|\$\(")


# ---------------------------------------------------------------- state

def _file(project, sid: str) -> Path:
    return state.path(project, "ctx", state.safe_name(sid) + ".json")


def _load(project, sid: str) -> dict:
    data = state.read_json(_file(project, sid), None)
    return data if isinstance(data, dict) else {}


def _save(project, sid: str, st: dict) -> None:
    st["session_id"] = sid
    st["updated_at"] = state.now()
    state.write_json(_file(project, sid), st)


def _term_env() -> dict:
    env = os.environ
    return {"tmux_pane": env.get("TMUX_PANE") or None, "tmux": env.get("TMUX") or None,
            "iterm_session": env.get("ITERM_SESSION_ID") or None,
            "program": env.get("TERM_PROGRAM") or None}


def term_keys(term: Optional[dict], host_pid, cwd) -> List[str]:
    """Every name for the place a session lives in, best first. Each survives ``/clear``.

    The Claude Code process id comes first: it is the session's own, even when a
    headless child inherits the terminal of whatever started it. Then the tmux
    pane, then the iTerm2 session. With none of those, the working directory
    (which two sessions can share: see the docs).
    """
    term = term or {}
    keys = []
    if host_pid:
        keys.append("pid:%s" % host_pid)
    if term.get("tmux_pane"):
        keys.append("tmux:%s:%s" % (str(term.get("tmux") or "").split(",")[0], term["tmux_pane"]))
    if term.get("iterm_session"):
        keys.append("iterm:" + str(term["iterm_session"]).split(":")[-1])
    return keys or ["dir:" + str(cwd)]


def term_key(term: Optional[dict], host_pid, cwd) -> str:
    """The key a handoff is staged under: the first of ``term_keys``."""
    return term_keys(term, host_pid, cwd)[0]


def _pointer(project, key: str) -> Path:
    name = hashlib.sha1(key.encode("utf-8")).hexdigest()[:20] + ".json"
    return state.path(project, "ctx", "term", name)


def _unlink(p) -> None:
    try:
        Path(p).unlink()
    except OSError:
        pass


def _drop(project, sid: str, st: dict) -> None:
    """Forget this session's handoff and the terminal pointer that leads to it."""
    handoff = st.pop("handoff", None)
    _save(project, sid, st)
    if isinstance(handoff, dict) and handoff.get("key"):
        ptr = _pointer(project, handoff["key"])
        if (state.read_json(ptr, None) or {}).get("session_id") == sid:
            _unlink(ptr)


def _handoff(project, sid: str, st: dict) -> Optional[dict]:
    """The handoff still waiting to be resumed, if any. An expired one is dropped here."""
    h = st.get("handoff")
    if not isinstance(h, dict) or h.get("state") not in ("staged", "typing"):
        return None
    if state.now() - float(h.get("staged_at") or 0) > HANDOFF_TTL:
        _drop(project, sid, st)
        return None
    return h


def lines(cfg, st: dict) -> tuple:
    """(soft line, hard line) for a session. 0 means that line is switched off."""
    soft = int(cfg.get("context.soft") or 0)
    hard = int(cfg.get("context.hard") or 0)
    lift = int(st.get("floor") or 0) + int(cfg.get("context.min_gain") or 0)
    if soft > 0:
        soft = max(soft, lift)
    if hard > 0 and st.get("floor"):
        hard = max(hard, lift)  # a hard line at or below the resume baseline would stop every session at once
    return max(soft, 0), max(hard, 0)


def sanitize_resume(text) -> str:
    """The one line that may be typed after /clear, or "" when it is not safe to type.

    The rule is ``typers.plain_line``: letters, digits, spaces and a short list
    of punctuation, at most 200 characters, and no leading / ! # & or -.
    """
    return typers.plain_line(text)


def _resume_choice(cfg, explicit=None) -> tuple:
    """(the line to type after /clear, a warning or ""). An unsafe line gives the built-in default."""
    default = config.DEFAULTS["context"]["resume_line"]
    source, value = "context.resume_line", cfg.get("context.resume_line")
    if explicit is not None:
        source, value = "--resume", explicit
    line = sanitize_resume(value)
    if line:
        return line, ""
    if not str(value or "").strip() and explicit is None:
        return default, ""  # nothing configured
    return default, ("warning: the %s line will not be typed, because it is not a plain line (at "
                     "most %d characters; only letters, digits, spaces and %s; no leading %s). The "
                     "built-in default is typed instead."
                     % (source, typers.PLAIN_MAX, " ".join(typers.PLAIN_PUNCT.strip()),
                        " ".join(typers.BAD_START)))


def _resume_line(cfg, explicit=None) -> str:
    return _resume_choice(cfg, explicit)[0]


def _k(tokens) -> str:
    return "%dk" % int(round(int(tokens) / 1000.0))


def template_path(project) -> Path:
    """The project's copy of the checkpoint template (written by `fleet init`), else the plugin's."""
    name = Path(str(project.cfg.get("ledgers.dir") or "")) / "RESUME_STATE.template.md"
    for root in (project.root, project.primary):
        if (Path(root) / name).is_file():
            return Path(root) / name
    return TEMPLATE


def _how(project) -> str:
    return ("fill in the template at %s, save it as RESUME_STATE.md in the worktree root, run "
            "`fleet ctx stage --checkpoint RESUME_STATE.md`, then end your turn"
            % template_path(project))


def _soft_text(project, tokens: int, soft: int, hard: int) -> str:
    stop = " Work stops at the hard line (%s)." % _k(hard) if hard else ""
    return ("fleetkit: context is at %s tokens, past the soft line (%s).%s Finish the current step "
            "soon. If more than a little work is left, checkpoint now: %s. The session is then "
            "cleared and resumes from the checkpoint." % (_k(tokens), _k(soft), stop, _how(project)))


def _hard_text(project, tokens: int, hard: int) -> str:
    return ("fleetkit: context is at %s tokens, past the hard line (%s). Stop the work and hand "
            "off: %s. Until the checkpoint is staged, Bash (except a plain `fleet ctx ...` "
            "command), Agent, Task and SendMessage are refused. Read, Write and Edit still work."
            % (_k(tokens), _k(hard), _how(project)))


def is_fleet_ctx(command) -> bool:
    """True for a plain ``fleet ctx ...`` command, optionally after ``cd <dir> &&``."""
    parts = [part.strip() for part in str(command or "").strip().split("&&")]
    if any(not part or _SHELL_META.search(part) for part in parts):
        return False
    return (bool(_FLEET_CTX.match(parts[-1]))
            and all(_CD.match(part) or _FLEET_CTX.match(part) for part in parts[:-1]))


# ---------------------------------------------------------------- hook handlers

def _on(ev: Event) -> bool:
    return bool(ev.cfg.get("context.enabled")) and not ev.is_subagent and bool(ev.session_id)


def _advise(ev: Event) -> Optional[Result]:
    tokens = usage.context_tokens(ev.payload)
    if tokens is None:
        return None
    project, sid = ev.project, ev.session_id
    soft, hard = lines(ev.cfg, {})
    if not (soft or hard) or tokens < min(x for x in (soft, hard) if x):
        return None  # the common case: no state file is read
    st = _load(project, sid)
    if _handoff(project, sid, st):
        return None  # already staged: let the session finish its turn
    soft, hard = lines(ev.cfg, st)
    if hard and tokens >= hard:
        if not st.get("hard_since"):
            st["hard_since"] = state.now()
            _save(project, sid, st)
        text = _hard_text(project, tokens, hard)
        if ev.name != "PreToolUse":
            return Result(context=[text])
        if ev.tool_name not in GATED_TOOLS:
            return None
        if ev.tool_name == "Bash" and is_fleet_ctx(ev.tool_input.get("command")):
            return None
        return Result(deny=text)
    if soft and tokens >= soft:
        cooldown = float(ev.cfg.get("context.cooldown_minutes") or 0) * 60
        if state.now() - float(st.get("advised_at") or 0) < cooldown:
            return None
        st["advised_at"] = state.now()
        _save(project, sid, st)
        return Result(context=[_soft_text(project, tokens, soft, hard)])
    return None


def on_pre_tool(ev: Event) -> Optional[Result]:
    return _advise(ev) if _on(ev) else None


def on_prompt(ev: Event) -> Optional[Result]:
    if not _on(ev):
        return None
    return _resume(ev, by_prompt=True) or _advise(ev)


def on_session_start(ev: Event) -> Optional[Result]:
    if not _on(ev) or ev.payload.get("source") != "clear":
        return None
    return _resume(ev, by_prompt=False)


def on_stop(ev: Event) -> Optional[Result]:
    if not _on(ev):
        return None
    project, sid = ev.project, ev.session_id
    st = _load(project, sid)
    h = _handoff(project, sid, st)
    if h and not Path(str(h.get("checkpoint"))).is_file():
        _drop(project, sid, st)  # the checkpoint was deleted after staging
        h = None
    if h:
        if ev.payload.get("background_tasks"):
            return None  # wait for a Stop with nothing still running
        if h["state"] == "typing" and state.now() - float(h.get("typed_at") or 0) < RETYPE_AFTER:
            return None
        return _start_clear(ev, st, h)
    if ev.payload.get("stop_hook_active"):
        return None  # this Stop already follows a block: never loop
    tokens = usage.context_tokens(ev.payload)
    hard = lines(ev.cfg, st)[1]
    if tokens is None or not hard or tokens < hard:
        return None
    if not st.get("hard_since"):
        st["hard_since"] = state.now()
        _save(project, sid, st)
    return Result(block=_hard_text(project, tokens, hard))


def _start_clear(ev: Event, st: dict, h: dict) -> Result:
    """Mark the handoff as typing and start the detached typer (or ask the human)."""
    project, sid = ev.project, ev.session_id
    rec = session.load(project, sid)
    term = h.get("term") or rec.get("term") or _term_env()
    pid = h.get("pid") or rec.get("host_pid") or typers.host_pid()
    kind, why = typers.choose(term, str(ev.cfg.get("context.typer") or "auto"), pid)
    h.update(state="typing", typed_at=state.now(), typer=kind or "none", typer_why=why)
    h.pop("typer_skipped", None)
    _save(project, sid, st)
    if kind is None:
        state.log(project, "ctx", "no typer for %s: %s" % (sid, why))
        return Result(system=[MANUAL])
    to_type = ["/clear", _resume_line(ev.cfg, h.get("resume"))]
    if state.dryrun():
        with open(str(state.path(project, "ctx", "dryrun.log")), "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"session_id": sid, "typer": kind, "lines": to_type}) + "\n")
    else:
        result = state.path(project, "ctx", "typer", state.safe_name(sid) + ".json")
        _unlink(result)
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(
            x for x in (str(Path(__file__).resolve().parents[1]), env.get("PYTHONPATH")) if x)
        delay = float(ev.cfg.get("context.type_delay", 3))
        subprocess.Popen(
            [sys.executable, "-m", "fleetkit.typers", "--kind", kind, "--term", json.dumps(term),
             "--pid", str(pid), "--delay", str(delay), "--guard", str(_file(project, sid)),
             "--result", str(result), "--log", str(state.path(project, "log", "ctx.log")),
             "--"] + to_type,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True, close_fds=True, env=env, cwd=str(project.root))
    return Result(system=["fleetkit: checkpoint staged. Typing /clear into this terminal (%s) in a "
                          "few seconds. If nothing happens, type /clear yourself." % kind])


# ---------------------------------------------------------------- resume

def _resume(ev: Event, by_prompt: bool) -> Optional[Result]:
    project, sid = ev.project, ev.session_id
    keys = term_keys(_term_env(), os.environ.get("CLAUDE_PID"), ev.cwd)
    # The first key is where a handoff is staged. The others find one staged without a process id.
    key = next((k for k in keys if _pointer(project, k).exists()), keys[0])
    own = _load(project, sid).get("handoff") or {}
    if not _pointer(project, key).exists() and own.get("state") not in ("staged", "typing"):
        return None  # nothing pending for this session or this terminal
    try:
        with state.lock(project, "ctx", timeout=5):
            return _consume(ev, key, by_prompt)
    except state.LockTimeout:
        return None


def _consume(ev: Event, key: str, by_prompt: bool) -> Optional[Result]:
    """Under the ctx lock: hand the pending handoff to this session, exactly once."""
    project, sid = ev.project, ev.session_id
    owner, st = sid, _load(project, sid)
    h = _handoff(project, sid, st)
    if h and by_prompt:
        if h["state"] != "typing":
            return None  # staged in this very session and no Stop yet: nothing to resume
        tokens, before = usage.context_tokens(ev.payload), h.get("tokens")
        if tokens is None or tokens * 2 >= (before or tokens):
            # Same session and the context is as large as before, or cannot be read:
            # the clear never ran, as far as anyone can tell.
            h["state"] = "staged"
            _save(project, sid, st)
            return Result(system=[MANUAL])
    if not h:
        ptr = _pointer(project, key)
        owner = (state.read_json(ptr, None) or {}).get("session_id")
        st = _load(project, owner) if owner and owner != sid else {}
        h = _handoff(project, owner, st) if st else None
        if not h or h.get("key") != key:
            _unlink(ptr)
            return None
        started = session.load(project, sid).get("started_at")
        if by_prompt and started is not None and started < float(h.get("staged_at") or 0):
            return None  # an older session that happens to share the terminal key: not the heir
    cap = int(ev.cfg.get("context.checkpoint_max_bytes") or 0) or 20000
    try:
        with open(str(h["checkpoint"]), "rb") as fh:
            body = fh.read(cap).decode("utf-8", errors="replace").strip()
    except (OSError, KeyError):
        body = ""
    h.update(state="consumed", consumed_by=sid, consumed_at=state.now())
    _save(project, owner, st)
    _unlink(_pointer(project, h.get("key") or key))
    fresh = st if owner == sid else _load(project, sid)
    for stale in ("floor", "floor_at", "advised_at", "hard_since"):
        fresh.pop(stale, None)
    fresh.update(resumed_from=owner, resumed_at=state.now(), checkpoint=h.get("checkpoint"))
    _save(project, sid, fresh)
    state.log(project, "ctx", "resume %s <- %s (%s)" % (sid, owner, h.get("checkpoint")))
    return Result(context=[_resume_text(h, body)])


def _resume_head(path) -> str:
    return "%s\n\nCheckpoint (%s):\n\n" % (CONTRACT, path)


def _resume_text(h: dict, body: str) -> str:
    path = h.get("checkpoint")
    if not body:
        return "%s\n\nThe checkpoint could not be read here. Read it first: %s" % (CONTRACT, path)
    head = _resume_head(path)
    room = RESUME_BUDGET - len(head)
    if len(body) > room:
        tail = "\n[cut here to fit; read the rest from the checkpoint file]"
        body = body[:max(room - len(tail), 0)].rstrip() + tail
    return head + body


# ---------------------------------------------------------------- commands

def _inside(real: Path, root) -> bool:
    try:
        real.relative_to(Path(root).resolve())
        return True
    except (ValueError, OSError):
        return False


def stage(project, sid: str, checkpoint, resume: Optional[str] = None) -> dict:
    """Validate a checkpoint file and record it as this session's handoff."""
    cfg = project.cfg
    path = Path(str(checkpoint)).expanduser()
    real = path.resolve()
    if not real.is_file():
        raise FleetError("checkpoint not found: %s" % checkpoint)
    data = real.read_bytes()
    cap = int(cfg.get("context.checkpoint_max_bytes") or 0) or 20000
    if not data.strip():
        raise FleetError("checkpoint is empty: %s (fill in %s)" % (checkpoint, template_path(project)))
    if len(data) > cap:
        raise FleetError("checkpoint is %d bytes; the limit is %d (context.checkpoint_max_bytes). "
                         "Keep decisions and next actions, cut the narrative." % (len(data), cap))
    if b"\x00" in data:
        raise FleetError("checkpoint is not a text file: %s" % checkpoint)
    if not any(_inside(real, root) for root in (project.root, project.primary, project.state_dir)):
        raise FleetError("checkpoint must be inside the project (%s) or the fleetkit state dir, "
                         "not %s" % (project.root, real))
    line, warning = _resume_choice(cfg, resume)
    notes = [warning] if warning else []
    room = RESUME_BUDGET - len(_resume_head(real))
    if len(data.decode("utf-8", errors="replace").strip()) > room:
        notes.append("note: only about the first %d characters of this checkpoint are put into the "
                     "resumed session, which is told to read the rest from the file. Put the next "
                     "actions first." % max(room, 0))
    rec = session.load(project, sid)
    term = rec.get("term") if any((rec.get("term") or {}).values()) else _term_env()
    pid = rec.get("host_pid") or os.environ.get("CLAUDE_PID")
    key = term_key(term, pid, rec.get("cwd") or project.root)
    # "pid" is the Claude Code process the typer must find alive in the terminal before it types.
    handoff = {"checkpoint": str(real), "resume": line, "staged_at": state.now(),
               "state": "staged", "key": key, "term": term, "pid": pid,
               "tokens": usage.from_transcript(rec.get("transcript_path"))}
    with state.lock(project, "ctx", timeout=10):
        st = _load(project, sid)
        st["handoff"] = handoff
        st.pop("hard_since", None)
        _save(project, sid, st)
        state.write_json(_pointer(project, key), {"session_id": sid, "key": key,
                                                  "staged_at": handoff["staged_at"]})
    return dict(handoff, notes=notes)


def cancel(project, sid: str) -> bool:
    with state.lock(project, "ctx", timeout=10):
        st = _load(project, sid)
        if not _handoff(project, sid, st):
            return False
        _drop(project, sid, st)
    return True


def set_floor(project, sid: str) -> int:
    """Record the current measurement as the post-resume floor. Returns the token count."""
    transcript = session.load(project, sid).get("transcript_path")
    tokens = usage.from_transcript(transcript)
    if tokens is None:
        raise FleetError("no usage found for session %s yet (transcript: %s). Run this again "
                         "after the next model turn." % (sid, transcript or "not recorded"))
    st = _load(project, sid)
    st.update(floor=tokens, floor_at=state.now())
    _save(project, sid, st)
    return tokens


def status(project, sid: Optional[str]) -> dict:
    st = _load(project, sid) if sid else {}
    rec = session.load(project, sid) if sid else {}
    h = _handoff(project, sid, st) if sid else None
    soft, hard = lines(project.cfg, st)
    tokens = usage.from_transcript(rec.get("transcript_path"))
    term = rec.get("term") if any((rec.get("term") or {}).values()) else _term_env()
    typer_file = project.state_dir / "ctx" / "typer" / (state.safe_name(sid or "_") + ".json")
    kind, why = typers.choose(term, str(project.cfg.get("context.typer") or "auto"),
                              rec.get("host_pid"))
    return {"session_id": sid, "enabled": bool(project.cfg.get("context.enabled")), "tokens": tokens,
            "floor": st.get("floor"), "soft_line": soft, "hard_line": hard,
            "hard_stop": bool(hard and tokens is not None and tokens >= hard and not h),
            "staged": bool(h), "handoff": h,
            "typer": kind, "typer_why": why,
            "last_typer_run": state.read_json(typer_file, None)}


def _session_arg(project, args) -> str:
    sid = args.session or session.current_id(None, project)
    if not sid:
        raise FleetError("cannot tell which session this is. Set FLEETKIT_SESSION_ID to the "
                         "session id, or pass --session <id>.")
    return sid


def cli(cmd: str, argv: List[str]) -> int:
    p = argparse.ArgumentParser(prog="fleet " + cmd, description="Context autopilot: see "
                                "docs/context-autopilot.md.")
    sub = p.add_subparsers(dest="verb", metavar="status|stage|floor|cancel")
    verbs = {name: sub.add_parser(name, help=text) for name, text in (
        ("status", "tokens in use, the floor, the soft and hard lines, staged or not"),
        ("stage", "record a checkpoint file as this session's handoff"),
        ("floor", "record the current context size as the post-resume floor"),
        ("cancel", "drop the staged handoff"))}
    for parser in verbs.values():
        parser.add_argument("--session", help="session id (default: this session)")
    verbs["status"].add_argument("--json", action="store_true")
    verbs["stage"].add_argument("--checkpoint", required=True, metavar="PATH")
    verbs["stage"].add_argument("--resume", metavar="LINE",
                                help="the one plain line typed after /clear (default: context.resume_line)")
    args = p.parse_args(argv)
    if not args.verb:
        p.print_usage(sys.stderr)
        return 2
    project = config.require_project()
    if args.verb == "status":
        info = status(project, args.session or session.current_id(None, project))
        if args.json:
            print(json.dumps(info, indent=2, sort_keys=True))
            return 0

        def show(n):
            return "unknown" if n is None else ("off" if not n else "%s (%d)" % (_k(n), n))

        h = info["handoff"]
        rows = [("session", info["session_id"] or "unknown (set FLEETKIT_SESSION_ID)"),
                ("autopilot", "on" if info["enabled"] else "off (context.enabled = false)"),
                ("tokens", show(info["tokens"])),
                ("floor", "not recorded" if not info["floor"] else show(info["floor"])),
                ("soft line", show(info["soft_line"])), ("hard line", show(info["hard_line"])),
                ("hard stop", "yes: stage a checkpoint" if info["hard_stop"] else "no"),
                ("handoff", "%s: %s" % (h["state"], h["checkpoint"]) if h else "none staged"),
                ("typer", info["typer"] or "none, the human types /clear: %s" % info["typer_why"])]
        last = info["last_typer_run"]
        if isinstance(last, dict) and not last.get("ok"):
            rows.append(("last typer", "failed: %s" % last.get("error")))
        print("\n".join("%-10s %s" % row for row in rows))
        return 0
    sid = _session_arg(project, args)
    if args.verb == "stage":
        h = stage(project, sid, args.checkpoint, args.resume)
        print("\n".join(["staged %s" % h["checkpoint"]] + h["notes"] + [
            "The session is cleared at its next stop and resumes with: %s" % h["resume"],
            "End your turn now."]))
    elif args.verb == "floor":
        tokens = set_floor(project, sid)
        soft = lines(project.cfg, _load(project, sid))[0]
        print("floor recorded: %s tokens. Soft line: %s." % (_k(tokens), _k(soft) if soft else "off"))
    else:
        print("handoff cancelled" if cancel(project, sid) else "nothing staged")
    return 0


def prune(project) -> List[str]:
    """Delete state for sessions not seen for 7 days, consumed handoffs and stale pointers."""
    removed: List[str] = []
    base = project.state_dir / "ctx"
    now = state.now()

    def remove(p: Path) -> None:
        _unlink(p)
        removed.append(str(p.relative_to(project.state_dir)))

    for p in sorted(base.glob("*.json")):
        st = state.read_json(p, None)
        st = st if isinstance(st, dict) else {}
        sid = st.get("session_id") or p.stem
        seen = max(float(st.get("updated_at") or 0),
                   float(session.load(project, sid).get("last_seen") or 0))
        h = st.get("handoff") if isinstance(st.get("handoff"), dict) else {}
        handed_on = h.get("state") == "consumed" and h.get("consumed_by") != sid
        if handed_on or now - (seen or p.stat().st_mtime) > SESSION_TTL:
            remove(p)
        elif h.get("state") == "consumed" or (h and now - float(h.get("staged_at") or 0) > HANDOFF_TTL):
            st.pop("handoff", None)
            state.write_json(p, st)
            removed.append("%s (handoff)" % p.relative_to(project.state_dir))
    for p in sorted(base.glob("term/*.json")):
        if now - float((state.read_json(p, None) or {}).get("staged_at") or 0) > HANDOFF_TTL:
            remove(p)
    for p in sorted(base.glob("typer/*.json")):
        if now - p.stat().st_mtime > SESSION_TTL:
            remove(p)
    log = base / "dryrun.log"
    if log.is_file() and log.stat().st_size > DRYRUN_LOG_MAX:
        remove(log)
    return removed
