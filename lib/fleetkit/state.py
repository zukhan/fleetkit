"""Runtime state: paths, atomic writes, JSON helpers, locks, logging.

Everything lives under ``project.state_dir``. A module writes only inside its
own subdirectory (see docs/ARCHITECTURE.md).
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from . import FleetError

LOG_MAX_BYTES = 256 * 1024
NAME_MAX = 120  # longest name safe_name returns; file systems stop at 255 bytes


class LockTimeout(FleetError):
    pass


def dryrun() -> bool:
    """True when FLEETKIT_DRYRUN asks for a dry run: any value except empty, 0, false, no, off."""
    return os.environ.get("FLEETKIT_DRYRUN", "").strip().lower() not in ("", "0", "false", "no", "off")


def now() -> float:
    return time.time()


def stamp(ts: float = None) -> str:
    """UTC timestamp for logs and ledgers, to the second."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now() if ts is None else ts))


def safe_name(text: str) -> str:
    """A string that is safe as one file name component, at most NAME_MAX characters long."""
    out = "".join(c if (c.isalnum() or c in "-_.") else "_" for c in str(text))
    out = out.strip(".") or "_"
    if len(out) > NAME_MAX:  # keep long names apart, and under the file system's limit with a suffix
        digest = hashlib.sha1(str(text).encode("utf-8", "replace")).hexdigest()[:12]
        out = out[:NAME_MAX - 13].rstrip(".") + "-" + digest
    return out


def path(project, *parts: str) -> Path:
    """A path inside the state dir. Parent directories are created."""
    p = project.state_dir.joinpath(*parts)
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def read_json(p, default: Any = None) -> Any:
    try:
        with open(p, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def write_text(p, text: str) -> None:
    """Atomic: write a temp file beside the target, then rename over it."""
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + p.name + ".", dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, str(p))
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def write_json(p, obj: Any) -> None:
    write_text(p, json.dumps(obj, indent=2, sort_keys=True) + "\n")


def create_exclusive(p, obj: Any) -> bool:
    """Create ``p`` holding ``obj`` only if it does not exist. False when it does."""
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, indent=2, sort_keys=True) + "\n")
    return True


def _try_lock(fd: int) -> bool:
    try:
        import fcntl
    except ImportError:  # Windows
        import msvcrt
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock(fd: int) -> None:
    with contextlib.suppress(Exception):
        try:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_UN)
        except ImportError:
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


@contextlib.contextmanager
def lock(project, name: str, timeout: float = None):
    """Exclusive lock shared by every worktree. Blocks; raises LockTimeout after ``timeout`` s."""
    p = path(project, "locks", safe_name(name) + ".lock")
    fd = os.open(str(p), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        deadline = None if timeout is None else now() + timeout
        while not _try_lock(fd):
            if deadline is not None and now() >= deadline:
                raise LockTimeout("another fleet command holds the '%s' lock" % name)
            time.sleep(0.1)
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


def log(project, name: str, message: str) -> None:
    """Append one line to ``<state>/log/<name>.log``. Never raises."""
    try:
        p = path(project, "log", safe_name(name) + ".log")
        with contextlib.suppress(OSError):
            if p.stat().st_size > LOG_MAX_BYTES:
                os.replace(str(p), str(p) + ".1")
        with open(p, "a", encoding="utf-8") as fh:
            fh.write("%s %s\n" % (stamp(), message.rstrip()))
    except Exception:
        pass
