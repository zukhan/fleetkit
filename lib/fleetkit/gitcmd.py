"""One way to run git, shared by every module."""
from __future__ import annotations

import subprocess
from typing import List, Optional, Tuple

from . import FleetError


class GitError(FleetError):
    def __init__(self, args: List[str], rc: int, err: str):
        self.git_args, self.rc, self.err = args, rc, err
        super().__init__("git %s failed (%d): %s" % (" ".join(args), rc, err.strip() or "no output"))


def run(args: List[str], cwd, input: Optional[str] = None, env: Optional[dict] = None,
        timeout: Optional[float] = None) -> Tuple[int, str, str]:
    """Run ``git <args>`` in ``cwd``. Returns (exit code, stdout, stderr); never raises on failure."""
    try:
        proc = subprocess.run(["git", *args], cwd=str(cwd), input=input, env=env, timeout=timeout,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    except FileNotFoundError:
        return 127, "", "git is not installed or not on PATH"
    except subprocess.TimeoutExpired:
        return 124, "", "timed out after %ss" % timeout
    return proc.returncode, proc.stdout, proc.stderr


def git(args: List[str], cwd, **kw) -> str:
    """Run git and return stripped stdout. Raises GitError on a non-zero exit."""
    rc, out, err = run(args, cwd, **kw)
    if rc != 0:
        raise GitError(list(args), rc, err)
    return out.strip()


def ok(args: List[str], cwd, **kw) -> bool:
    return run(args, cwd, **kw)[0] == 0


def branch_exists(cwd, name: str) -> bool:
    return ok(["rev-parse", "--verify", "--quiet", "refs/heads/" + name], cwd)


def current_branch(cwd) -> Optional[str]:
    rc, out, _ = run(["symbolic-ref", "--quiet", "--short", "HEAD"], cwd)
    return out.strip() if rc == 0 else None


def is_tracked(cwd, path, timeout: Optional[float] = None) -> bool:
    return ok(["ls-files", "--error-unmatch", "--", str(path)], cwd, timeout=timeout)


def is_clean(cwd) -> bool:
    """No staged or unstaged changes to tracked files (untracked files are ignored)."""
    rc, out, _ = run(["status", "--porcelain", "--untracked-files=no"], cwd)
    return rc == 0 and not out.strip()


def worktrees(cwd, timeout: Optional[float] = None) -> List[dict]:
    """Every worktree of the repo: [{path, head, branch}] (branch is None when detached)."""
    rc, out, _ = run(["worktree", "list", "--porcelain"], cwd, timeout=timeout)
    items: List[dict] = []
    cur: dict = {}
    for line in out.splitlines() if rc == 0 else []:
        if line.startswith("worktree "):
            cur = {"path": line[9:], "head": None, "branch": None}
            items.append(cur)
        elif line.startswith("HEAD "):
            cur["head"] = line[5:]
        elif line.startswith("branch "):
            ref = line[7:]
            cur["branch"] = ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ref
    return items
