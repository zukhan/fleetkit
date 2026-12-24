"""Type a line into the terminal a session runs in: tmux or iTerm2.

Claude Code gives a hook no way to clear a session, so the context autopilot
types ``/clear`` and one resume line the way a person would. ``ctx`` starts
this module as a detached child (``python3 -m fleetkit.typers``) so the Stop
hook returns at once.

Text and Enter are sent as two separate bursts with a pause between them.
A newline that arrives together with the text is taken by the input box as
pasted text, and the prompt then sits there unsubmitted.

Whatever sits at the target prompt runs what is typed, so nothing is typed on
the strength of an inherited variable alone. ``TMUX_PANE`` and
``ITERM_SESSION_ID`` are inherited by every program started from a pane. A
typer is chosen only when the terminal is shown to host the Claude Code
process (``owned``), the check is repeated right before each line together
with a liveness check (``still_ours``), and only ``/clear`` or a plain line
(``plain_line``) is ever typed.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import unicodedata
from typing import Callable, List, Optional, Tuple

from . import state

MAX_LINE = 500
PLAIN_MAX = 200     # longest line that may be typed as a prompt
PLAIN_PUNCT = " .,:'\"()_-/=+@%"  # besides letters and digits, all a typed line may contain
BAD_START = "/!#&-"  # a slash command, a shell command, a memory edit, a background task, an option
CLEAR = "/clear"    # the one line that is typed although it starts with a slash
STEP_TIMEOUT = 60   # seconds one tmux or osascript call may take while typing
CHECK_TIMEOUT = 5   # seconds one ownership check command may take
MAX_HOPS = 64       # parent processes walked before giving up
SENT, NOTHING, PARTIAL = "sent", "nothing", "partial"
ENTER_PAUSE = 1.0   # seconds between the text and Enter
RETRY_PAUSE = 5.0   # seconds before a failed line is tried again
KINDS = ("tmux", "iterm")
HEADLESS_ENV = "CLAUDE_CODE_ENTRYPOINT"

_ITERM_SCRIPT = """\
on run argv
  set theId to item 1 of argv
  set theLine to item 2 of argv
  if application "iTerm2" is not running then error "iTerm2 is not running"
  tell application "iTerm2"
    repeat with w in windows
      repeat with t in tabs of w
        repeat with s in sessions of t
          if (unique id of s) is theId then
            tell s to write text theLine newline NO
            delay 1
            try
              tell s to write text ""
            on error
              return "partial"
            end try
            return "ok"
          end if
        end repeat
      end repeat
    end repeat
  end tell
  error "session not found"
end run
"""

_ITERM_TTY_SCRIPT = """\
on run argv
  set theId to item 1 of argv
  if application "iTerm2" is not running then error "iTerm2 is not running"
  tell application "iTerm2"
    repeat with w in windows
      repeat with t in tabs of w
        repeat with s in sessions of t
          if (unique id of s) is theId then return (tty of s)
        end repeat
      end repeat
    end repeat
  end tell
  error "session not found"
