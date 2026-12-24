import json
import os
import subprocess
import sys

import pytest

from conftest import ROOT
from fleetkit import state, typers

TMUX = {"tmux_pane": "%3", "tmux": "/tmp/tmux-test/default,100,0"}
ITERM = {"iterm_session": "w0t1p0:ABCD-1234", "program": "iTerm.app"}


def fake_terminal(pane_pid="777", parents=None, tty="ttys009", iterm_tty="/dev/ttys009", stat="S+"):
    """A command runner for the ownership checks: answers for tmux, ps and osascript. None = failure."""
    parents = parents or {}
    calls = []

    def run(argv, stdin_text=None):
        calls.append(argv)
        if "display-message" in argv:
            return pane_pid
        if argv[0] == "osascript":
            return iterm_tty
        field, pid = argv[2], argv[-1]
        return {"ppid=": parents.get(pid, pane_pid), "tty=": tty, "stat=": stat}[field]
    run.calls = calls
    return run


class Runner:
    """Stands in for subprocess.run: records calls and returns the queued exit codes (default 0)."""

    def __init__(self, *codes):
        self.codes = list(codes)
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append((argv, kw))
        code = self.codes.pop(0) if self.codes else 0
        if code == "timeout":
            raise subprocess.TimeoutExpired(argv, 1)
        return subprocess.CompletedProcess(argv, code)


@pytest.fixture(autouse=True)
def interactive(monkeypatch):
    """The tests may themselves run inside a headless session: start each one without the marker."""
    monkeypatch.delenv(typers.HEADLESS_ENV, raising=False)


@pytest.fixture
def real(monkeypatch):
    """Leave dry-run mode, but with subprocess.run and time.sleep replaced."""
    monkeypatch.delenv("FLEETKIT_DRYRUN")
    monkeypatch.setattr(typers.time, "sleep", lambda seconds: None)

    def _install(*codes):
        runner = Runner(*codes)
        monkeypatch.setattr(typers.subprocess, "run", runner)
        return runner
    return _install


def test_clean_line():
    assert typers.clean_line("  hello\tworld  ") == "hello world"
    assert typers.clean_line("first\nsecond\rthird") == "first"
    assert typers.clean_line("a\x00b\x1b[0mc\x7f\u200bd") == "ab[0mcd"
    assert typers.clean_line("x" * 900) == "x" * typers.MAX_LINE
    assert typers.clean_line(None) == "" and typers.clean_line("\n\n") == ""


def test_available(monkeypatch):
    monkeypatch.setattr(typers.shutil, "which", lambda name: "/bin/" + name)
    monkeypatch.setattr(typers.sys, "platform", "darwin")
    monkeypatch.setattr(typers, "_check", fake_terminal())
    both = dict(TMUX, **ITERM)
    assert typers.available(both, "auto") == "tmux"
    assert typers.available(ITERM, "auto") == "iterm" and typers.available(ITERM, "iTerm2") == "iterm"
    assert typers.choose(both, "iterm") == (None, "the session runs in a tmux pane and context.typer is iterm")
    assert typers.available(ITERM, "tmux") is None
    assert typers.available(both, "none") is None and typers.available(both, "telepathy") is None
    assert typers.available({}, "auto") is None and typers.available(None, "auto") is None
    monkeypatch.setattr(typers.sys, "platform", "linux")
    assert typers.available(ITERM, "auto") is None
    monkeypatch.setattr(typers.shutil, "which", lambda name: None)
    assert typers.available(TMUX, "auto") is None


def test_tmux_sends_text_then_enter(real):
    runner = real()
    assert typers.type_line("tmux", TMUX, "hello there") is True
    base = ["tmux", "-S", "/tmp/tmux-test/default"]
    assert [argv for argv, _ in runner.calls] == [
        base + ["send-keys", "-t", "%3", "-l", "--", "hello there"],
        base + ["send-keys", "-t", "%3", "Enter"]]
    runner = real()
    assert typers.type_line("tmux", {"tmux_pane": "%3"}, "x") is True
    assert runner.calls[0][0][:2] == ["tmux", "send-keys"]


def test_tmux_failures(real):
    runner = real(1)
    assert typers.type_line("tmux", TMUX, "hello") is False
    assert len(runner.calls) == 1  # the text never went in, so Enter is not pressed
    runner = real(0, 1, "timeout", 0)
    assert typers.type_line("tmux", TMUX, "hello") is True
    assert len(runner.calls) == 4  # Enter was repeated, the text was not
    runner = real(0, 1, 1, 1)
    assert typers.type_line("tmux", TMUX, "hello") is False


