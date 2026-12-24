"""Locate the project and load ``fleet.toml`` over ``DEFAULTS``.

``DEFAULTS`` is the configuration contract. ``templates/fleet.toml`` is the
same table with comments, and a test keeps the two identical.
"""
from __future__ import annotations

import copy
import os
from pathlib import Path
from typing import Any, Optional, Tuple

from . import FleetError

try:  # Python 3.11+
    import tomllib as _toml
except ImportError:  # pragma: no cover - exercised on 3.9 and 3.10
    from ._vendor import tomli as _toml

CONFIG_NAME = "fleet.toml"
_MISSING = object()


def loads(text: str) -> dict:
    """Parse TOML text. The one entry point: it works on tomllib and on the vendored tomli."""
    return _toml.loads(text)

DEFAULTS: dict = {
    "project": {
        "protected_branch": "main",
        "worktrees": True,
        "worktree_prefix": "",
        "remote": "origin",
    },
    "context": {
        "enabled": True,
        "soft": 150000,
        "hard": 300000,
        "min_gain": 100000,
        "cooldown_minutes": 10,
        "typer": "auto",
        "type_delay": 3,
        "checkpoint_max_bytes": 20000,
        "resume_line": "Resume from the injected checkpoint.",
    },
    "guards": {
        "destructive_delete": True,
        "primary_write": True,
        "primary_write_allow": [],
        "allowed_delete_roots": [],
        "protected_paths": [],
        "ask_human": "allow",
    },
    "agents": {
        "context_warn": 125000,
        "context_cap": 150000,
        "uncounted_tools": ["SubagentHandback", "ToolSearch"],
        "turn_caps": {
            "fleetkit:builder": 100,
            "fleetkit:mechanic": 30,
            "fleetkit:reviewer": 30,
        },
    },
    "claims": {"ttl_minutes": 120},
    "builder": {
        "route_guard": False,
        "route_paths": [],
        "route_max_lines": 10,
    },
    "sweep": {"quiet_hours": 2},
    "land": {
        "preflight": [],
        "preflight_timeout": 600,
        "lock_timeout": 1800,
        "secret_scan": "",
        "stop_the_line": "warn",
        "auto_push": False,
        "retain_days": 14,
    },
    "watch": {
        "test": "",
        "min_gap_minutes": 60,
        "timeout_minutes": 60,
        "bisect": True,
        "bisect_timeout_minutes": 240,
    },
    "second": {
        "preset": "codex",
        "command": "",
        "sandbox": "auto",
        "sandbox_writable": [],
        "timeout_minutes": 30,
        "max_input_bytes": 400000,
        "max_rounds": 2,
        "retain_days": 30,
        "prompts_dir": "",
        "autosave_agent_types": [],
        "models": {},
        "efforts": {},
        "presets": {},
    },
    "ledgers": {
        "dir": "fleet",
        "max_line": 400,
        "max_bytes": 60000,
        "decisions_keep_days": 30,
    },
    "memory": {
        "enabled": True,
        "index_max_lines": 150,
        "index_max_line_chars": 200,
    },
}


class Config:
    """Merged configuration with dotted lookup."""

    def __init__(self, data: dict, path: Optional[Path] = None, error: Optional[str] = None):
        self.data = data
        self.path = path
        self.error = error  # why fleet.toml was ignored or partly ignored, if it was

    def get(self, dotted: str, default: Any = _MISSING) -> Any:
        node: Any = self.data
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                if default is _MISSING:
                    raise KeyError(dotted)
                return default
            node = node[part]
        return node


def _merge(base: dict, over: dict, problems: list, prefix: str = "") -> dict:
    out = copy.deepcopy(base)
    for key, value in over.items():
        name = prefix + key
        if key in out and isinstance(out[key], dict):
            if isinstance(value, dict):
                out[key] = _merge(out[key], value, problems, name + ".")
            else:
                problems.append("%s must be a table" % name)
        elif key in out and value is not None and not isinstance(out[key], dict) \
                and type(out[key]) is not type(value) \
                and not (isinstance(out[key], (int, float)) and isinstance(value, (int, float))
                         and not isinstance(value, bool) and not isinstance(out[key], bool)):
            problems.append("%s must be %s" % (name, type(out[key]).__name__))
        else:
            out[key] = value  # unknown keys are kept: turn_caps and presets are open tables
    return out


