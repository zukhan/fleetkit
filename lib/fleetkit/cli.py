"""The ``fleet`` command: a table of subcommands, each imported only when used.

A command module exposes ``def cli(cmd: str, argv: list[str]) -> int`` and
builds its own argparse parser with ``prog=f"fleet {cmd}"``.
Exit codes: 0 success, 1 refused or failed, 2 usage.
"""
from __future__ import annotations

import importlib
import sys
from typing import List, Optional

from . import FleetError, __version__

# command -> (module, one-line help)
COMMANDS = {
    "init": ("setup", "opt a project in: write fleet.toml and the ledger files"),
    "doctor": ("setup", "check the install, the config and recent hook errors"),
    "ctx": ("ctx", "context autopilot: status, stage a handoff, record the floor"),
    "claim": ("claims", "claim, release and list lanes, roles and worktrees"),
    "wt": ("wt", "create, finish and sweep per-change worktrees"),
    "chief": ("inbox", "register this session as the chief, or show who is"),
    "inbox": ("inbox", "send a note to the chief, or read the inbox"),
    "mode": ("mode", "switch who builds: this model or the second model"),
    "sweep": ("sweep", "the chief's sweep: what changed since last time"),
    "land": ("land", "integrate a branch into the protected branch, with checks"),
    "issues": ("ledger", "the failure ledger: file, list, claim, fix, resolve"),
    "watch": ("watch", "run the tests on the protected branch when it moves"),
    "ask": ("second", "ask the second model: consult, review, verify, build"),
    "lint": ("tidy", "check the queue, decisions and for-human files"),
    "prune": ("tidy", "archive finished rows and delete expired state"),
    "hook": ("dispatch", "run a hook event by hand (JSON on stdin)"),
}


def usage() -> str:
    lines = ["usage: fleet <command> [options]", "", "commands:"]
    lines += ["  %-8s %s" % (name, text) for name, (_, text) in COMMANDS.items()]
    lines += ["", "`fleet <command> --help` describes one command."]
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(usage())
        return 0 if argv else 2
    if argv[0] in ("-V", "--version", "version"):
        print("fleetkit %s" % __version__)
        return 0
    cmd = argv[0]
    if cmd not in COMMANDS:
        sys.stderr.write("fleet: unknown command '%s'\n\n%s\n" % (cmd, usage()))
        return 2
    try:
        module = importlib.import_module("fleetkit." + COMMANDS[cmd][0])
        return int(module.cli(cmd, argv[1:]) or 0)
    except FleetError as exc:
        sys.stderr.write("fleet %s: %s\n" % (cmd, exc))
        return 1
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        return 0