def test_iterm_addresses_the_session_by_unique_id(real):
    runner = real()
    assert typers.type_line("iterm", ITERM, "hello") is True
    (argv, kw), = runner.calls
    assert argv == ["osascript", "-", "ABCD-1234", "hello"]
    assert "unique id of s" in kw["input"] and "newline NO" in kw["input"]
    real(1)
    assert typers.type_line("iterm", ITERM, "hello") is False
    real("timeout")
    assert typers.type_line("iterm", ITERM, "hello") is False


def test_nothing_is_typed_without_a_target_or_text(real):
    runner = real()
    assert typers.type_line("tmux", {}, "hello") is False
    assert typers.type_line("iterm", TMUX, "hello") is False
    assert typers.type_line("tmux", TMUX, "\x00\n") is False
    assert typers.type_line("screen", TMUX, "hello") is False
    assert runner.calls == []


def test_dry_run_never_runs_a_program(monkeypatch):
    monkeypatch.setattr(typers.subprocess, "run", lambda *a, **kw: pytest.fail("ran a program"))
    assert os.environ.get("FLEETKIT_DRYRUN") == "1"
    assert typers.type_line("tmux", TMUX, "hello") is True


def test_dry_run_accepts_any_truthy_value_and_zero_is_a_real_run(monkeypatch):
    runner = Runner()
    monkeypatch.setattr(typers.subprocess, "run", runner)
    monkeypatch.setattr(typers.time, "sleep", lambda seconds: None)
    monkeypatch.setenv("FLEETKIT_DRYRUN", "true")
    assert typers.type_line("tmux", TMUX, "hello") is True and runner.calls == []
    monkeypatch.setenv("FLEETKIT_DRYRUN", "0")
    assert typers.type_line("tmux", TMUX, "hello") is True and len(runner.calls) == 2


