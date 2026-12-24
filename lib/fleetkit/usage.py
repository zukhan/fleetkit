"""How full a context window is, from a transcript file or a hook payload.

Context in use = input_tokens + cache_read_input_tokens + cache_creation_input_tokens
of the latest usage row. Output tokens are not counted: they become input on the next turn.

The transcript is the working source of used tokens. A hook payload's
``context_window`` object carries the window's size (``context_window_size``)
and no usage. If a payload does carry ``current_usage`` there, it is used first.
"""
from __future__ import annotations

import json
import os
from typing import Optional

_KEYS = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
TAIL_BYTES = 512 * 1024


def _total(usage) -> Optional[int]:
    if not isinstance(usage, dict):
        return None
    total = 0
    for key in _KEYS:
        try:
            total += int(usage.get(key) or 0)
        except (TypeError, ValueError):
            pass
    return total or None


def _window(payload) -> dict:
    window = payload.get("context_window") if isinstance(payload, dict) else None
    return window if isinstance(window, dict) else {}


def from_payload(payload: dict) -> Optional[int]:
    """Tokens from ``context_window.current_usage``. None when the payload has no usage there,
    which is the normal case: hook payloads carry only the window's size."""
    return _total(_window(payload).get("current_usage"))


def from_transcript(path, include_sidechain: bool = False, tail_bytes: int = TAIL_BYTES) -> Optional[int]:
    """Tokens from the newest usage row in the tail of a transcript (JSON lines)."""
    if not path:
        return None
    try:
        with open(str(path), "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - tail_bytes))
            chunk = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    lines = chunk.splitlines()
    if size > tail_bytes:
        lines = lines[1:]  # the first line is probably cut in half
    for line in reversed(lines):
        if '"usage"' not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or (row.get("isSidechain") and not include_sidechain):
            continue
        message = row.get("message")
        total = _total(message.get("usage") if isinstance(message, dict) else None)
        if total:
            return total
    return None


def context_tokens(payload: dict) -> Optional[int]:
    """Tokens in use for the session this payload belongs to: usage in the payload when it has
    any, otherwise the newest usage row of the transcript at ``transcript_path``."""
    path = payload.get("transcript_path") if isinstance(payload, dict) else None
    return from_payload(payload) or from_transcript(path)


def window_size(payload: dict) -> Optional[int]:
    """The window's size in tokens, from ``context_window.context_window_size``, or None."""
    size = _window(payload).get("context_window_size")
    try:
        size = 0 if isinstance(size, bool) else int(size or 0)
    except (TypeError, ValueError):
        return None
    return size if size > 0 else None