end run
"""


def clean_line(text) -> str:
    """One printable line: the first line only, no control characters, at most MAX_LINE long."""
    rows = str(text or "").strip().splitlines()
    line = rows[0].replace("\t", " ") if rows else ""
    line = "".join(c for c in line if not unicodedata.category(c).startswith("C"))
    return " ".join(line.split())[:MAX_LINE].strip()


def plain_line(text) -> str:
    """The cleaned line when it is safe to type as a prompt, else "".

    Safe means: at most PLAIN_MAX characters, only letters, digits, spaces and
    PLAIN_PUNCT, and a first character that is not in BAD_START. Nothing a
    shell or the input box treats as an operator gets through, so a line that
    lands at the wrong prompt cannot chain, substitute or redirect.
    """
    line = clean_line(text)
    if not line or len(line) > PLAIN_MAX or line[0] in BAD_START:
        return ""
    return line if all(c.isalnum() or c in PLAIN_PUNCT for c in line) else ""


def headless(env=None) -> bool:
    """True when Claude Code says this session has no input box of its own.

    A headless run (``claude -p`` or an SDK client) sets ``CLAUDE_CODE_ENTRYPOINT``
    to a value that starts with ``sdk``. It still inherits the terminal variables
    of whatever started it, so typing there would land in someone else's pane.
    Without the variable (older versions) the session counts as interactive.
    """
    env = os.environ if env is None else env
    return str(env.get(HEADLESS_ENV) or "").strip().lower().startswith("sdk")


def _capture(argv: List[str], stdin_text: Optional[str] = None,
             timeout: float = STEP_TIMEOUT) -> Optional[str]:
    """Run a command. Its stdout when it exits 0, else None."""
    try:
        done = subprocess.run(argv, input=stdin_text, universal_newlines=True, timeout=timeout,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              **({} if stdin_text is not None else {"stdin": subprocess.DEVNULL}))
    except (OSError, subprocess.SubprocessError):
        return None
    return (done.stdout or "") if done.returncode == 0 else None


def _check(argv: List[str], stdin_text: Optional[str] = None) -> Optional[str]:
    """The command runner of the ownership checks: ``_capture`` with a short timeout."""
    return _capture(argv, stdin_text, timeout=CHECK_TIMEOUT)


def _run(argv: List[str], stdin_text: Optional[str] = None) -> bool:
    return _capture(argv, stdin_text) is not None


# ---------------------------------------------------------------- ownership checks
# Each check takes its command runner, ``run(argv, stdin_text=None) -> stdout or None``,
# so tests can stand in for ps, tmux and osascript.

def _pid(value) -> Optional[int]:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if number > 1 else None


def host_pid(env=None) -> Optional[int]:
    """The Claude Code process: ``CLAUDE_PID``, else the parent of this process."""
    env = os.environ if env is None else env
    return _pid(env.get("CLAUDE_PID")) or _pid(os.getppid())


def parent_pid(pid, run: Callable) -> Optional[int]:
    return _pid(run(["ps", "-o", "ppid=", "-p", str(pid)]))


def descends_from(pid, ancestor, run: Callable) -> bool:
    """True when ``ancestor`` is ``pid`` itself or one of its parent processes."""
    pid, ancestor = _pid(pid), _pid(ancestor)
    for _ in range(MAX_HOPS):
        if pid is None or ancestor is None:
            return False
        if pid == ancestor:
            return True
        pid = parent_pid(pid, run)
    return False


def _tmux_base(term: dict) -> List[str]:
    socket = str(term.get("tmux") or "").split(",")[0]
    # Name the server, so the right one answers even if TMUX is not in our environment.
    return ["tmux", "-S", socket] if socket else ["tmux"]


def tmux_pane_pid(term: dict, run: Callable) -> Optional[int]:
    """The root process of the pane, as tmux reports it."""
    return _pid(run(_tmux_base(term) + ["display-message", "-p", "-t", str(term.get("tmux_pane")),
                                        "#{pane_pid}"]))


def _tty(text) -> str:
    """A tty name without ``/dev/``. "" for none ("??" or "-" in ps output)."""
    name = str(text or "").strip()
    name = name[len("/dev/"):] if name.startswith("/dev/") else name
    return name if name.strip("?-") else ""


def process_tty(pid, run: Callable) -> str:
    """The controlling tty of a process."""
    return _tty(run(["ps", "-o", "tty=", "-p", str(pid)]))


def _iterm_id(term: dict) -> str:
    return str(term.get("iterm_session") or "").split(":")[-1]  # "w0t0p0:<unique id>"


def iterm_tty(term: dict, run: Callable) -> str:
    """The tty of the iTerm2 session with the recorded id, as iTerm2 reports it."""
    return _tty(run(["osascript", "-", _iterm_id(term)], _ITERM_TTY_SCRIPT))


def owned(kind: str, term: dict, pid, run: Optional[Callable] = None) -> Tuple[bool, str]:
    """(True, "") when the terminal named by ``term`` hosts process ``pid``, else (False, why not).

    tmux: the pane's root process is ``pid`` or one of its parents. iTerm2:
    ``TERM_PROGRAM`` is ``iTerm.app``, there is no tmux pane, and the session
    with the recorded id reports the tty ``pid`` runs on. A check that cannot
    be made counts as failed.
    """
    run = run or _check
    term = term or {}
    pid = _pid(pid)
    if pid is None:
        return False, "the Claude Code process id is not known"
    if kind == "tmux":
        pane = term.get("tmux_pane")
        if not pane:
            return False, "TMUX_PANE is not set"
        root = tmux_pane_pid(term, run)
        if root is None:
            return False, "tmux did not report a process for pane %s" % pane
        if not descends_from(pid, root, run):
            return False, "process %d does not run inside tmux pane %s" % (pid, pane)
        return True, ""
    if kind == "iterm":
        if term.get("tmux_pane"):
            return False, "the session runs in a tmux pane"
        if term.get("program") != "iTerm.app":
            return False, "TERM_PROGRAM is %s, not iTerm.app" % (term.get("program") or "not set")
        if not _iterm_id(term):
            return False, "ITERM_SESSION_ID is not set"
        mine = process_tty(pid, run)
        if not mine:
            return False, "process %d has no terminal of its own" % pid
        theirs = iterm_tty(term, run)
        if not theirs:
            return False, "iTerm2 did not report a terminal for the recorded session"
        if mine != theirs:
            return False, ("process %d runs on %s, but the recorded iTerm2 session is %s"
                           % (pid, mine, theirs))
        return True, ""
    return False, "unknown typer %s" % kind


def alive(pid, run: Optional[Callable] = None) -> bool:
    """True when process ``pid`` exists and is running: not a zombie and not suspended."""
    pid = _pid(pid)
    if pid is None:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    stat = str((run or _check)(["ps", "-o", "stat=", "-p", str(pid)]) or "").strip()
    return bool(stat) and stat[0] not in "ZTt"


def still_ours(kind: str, term: dict, pid, run: Optional[Callable] = None) -> str:
    """"" when ``pid`` is alive and the terminal still hosts it, else why nothing may be typed."""
    if _pid(pid) is None:
        return "the Claude Code process id is not known"
    if not alive(pid, run):
        return "process %s has exited or is suspended" % pid
    return owned(kind, term, pid, run)[1]


def choose(term: dict, preference: str = "auto", pid=None, env=None,
           run: Optional[Callable] = None) -> Tuple[Optional[str], str]:
    """Which typer may type into this terminal: ("tmux" or "iterm", "") or (None, why not).

    tmux when the session has a tmux pane and that pane hosts the Claude Code
    process. Otherwise iTerm2 on macOS when ``TERM_PROGRAM`` is ``iTerm.app``
    and the recorded iTerm2 session is on the process's tty. ``pid`` defaults
    to ``host_pid``. A headless session never gets a typer.
    """
    term = term or {}
    env = os.environ if env is None else env
    want = str(preference or "auto").strip().lower()
    want = "iterm" if want == "iterm2" else want
    if want == "none":
        return None, 'context.typer is "none"'
    if want not in ("auto",) + KINDS:
        return None, "context.typer is %s, which is not auto, tmux, iterm or none" % want
    if headless(env):
        return None, "this session is headless (no input box)"
    pid = _pid(pid) or host_pid(env)
    if term.get("tmux_pane"):
        if want == "iterm":
            return None, "the session runs in a tmux pane and context.typer is iterm"
        if not shutil.which("tmux"):
            return None, "tmux is not on PATH"
        ok, why = owned("tmux", term, pid, run)
        return ("tmux", "") if ok else (None, why)
    if want == "tmux":
        return None, "TMUX_PANE is not set and context.typer is tmux"
    if term.get("program") != "iTerm.app" or not term.get("iterm_session"):
        return None, ("TMUX_PANE is not set and TERM_PROGRAM is %s, not iTerm.app"
                      % (term.get("program") or "not set"))
    if sys.platform != "darwin" or not shutil.which("osascript"):
        return None, "typing into iTerm2 needs macOS and osascript"
    ok, why = owned("iterm", term, pid, run)
    return ("iterm", "") if ok else (None, why)


def available(term: dict, preference: str = "auto", pid=None,
              run: Optional[Callable] = None) -> Optional[str]:
    """The typer ``choose`` picks, or None."""
    return choose(term, preference, pid, run=run)[0]


# ---------------------------------------------------------------- typing

def _tmux(term: dict, text: str) -> str:
    base = _tmux_base(term)
    pane = str(term["tmux_pane"])
    if not _run(base + ["send-keys", "-t", pane, "-l", "--", text]):
        return NOTHING
    for _ in range(3):  # the text is in the box now: only Enter may be repeated
        time.sleep(ENTER_PAUSE)
        if _run(base + ["send-keys", "-t", pane, "Enter"]):
            return SENT
    return PARTIAL


def _iterm(term: dict, text: str) -> str:
    out = _capture(["osascript", "-", _iterm_id(term), text], _ITERM_SCRIPT)
    if out is None:
        return NOTHING
    return PARTIAL if "partial" in out else SENT


def send_line(kind: str, term: dict, text: str) -> str:
    """Type ``text`` and press Enter in the terminal described by ``term``.

    SENT when both went out, NOTHING when nothing reached the terminal, PARTIAL
    when the text is in the input box and Enter is not. A PARTIAL line must
    not be typed again: the box would then hold it twice.

    Only ``/clear`` and a line that passes ``plain_line`` are typed. This
    function does not check who owns the terminal: see ``still_ours``.
    """
    text = clean_line(text)
    term = term or {}
    if kind not in KINDS or headless() or not (text == CLEAR or plain_line(text)):
        return NOTHING
    if state.dryrun():
        return SENT
    if kind == "tmux":
        return _tmux(term, text) if term.get("tmux_pane") else NOTHING
    return _iterm(term, text) if term.get("iterm_session") else NOTHING


def type_line(kind: str, term: dict, text: str) -> bool:
    """``send_line`` as a yes or no: True when the text and Enter were both sent."""
    return send_line(kind, term, text) == SENT


def _guard_ok(path: Optional[str], first: bool) -> bool:
    """With ``--guard``, type only while the handoff in that state file still expects it.

    The first line (``/clear``) needs state "typing". Later lines also accept
    "consumed", which is what the fresh session's SessionStart leaves behind.
    """
    if not path:
        return True
    data = state.read_json(path, None)
    handoff = data.get("handoff") if isinstance(data, dict) else None
    current = handoff.get("state") if isinstance(handoff, dict) else None
    return current == "typing" or (not first and current == "consumed")


def _skipped(guard: Optional[str], log: Optional[str], message: str) -> None:
    """Typing was skipped: put a handoff that still says "typing" back to "staged" and log one line.

    A staged handoff is found by the next session start and tried again at the next Stop.
    """
    if guard:
        data = state.read_json(guard, None)
        handoff = data.get("handoff") if isinstance(data, dict) else None
        if isinstance(handoff, dict) and handoff.get("state") == "typing":
            handoff.update(state="staged", typer_skipped=message)
            try:
                state.write_json(guard, data)
            except OSError:
                pass
    if log:
        try:
            with open(log, "a", encoding="utf-8") as fh:
                fh.write("%s typer: %s\n" % (state.stamp(), message))
        except OSError:
            pass


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="python3 -m fleetkit.typers",
                                description="Type lines into a terminal, one after another.")
    p.add_argument("--kind", required=True, choices=KINDS)
    p.add_argument("--term", required=True,
                   help="JSON object: tmux_pane, tmux, iterm_session, program")
    p.add_argument("--pid", help="the Claude Code process the terminal must host. Without it "
                                 "nothing is typed.")
    p.add_argument("--delay", type=float, default=3.0, help="seconds to wait before each line")
    p.add_argument("--retries", type=int, default=2, help="extra attempts for a line that was not sent")
    p.add_argument("--guard", help="session state file: stand down if its handoff moved on")
    p.add_argument("--result", help="write a JSON result to this file")
    p.add_argument("--log", help="append one line to this file when typing is skipped")
    p.add_argument("lines", nargs="+")
    args = p.parse_args(argv)
    try:
        term = json.loads(args.term)
    except ValueError:
        term = None
    if not isinstance(term, dict):
        p.error("--term must be a JSON object")
    typed, error = 0, ""
    for index, line in enumerate(args.lines):
        time.sleep(max(args.delay, 0))
        if not _guard_ok(args.guard, index == 0):
            error = "stood down: the handoff changed before line %d was typed" % (index + 1)
            break
        status = NOTHING
        for attempt in range(max(args.retries, 0) + 1):
            if attempt:
                time.sleep(RETRY_PAUSE)
            # A dry run types nothing, so there is no terminal to protect.
            why = "" if state.dryrun() else still_ours(args.kind, term, args.pid)
            if why:
                error = "skipped: line %d was not typed: %s" % (index + 1, why)
                _skipped(args.guard, args.log, error)
                break
            status = send_line(args.kind, term, line)
            if status != NOTHING:
                break  # sent, or the text went out without Enter: never type it twice
        if error:
            break
        if status != SENT:
            error = ("line %d was typed with %s but Enter could not be sent" if status == PARTIAL
                     else "could not type line %d with %s") % (index + 1, args.kind)
            break
        typed += 1
    if args.result:
        try:
            state.write_json(args.result, {"ok": not error, "typed": typed, "lines": len(args.lines),
                                           "kind": args.kind, "error": error, "at": state.now()})
        except OSError:
            pass
    if error:
        sys.stderr.write(error + "\n")
    return 1 if error else 0


if __name__ == "__main__":
    sys.exit(main())