def test_headless_marker():
    assert typers.headless({"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}) is True
    assert typers.headless({"CLAUDE_CODE_ENTRYPOINT": " SDK-py "}) is True
    assert typers.headless({"CLAUDE_CODE_ENTRYPOINT": "cli"}) is False
    assert typers.headless({"CLAUDE_CODE_ENTRYPOINT": ""}) is False
    assert typers.headless({}) is False  # older versions do not set it: behave as before
    assert typers.headless() is False


def test_headless_session_gets_no_typer_and_nothing_is_typed(real, monkeypatch):
    runner = real()
    monkeypatch.setattr(typers.shutil, "which", lambda name: "/bin/" + name)
    monkeypatch.setattr(typers.sys, "platform", "darwin")
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "sdk-cli")  # inherits the terminal of its parent
    for term in (TMUX, ITERM, dict(TMUX, **ITERM)):
        for want in ("auto", "tmux", "iterm"):
            assert typers.available(term, want) is None
    assert typers.type_line("tmux", TMUX, "/clear") is False
    assert typers.type_line("iterm", ITERM, "/clear") is False
    assert runner.calls == []
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")
    assert typers.available(ITERM, "auto", run=fake_terminal()) == "iterm"


def test_main_types_each_line_and_records_the_result(real, tmp_path, monkeypatch):
    runner = real()
    checks = []
    monkeypatch.setattr(typers, "still_ours", lambda kind, term, pid: checks.append(pid) or "")
    guard, result = tmp_path / "s.json", tmp_path / "r.json"
    state.write_json(guard, {"handoff": {"state": "typing"}})
    rc = typers.main(["--kind", "tmux", "--term", json.dumps(TMUX), "--delay", "0", "--pid", "4242",
                      "--guard", str(guard), "--result", str(result), "--", "/clear", "Carry on."])
    assert rc == 0 and [argv[-1] for argv, _ in runner.calls] == ["/clear", "Enter", "Carry on.", "Enter"]
    assert state.read_json(result)["ok"] is True and state.read_json(result)["typed"] == 2
    assert checks == ["4242", "4242"]  # asked again before each line


def test_main_stands_down_when_the_handoff_moved_on(real, tmp_path, capsys):
    runner = real()
    guard, result = tmp_path / "s.json", tmp_path / "r.json"
    args = ["--kind", "tmux", "--term", json.dumps(TMUX), "--delay", "0", "--guard", str(guard),
            "--result", str(result), "--", "/clear", "Carry on."]
    for content in ({"handoff": {"state": "staged"}}, {"handoff": {"state": "consumed"}}, {}):
        state.write_json(guard, content)
        assert typers.main(args) == 1
    assert runner.calls == [] and "stood down" in state.read_json(result)["error"]
    assert "stood down" in capsys.readouterr().err


def test_main_stops_at_the_first_line_it_cannot_type(real, tmp_path, monkeypatch):
    monkeypatch.setattr(typers, "still_ours", lambda kind, term, pid: "")
    runner = real(1, 1, 1)
    result = tmp_path / "r.json"
    rc = typers.main(["--kind", "tmux", "--term", json.dumps(TMUX), "--delay", "0", "--retries", "2",
                      "--result", str(result), "--", "/clear", "Carry on."])
    assert rc == 1 and len(runner.calls) == 3  # three attempts at /clear, the resume line never typed
    assert state.read_json(result) == dict(state.read_json(result), ok=False, typed=0, lines=2)


def test_main_rejects_a_bad_term(real):
    real()
    with pytest.raises(SystemExit) as bad:
        typers.main(["--kind", "tmux", "--term", "[1]", "x"])
    assert bad.value.code == 2


def test_runs_as_a_module(tmp_path):
    result = tmp_path / "r.json"
    env = dict(os.environ, PYTHONPATH=str(ROOT / "lib"), FLEETKIT_DRYRUN="1")
    done = subprocess.run([sys.executable, "-m", "fleetkit.typers", "--kind", "iterm", "--term",
                           json.dumps(ITERM), "--delay", "0", "--result", str(result), "--", "/clear"],
                          env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    assert done.returncode == 0, done.stderr
    assert state.read_json(result)["typed"] == 1


# ---------------------------------------------------------------- who owns the terminal

def test_plain_line_is_an_allow_list():
    assert typers.plain_line("  Resume the alpha stream (step 2): see docs/plan.md, 50% done.  ") == \
        "Resume the alpha stream (step 2): see docs/plan.md, 50% done."
    for bad in ("run `fleet land x`", "a; b", "a | b", "a > b", "a && b", "$(date)", "a\\b", "a*b", "a?",
                "[x]", "{x}", "a~b", "a!b", "/compact", "!ls", "# note", "&bg", "-flag", "x" * 201, "", "\n"):
        assert typers.plain_line(bad) == "", bad
    assert typers.plain_line("x" * 200) == "x" * 200


def test_only_clear_and_plain_lines_are_typed(real):
    runner = real()
    for bad in ("/compact", "echo `id`", "a; b", "!ls", "&bg"):
        assert typers.type_line("tmux", TMUX, bad) is False
    assert runner.calls == []
    assert typers.type_line("tmux", TMUX, "/clear") is True


def test_tmux_pane_must_host_the_process():
    chain = {"4242": "900", "900": "777"}  # claude <- shell <- pane root
    run = fake_terminal(parents=chain)
    assert typers.owned("tmux", TMUX, 4242, run) == (True, "")
    assert run.calls[0] == ["tmux", "-S", "/tmp/tmux-test/default", "display-message", "-p", "-t", "%3",
                            "#{pane_pid}"]
    assert typers.owned("tmux", TMUX, 777, run) == (True, "")  # claude is the pane's own command
    elsewhere = fake_terminal(parents={"4242": "900", "900": "1"})  # started from the pane, not in it
    ok, why = typers.owned("tmux", TMUX, 4242, elsewhere)
    assert ok is False and "does not run inside tmux pane %3" in why
    assert typers.owned("tmux", TMUX, 4242, fake_terminal(pane_pid=None))[0] is False  # tmux gave no answer
    assert typers.owned("tmux", TMUX, 4242, fake_terminal(parents={"4242": None}))[0] is False  # ps failed
    assert typers.owned("tmux", TMUX, None, run)[0] is False
    assert typers.owned("tmux", {}, 4242, run)[0] is False
    loop = fake_terminal(parents={"4242": "900", "900": "4242"})
    assert typers.owned("tmux", TMUX, 4242, loop)[0] is False and len(loop.calls) <= typers.MAX_HOPS + 1


def test_iterm_session_must_be_on_the_process_tty():
    run = fake_terminal()
    assert typers.owned("iterm", ITERM, 4242, run) == (True, "")
    assert ["ps", "-o", "tty=", "-p", "4242"] in run.calls
    assert run.calls[-1] == ["osascript", "-", "ABCD-1234"]
    ok, why = typers.owned("iterm", ITERM, 4242, fake_terminal(iterm_tty="/dev/ttys001"))
    assert ok is False and "ttys009" in why and "ttys001" in why
    assert typers.owned("iterm", ITERM, 4242, fake_terminal(tty="??"))[0] is False
    assert typers.owned("iterm", ITERM, 4242, fake_terminal(iterm_tty=None))[0] is False
    editor = dict(ITERM, program="vscode")  # an editor started from an iTerm2 window inherits the id
    ok, why = typers.owned("iterm", editor, 4242, run)
    assert ok is False and "TERM_PROGRAM is vscode" in why
    assert typers.owned("iterm", {"iterm_session": "w0t1p0:ABCD-1234"}, 4242, run)[0] is False
    assert typers.owned("iterm", dict(ITERM, **TMUX), 4242, run)[0] is False
    assert typers.owned("screen", ITERM, 4242, run)[0] is False


def test_choose_says_why_not(monkeypatch):
    monkeypatch.setattr(typers.shutil, "which", lambda name: "/bin/" + name)
    monkeypatch.setattr(typers.sys, "platform", "darwin")
    inside, outside = fake_terminal(), fake_terminal(parents={"4242": "1"})
    assert typers.choose(TMUX, "auto", 4242, run=inside) == ("tmux", "")
    kind, why = typers.choose(dict(TMUX, **ITERM), "auto", 4242, run=outside)
    assert kind is None and "tmux pane" in why  # no falling back to iTerm2 from inside tmux
    kind, why = typers.choose(dict(ITERM, program="vscode"), "auto", 4242, run=inside)
    assert kind is None and "TERM_PROGRAM is vscode" in why
    assert typers.choose(TMUX, "none", 4242, run=inside) == (None, 'context.typer is "none"')
    assert "headless" in typers.choose(TMUX, "auto", 4242, env={"CLAUDE_CODE_ENTRYPOINT": "sdk-py"}, run=inside)[1]
    assert typers.choose({}, "auto", 4242, run=inside)[0] is None


def test_alive_and_still_ours():
    me = os.getpid()
    assert typers.alive(me, fake_terminal()) is True
    assert typers.alive(me, fake_terminal(stat="T")) is False  # suspended: a shell has the prompt
    assert typers.alive(me, fake_terminal(stat="Z")) is False and typers.alive(me, fake_terminal(stat=None)) is False
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait()
    assert typers.alive(gone.pid, fake_terminal()) is False and typers.alive(None, fake_terminal()) is False
    assert typers.alive(me) is True and typers.parent_pid(me, typers._check) == os.getppid()  # real ps
    assert typers.still_ours("tmux", TMUX, me, fake_terminal(parents={str(me): "777"})) == ""
    assert "exited" in typers.still_ours("tmux", TMUX, gone.pid, fake_terminal())
    assert "does not run inside" in typers.still_ours("tmux", TMUX, me, fake_terminal(parents={str(me): "1"}))
    assert "not known" in typers.still_ours("tmux", TMUX, None, fake_terminal())


def test_main_types_nothing_when_the_terminal_is_no_longer_ours(real, tmp_path, monkeypatch):
    runner = real()
    guard, result, log = tmp_path / "s.json", tmp_path / "r.json", tmp_path / "ctx.log"
    args = ["--kind", "tmux", "--term", json.dumps(TMUX), "--delay", "0", "--guard", str(guard),
            "--result", str(result), "--log", str(log), "--", "/clear", "Carry on."]
    state.write_json(guard, {"handoff": {"state": "typing"}})
    assert typers.main(args) == 1  # no --pid: nothing can be checked
    assert runner.calls == [] and state.read_json(guard)["handoff"]["state"] == "staged"
    assert "not known" in state.read_json(guard)["handoff"]["typer_skipped"]
    state.write_json(guard, {"handoff": {"state": "typing"}})
    answers = ["", "process 4242 has exited or is suspended"]  # the session quits after /clear went out
    monkeypatch.setattr(typers, "still_ours", lambda kind, term, pid: answers.pop(0))
    assert typers.main(args[:2] + ["--pid", "4242"] + args[2:]) == 1
    assert [argv[-1] for argv, _ in runner.calls] == ["/clear", "Enter"]
    assert state.read_json(result)["typed"] == 1 and "line 2 was not typed" in state.read_json(result)["error"]
    assert len(log.read_text().splitlines()) == 2 and "has exited" in log.read_text()


def test_main_never_retypes_text_that_went_out_without_enter(real, tmp_path, monkeypatch):
    monkeypatch.setattr(typers, "still_ours", lambda kind, term, pid: "")
    runner = real(0, 1, 1, 1)
    result = tmp_path / "r.json"
    rc = typers.main(["--kind", "tmux", "--term", json.dumps(TMUX), "--pid", "4242", "--delay", "0",
                      "--retries", "2", "--result", str(result), "--", "/clear", "Carry on."])
    assert rc == 1 and len(runner.calls) == 4  # the text once, Enter three times
    assert "Enter could not be sent" in state.read_json(result)["error"]