def load(path: Path) -> Config:
    """Read one ``fleet.toml``. A broken file yields the defaults plus ``error``."""
    try:
        raw = loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:  # TOMLDecodeError is a ValueError
        return Config(copy.deepcopy(DEFAULTS), path, "%s: %s" % (path.name, exc))
    problems: list = []
    data = _merge(DEFAULTS, raw, problems)
    return Config(data, path, "; ".join(problems) or None)


class Project:
    def __init__(self, root: Path, primary: Path, common_dir: Optional[Path], cfg: Config):
        self.root = root
        self.primary = primary
        self.common_dir = common_dir
        self.cfg = cfg

    @property
    def state_dir(self) -> Path:
        if self.common_dir is not None:
            return self.common_dir / "fleetkit"
        return self.root / ".fleet"

    @property
    def configured(self) -> bool:
        return self.cfg.path is not None

    def is_primary(self, path) -> bool:
        """True when ``path`` belongs to the primary clone, not to a linked worktree."""
        p = Path(path)
        if not p.is_absolute():
            p = self.root / p
        p = Path(os.path.realpath(str(p)))
        for d in [p, *p.parents]:
            if (d / ".git").exists():
                return d == self.primary
        return False

    def __repr__(self) -> str:
        return "Project(root=%s, primary=%s)" % (self.root, self.primary)


def _git_layout(start: Path) -> Optional[Tuple[Path, Path]]:
    """(worktree root, git common dir) read straight from ``.git``: no subprocess."""
    for d in [start, *start.parents]:
        dot = d / ".git"
        if dot.is_dir():
            return d, dot
        if dot.is_file():
            try:
                first = dot.read_text(encoding="utf-8", errors="replace").strip().splitlines()[0]
            except (OSError, IndexError):
                return None
            if not first.startswith("gitdir:"):
                return None
            gitdir = Path(first[len("gitdir:"):].strip())
            if not gitdir.is_absolute():
                gitdir = d / gitdir
            gitdir = Path(os.path.realpath(str(gitdir)))
            common = gitdir
            pointer = gitdir / "commondir"
            if pointer.is_file():
                rel = pointer.read_text(encoding="utf-8", errors="replace").strip()
                common = Path(os.path.realpath(rel if os.path.isabs(rel) else str(gitdir / rel)))
            return d, common
    return None


def find_project(cwd=None, require_config: bool = True) -> Optional[Project]:
    """The project containing ``cwd``, or None when it has not opted in.

    ``fleet.toml`` is read from the primary clone only, so a config change
    takes effect when it lands on the protected branch.
    """
    start = Path(os.path.realpath(str(cwd or os.environ.get("FLEETKIT_PROJECT") or os.getcwd())))
    layout = _git_layout(start)
    if layout is not None:
        root, common = layout
        primary = common.parent if common.name == ".git" else root
    else:
        common = None
        root = next((d for d in [start, *start.parents] if (d / CONFIG_NAME).is_file()), None)
        if root is None:
            if require_config:
                return None
            root = start
        primary = root
    cfg_path = primary / CONFIG_NAME
    if cfg_path.is_file():
        cfg = load(cfg_path)
    elif require_config:
        return None
    else:
        cfg = Config(copy.deepcopy(DEFAULTS))
    return Project(root, primary, common, cfg)


def require_project(cwd=None) -> Project:
    """For CLI commands: the project, or a FleetError explaining how to opt in."""
    project = find_project(cwd)
    if project is None:
        raise FleetError("no %s found for this directory. Run `fleet init` in the project's "
                         "primary clone first." % CONFIG_NAME)
    return project
