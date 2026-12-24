"""Shared fixtures: throwaway git repositories and synthetic hook payloads.

Nothing here touches a real Claude Code session, the network, or the
developer's git configuration.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from fleetkit import config, dispatch, hookio  # noqa: E402

_SCRUB = ("CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_PID", "CLAUDE_PROJECT_DIR",
          "CLAUDE_PLUGIN_ROOT",
          "FLEETKIT_SESSION_ID", "FLEETKIT_PROJECT", "FLEETKIT_DISABLE",
          "TMUX", "TMUX_PANE", "ITERM_SESSION_ID", "TERM_PROGRAM")


def git(cwd, *args):
    """Run git in ``cwd`` and return stdout. Raises on failure."""
    return subprocess.run(["git", *args], cwd=str(cwd), check=True, universal_newlines=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.strip()


def commit_file(cwd, name, text="x\n", message=None):
    """Write, add and commit one file. Returns the new commit sha."""
    p = Path(cwd) / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    git(cwd, "add", "--", name)
    git(cwd, "commit", "-q", "-m", message or "add %s" % name)
    return git(cwd, "rev-parse", "HEAD")


def write_transcript(path, tokens, extra_rows=0):
    """A minimal transcript whose latest usage row adds up to ``tokens``."""
    rows = [{"type": "user", "message": {"role": "user", "content": "hi"}}]
    for i in range(extra_rows + 1):
        rows.append({"type": "assistant", "message": {"role": "assistant", "content": [], "usage": {
            "input_tokens": 10, "cache_read_input_tokens": max(tokens - 30, 0),
            "cache_creation_input_tokens": 20, "output_tokens": 5}}})
    Path(path).write_text("".join(json.dumps(r) + "\n" for r in rows))
    return Path(path)


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    for var in _SCRUB:
        monkeypatch.delenv(var, raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("FLEETKIT_DRYRUN", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv("GIT_%s_NAME" % who, "Test")
        monkeypatch.setenv("GIT_%s_EMAIL" % who, "test@example.invalid")


@pytest.fixture
def repo(tmp_path):
    """A git repository on ``main`` with one commit and an empty fleet.toml (all defaults)."""
    r = tmp_path / "proj"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    (r / "fleet.toml").write_text("")
    (r / "README.md").write_text("hello\n")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "init")
    return Path(os.path.realpath(str(r)))


@pytest.fixture
def project(repo):
    return config.find_project(repo)


@pytest.fixture
def set_config(repo):
    """set_config(toml_text) rewrites fleet.toml in the primary clone and returns the new Project."""
    def _set(text):
        (repo / "fleet.toml").write_text(text)
        return config.find_project(repo)
    return _set


@pytest.fixture
def worktree(repo, tmp_path):
    """worktree(slug) adds a linked worktree on a new branch and returns its path."""
    def _add(slug):
        path = tmp_path / ("proj-" + slug)
        git(repo, "worktree", "add", "-q", str(path), "-b", slug)
        return Path(os.path.realpath(str(path)))
    return _add


def make_payload(event, cwd, session_id="s-test", **fields):
    payload = {"hook_event_name": event, "session_id": session_id, "cwd": str(cwd),
               "transcript_path": "", "permission_mode": "default"}
    payload.update(fields)
    return payload


@pytest.fixture
def event(repo):
    """event(name, cwd=None, **fields) builds a hookio.Event for calling one handler directly."""
    def _event(name, cwd=None, **fields):
        cwd = cwd or repo
        return hookio.Event(name, make_payload(name, cwd, **fields), config.find_project(cwd))
    return _event


@pytest.fixture
def hook(repo):
    """hook(name, cwd=None, **fields) runs the whole dispatcher and returns its output object or None."""
    def _hook(name, cwd=None, **fields):
        return dispatch.run(name, make_payload(name, cwd or repo, **fields))
    return _hook


def tool(name, **tool_input):
    """Payload fields for a PreToolUse or PostToolUse event."""
    return {"tool_name": name, "tool_input": tool_input}
