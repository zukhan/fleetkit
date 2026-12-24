import json

from conftest import write_transcript
from fleetkit import usage


def row(tokens, **extra):
    data = {"type": "assistant", "message": {"role": "assistant", "content": [], "usage": {
        "input_tokens": 1, "cache_read_input_tokens": tokens - 3, "cache_creation_input_tokens": 2,
        "output_tokens": 999}}}
    data.update(extra)
    return json.dumps(data) + "\n"


def test_payload_usage_counts_input_and_cache_but_not_output():
    payload = {"context_window": {"context_window_size": 200000, "current_usage": {
        "input_tokens": 100, "cache_read_input_tokens": 5000, "cache_creation_input_tokens": 20,
        "output_tokens": 7000}}}
    assert usage.from_payload(payload) == 5120
    assert usage.context_tokens(payload) == 5120
    assert usage.window_size(payload) == 200000


def test_payload_without_usage_is_unknown():
    for payload in ({}, None, {"context_window": "full"}, {"context_window": {}},
                    {"context_window": {"current_usage": None}},
                    {"context_window": {"current_usage": {"input_tokens": 0}}}):
        assert usage.from_payload(payload) is None
        assert usage.window_size(payload) is None
        assert usage.context_tokens(payload) is None
    assert usage.window_size({"context_window": {"context_window_size": "big"}}) is None


def test_live_payload_carries_only_the_window_size(tmp_path):
    """What a hook payload really holds: the size of the window and no usage. Tokens come from the transcript."""
    path = write_transcript(tmp_path / "t.jsonl", 64000)
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "transcript_path": str(path),
               "context_window": {"context_window_size": 1000000}}
    assert usage.from_payload(payload) is None
    assert usage.window_size(payload) == 1000000
    assert usage.context_tokens(payload) == 64000
    assert usage.context_tokens({"context_window": {"context_window_size": 1000000}}) is None


def test_richer_payload_fields_are_still_read(tmp_path):
    path = write_transcript(tmp_path / "t.jsonl", 64000)
    payload = {"transcript_path": str(path), "context_window": {
        "context_window_size": 200000, "used_percentage": 40,
        "current_usage": {"input_tokens": 500, "cache_read_input_tokens": 80000}}}
    assert usage.from_payload(payload) == 80500
    assert usage.context_tokens(payload) == 80500
    assert usage.window_size(payload) == 200000
    payload["context_window"]["current_usage"] = {"input_tokens": "many"}  # unusable: the transcript answers
    assert usage.context_tokens(payload) == 64000


def test_window_size_accepts_only_a_positive_number():
    def size(value):
        return usage.window_size({"context_window": {"context_window_size": value}})
    assert size(200000) == 200000 and size(200000.0) == 200000 and size("200000") == 200000
    for bad in (0, -5, True, None, "", "big", [200000], {"n": 1}):
        assert size(bad) is None
    for payload in ("text", ["context_window"], 7):
        assert usage.window_size(payload) is None
        assert usage.from_payload(payload) is None
        assert usage.context_tokens(payload) is None


def test_transcript_newest_row_wins(tmp_path):
    path = write_transcript(tmp_path / "t.jsonl", 123456, extra_rows=3)
    assert usage.from_transcript(path) == 123456
    with open(str(path), "a") as fh:
        fh.write(row(200000))
        fh.write(json.dumps({"type": "user", "message": {"role": "user", "content": "more"}}) + "\n")
    assert usage.from_transcript(str(path)) == 200000
    assert usage.context_tokens({"transcript_path": str(path)}) == 200000


def test_payload_usage_is_preferred_over_the_transcript(tmp_path):
    path = write_transcript(tmp_path / "t.jsonl", 50000)
    payload = {"transcript_path": str(path),
               "context_window": {"current_usage": {"input_tokens": 70000}}}
    assert usage.context_tokens(payload) == 70000


def test_subagent_rows_are_skipped_unless_asked_for(tmp_path):
    path = tmp_path / "t.jsonl"
    path.write_text(row(40000) + row(900000, isSidechain=True))
    assert usage.from_transcript(path) == 40000
    assert usage.from_transcript(path, include_sidechain=True) == 900000


def test_missing_broken_or_empty_transcripts_are_unknown(tmp_path):
    assert usage.from_transcript(None) is None
    assert usage.from_transcript("") is None
    assert usage.from_transcript(tmp_path / "missing.jsonl") is None
    assert usage.from_transcript(tmp_path) is None  # a directory
    path = tmp_path / "t.jsonl"
    path.write_text("")
    assert usage.from_transcript(path) is None
    path.write_text('{"usage" broken\n["usage"]\n{"message": "usage"}\n{"message": {"usage": 5}}\n')
    assert usage.from_transcript(path) is None
    path.write_text(row(3000) + '{"usage" broken\n')
    assert usage.from_transcript(path) == 3000


def test_only_the_tail_is_read(tmp_path):
    path = tmp_path / "t.jsonl"
    filler = json.dumps({"type": "user", "message": {"content": "x" * 400}}) + "\n"
    path.write_text(row(111111) + filler * 20 + row(222222) + filler * 3)
    assert usage.from_transcript(path, tail_bytes=2500) == 222222
    assert usage.from_transcript(path, tail_bytes=1000) is None  # the newest usage row is out of reach
    path.write_text(filler * 5 + row(333333))
    cut = len(row(333333)) - 10  # the tail starts inside the only usage row
    assert usage.from_transcript(path, tail_bytes=cut) is None
