import json
import os
import sys
import time
import types
from pathlib import Path

import pytest

from conftest import commit_file, git
from fleetkit import config, second

APPROVE = "VERDICT: APPROVE\n\nNo findings.\n"
CHANGES = ("VERDICT: CHANGES_REQUESTED\n\n"
           "- BLOCKING | a.py:1 | Drops the last row. A test with two rows fails.\n"
           "- NOTE | a.py:2 | The name is unclear.\n")


def ask(monkeypatch, cwd, *argv):
    monkeypatch.chdir(cwd)
    try:
        return second.cli("ask", list(argv))
    except SystemExit as exc:
        return exc.code


def dryruns(project):
    files = sorted((project.state_dir / "reviews").glob("dryrun-*.json"),
                   key=lambda p: int(p.stem.split("-")[1]))
    return [json.loads(p.read_text()) for p in files]


def saved(project, pattern):
    return sorted((project.state_dir / "reviews").glob(pattern))


@pytest.fixture
def feature(worktree):
    wt = worktree("feat")
    commit_file(wt, "a.py", "print('one')\n")
    commit_file(wt, "docs/b.md", "two\n")
    return wt


# --- verdict parser ---------------------------------------------------------

@pytest.mark.parametrize("reply, verdict, blocking, notes", [
    (APPROVE, "APPROVE", 0, 0),
    (CHANGES, "CHANGES_REQUESTED", 1, 1),
    ("  **Verdict:** approve\n", "APPROVE", 0, 0),
    ("## VERDICT: changes requested\n1. **BLOCKING** `x.py:3`: loses data\n", "CHANGES_REQUESTED", 1, 0),
    ("intro\n\n\n\n> verdict: Changes-Requested\n* [BLOCKING] x:1 bad\n", "CHANGES_REQUESTED", 1, 0),
    ("\n".join(["line"] * 9) + "\nVERDICT: APPROVE\n", "APPROVE", 0, 0),
    ("\n".join(["line"] * 10) + "\nVERDICT: APPROVE\n", None, 0, 0),
    ("Looks fine to me, ship it.\n", None, 0, 0),
    ("VERDICT: APPROVE | CHANGES_REQUESTED\n", None, 0, 0),
    ("VERDICT: APPROVE\nVERDICT: CHANGES_REQUESTED\n- BLOCKING | a:1 | x\n", None, 1, 0),
    # changes requested with nothing blocking is an approve with notes
    ("VERDICT: CHANGES_REQUESTED\n- NOTE | a.py:2 | naming\nBLOCKING: none\n", "CHANGES_REQUESTED", 0, 1),
    # an explicit changes-requested line stands however the findings are spelled
    ("VERDICT: CHANGES_REQUESTED\n\n1. **Blocking**: SQL injection in foo.py:12\n", "CHANGES_REQUESTED", 1, 0),
    ("verdict: changes_requested\n\n### 1. Data loss on retry (blocking)\n", "CHANGES_REQUESTED", 0, 0),
    ("VERDICT: CHANGES_REQUESTED\n\n- [BLOCKER] foo.py:3 drops rows\n", "CHANGES_REQUESTED", 1, 0),
    ("VERDICT: REJECT\n- [BLOCKER] foo.py:3 drops rows\n", None, 1, 0),
    # an approve that still lists a blocking finding is not an approve
    ("VERDICT: APPROVE\n- BLOCKING | a.py:1 | loses data\n", "CHANGES_REQUESTED", 1, 0),
    # a bare BLOCKING heading cannot be counted, so the verdict is not downgraded
    ("VERDICT: CHANGES_REQUESTED\n### BLOCKING\n1. a.py:1 loses data\n", "CHANGES_REQUESTED", 0, 0),
    ("VERDICT: APPROVE\nBlocking this would be wrong; note the tests pass.\n", "APPROVE", 0, 0),
])
def test_parse_verdict(reply, verdict, blocking, notes):
    v = second.parse_verdict(reply)
    assert (v["verdict"], v["blocking"], v["notes"]) == (verdict, blocking, notes)
    assert bool(v["why"]) == (verdict is None or reply.startswith("VERDICT: APPROVE\n- BLOCKING"))


# --- sandbox ----------------------------------------------------------------

def stand_in(tmp_path, monkeypatch):
    """A home and a temp directory that are not the real ones, and not inside each other."""
    monkeypatch.delenv("CODEX_HOME", raising=False)
    home, temp = tmp_path / "standin-home", tmp_path / "standin-tmp"
    for d in (home / ".claude", home / ".codex", home / ".config", temp):
        d.mkdir(parents=True)
    return os.path.realpath(str(home)), os.path.realpath(str(temp))


def test_sandbox_rules_and_profile_text(project, feature, set_config, tmp_path, monkeypatch):
    home, temp = stand_in(tmp_path, monkeypatch)
    job = project.state_dir / "reviews" / "jobs" / "j1"
    work, primary = os.path.realpath(str(feature)), os.path.realpath(str(project.primary))
    rules = second.sandbox_rules(project, feature, True, job, home=home, temp=[temp])
    allowed = [p for a, p in rules if a == "allow"]
    assert allowed == [temp, home + "/.codex", work, os.path.realpath(str(job))]
    # last match wins: the project is denied before the build directory is allowed, then its .git
    assert rules.index(("deny", primary)) < rules.index(("allow", work)) < rules.index(("deny", work + "/.git"))
    for name in (".codex/config.toml", ".codex/hooks.json", ".claude/settings.json", ".claude.json", ".config/git"):
        assert rules.index(("deny", home + "/" + name)) > rules.index(("allow", os.path.realpath(str(job))))
    read_only = second.sandbox_rules(project, feature, False, job, home=home, temp=[temp])
    assert ("allow", work) not in read_only and ("deny", work) in read_only

    project = set_config('[second]\npreset = "claude"\nsandbox_writable = ["~/.claude"]\n'
                         '[guards]\nprotected_paths = ["/secret/data"]\n')
    rules = second.sandbox_rules(project, feature, False, job, home=home, temp=[temp])
    assert [p for a, p in rules if a == "allow"] == [temp, home + "/.claude", os.path.realpath(str(job))]
    assert rules.index(("deny", home + "/.claude/settings.json")) > rules.index(("allow", home + "/.claude"))
    lines = second.seatbelt_profile(rules).splitlines()
    assert lines[:3] == ["(version 1)", "(allow default)", "(deny file-write*)"]
    assert '(allow file-write* (literal "/dev/null"))' in lines
    assert lines[-2:] == ['(deny file-read* (subpath "/secret/data"))',
                          '(deny file-write* (subpath "/secret/data"))']
    with pytest.raises(second.Refusal):
        second.seatbelt_profile([("allow", '/tmp/a"b')])
    with pytest.raises(second.Refusal):
        second.sandbox_rules(set_config('[second]\nsandbox_writable = ["relative/dir"]\n'), feature, False)


@pytest.mark.skipif(sys.platform != "darwin" or not os.path.exists("/usr/bin/sandbox-exec"),
                    reason="the outer sandbox exists on macOS only")
def test_sandbox_is_enforced(project, feature, set_config, tmp_path, monkeypatch):
    import subprocess
    home, temp = stand_in(tmp_path, monkeypatch)
    job = project.state_dir / "reviews" / "jobs" / "j1"
    job.mkdir(parents=True)

    def can_write(project, write, *paths):
        rules = second.sandbox_rules(project, feature, write, job, home=home, temp=[temp])
        script = "".join("(: > '%s') 2>/dev/null && echo yes || echo no\n" % p for p in paths)
        run = subprocess.run(["/usr/bin/sandbox-exec", "-p", second.seatbelt_profile(rules), "/bin/sh", "-c", script],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        if run.returncode != 0 and "sandbox_apply" in run.stderr:
            pytest.skip("sandbox-exec cannot apply a profile here (already inside a sandbox)")
        assert run.returncode == 0, run.stderr
        return run.stdout.split()

    paths = (home + "/.claude/settings.json", home + "/.claude/planted", home + "/.config/planted",
             home + "/.codex/config.toml", home + "/.codex/hooks.json", str(feature / "planted.py"),
             str(feature / ".git"), str(project.primary / ".git" / "hooks" / "planted"),
             str(job / "reply.md"), home + "/.codex/session.log", temp + "/scratch")
    assert can_write(project, False, *paths) == ["no"] * 8 + ["yes"] * 3
    # a build may also write its directory, but not that directory's .git
    assert can_write(project, True, *paths) == ["no"] * 5 + ["yes", "no", "no"] + ["yes"] * 3
    # a listed directory becomes writable; what runs later inside it does not
    listed = set_config('[second]\nsandbox_writable = ["~/.claude"]\n')
    assert can_write(listed, False, *paths[:2]) == ["no", "yes"]
    assert not os.path.exists(home + "/.claude/settings.json") and os.path.exists(home + "/.claude/planted")


def test_sandbox_selection(set_config, monkeypatch, capsys, tmp_path):
    project = set_config('[guards]\nprotected_paths = ["private", "~/vault", "*.key"]\n')
    real_tool = second.sandbox_tool
    monkeypatch.setattr(second, "sandbox_tool", lambda: "sandbox-exec")
    prefix, rec = second.sandbox(project, project.root, False)
    assert prefix[:2] == ["sandbox-exec", "-p"] and prefix[2] == rec["profile"]
    assert '(deny file-read* (subpath "%s"))' % (project.primary / "private") in rec["profile"]
    assert '(deny file-read* (subpath "%s/vault"))' % os.environ["HOME"] in rec["profile"]
    assert ".key" not in rec["profile"]  # patterns cannot be expressed and are skipped
    root = os.path.realpath(str(project.root))  # a read-only job cannot write its working directory
    assert '(allow file-write* (subpath "%s"))' % root not in rec["profile"]
    assert '(deny file-write* (subpath "%s"))' % root in rec["profile"]
    assert capsys.readouterr().err == ""

    with monkeypatch.context() as patch:  # macOS only: elsewhere there is none
        patch.setattr(second.sys, "platform", "linux")
        assert real_tool() is None
    monkeypatch.setattr(second, "sandbox_tool", lambda: None)
    assert second.sandbox(project, project.root, False) == ([], {"kind": "none", "profile": ""})
    assert "without a sandbox" in capsys.readouterr().err

    monkeypatch.setattr(second, "sandbox_tool", lambda: "sandbox-exec")
    project = set_config('[second]\nsandbox = "off"\n')
    assert second.sandbox(project, project.root, False)[0] == []
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "second.sandbox is off" in err


# --- command building -------------------------------------------------------

FILL = {"prompt_file": "/t/prompt.md", "reply_file": "/t/reply.md", "workdir": "/w",
        "mode": "read-only", "model": "", "effort": ""}


def test_presets(set_config):
    cfg = set_config("").cfg
    argv = second.build_argv(cfg, FILL, write=False, wrapped=False)
    assert argv[:4] == ["codex", "exec", "-C", "/w"] and argv[-2:] == ["-s", "read-only"]
    assert argv[argv.index("-o") + 1] == "/t/reply.md" and "-m" not in argv
    assert second.build_argv(cfg, FILL, write=True, wrapped=False)[-2:] == ["-s", "workspace-write"]
    # the tool's own sandbox cannot nest inside the outer one
    assert second.build_argv(cfg, FILL, write=False, wrapped=True)[-2:] == ["-s", "danger-full-access"]
    full = dict(FILL, model="m-1", effort="high")
    argv = second.build_argv(cfg, full, write=False, wrapped=False)
    assert argv[-4:] == ["-m", "m-1", "-c", 'model_reasoning_effort="high"']

    cfg = set_config('[second]\npreset = "claude"\n').cfg
    assert second.build_argv(cfg, FILL, write=False, wrapped=True) == \
        ["claude", "-p", "--no-session-persistence", "--permission-mode", "plan"]
    assert second.build_argv(cfg, full, write=True, wrapped=False)[3:] == \
        ["--permission-mode", "acceptEdits", "--model", "m-1", "--effort", "high"]

    with pytest.raises(second.Refusal):
        second.build_argv(set_config('[second]\npreset = "nope"\n').cfg, FILL, False, False)


def test_custom_command_replaces_preset(set_config):
    cfg = set_config("[second]\ncommand = 'mytool --cd {workdir} --in \"{prompt_file}\" "
                     "--m={model} {mode} --flag \"two words\"'\n").cfg
    argv = second.build_argv(cfg, dict(FILL, model="m-2"), write=True, wrapped=True)
    assert argv == ["mytool", "--cd", "/w", "--in", "/t/prompt.md", "--m=m-2", "read-only",
                    "--flag", "two words"]
    with pytest.raises(second.Refusal):
        second.build_argv(set_config("[second]\ncommand = 'broken \"quote'\n").cfg, FILL, False, False)


def test_no_model_names_in_module():
    text = (Path(second.__file__)).read_text()
    for word in ("gpt-", "sonnet", "opus", "haiku"):
        assert word not in text.lower(), word


# --- review-code ------------------------------------------------------------

def test_review_code_approve(project, feature, monkeypatch, capsys):
    assert ask(monkeypatch, feature, "review-code") == 0
    out = capsys.readouterr().out
    assert "VERDICT: APPROVE (0 blocking, 0 notes) [dry run: no model was asked]" in out
    (run,) = dryruns(project)
    tmp = project.state_dir / "reviews" / "tmp"
    assert run["job"] == "review-code" and run["mode"] == "read-only"
    assert Path(run["cwd"]).parent == tmp and not Path(run["cwd"]).exists()
    assert "proj-feat" not in "\n".join(w["path"] for w in second.gitcmd.worktrees(project.primary)[2:])
    assert len(second.gitcmd.worktrees(project.primary)) == 2  # primary and feat: the review tree is gone
    assert "diff --git a/a.py b/a.py" in run["prompt"] and "2 files changed" in run["prompt"]
    assert "VERDICT: CHANGES_REQUESTED" in run["prompt"] and "{{" not in run["prompt"]
    (path,) = saved(project, "review-code-*-r1.md")
    assert str(path) in out
    fields, body = second.split_header(path.read_text())
    assert fields["job"] == "review-code" and fields["verdict"] == "APPROVE" and fields["round"] == "1"
    assert fields["dryrun"] == "yes, no model was asked"  # a saved dry run never reads as a real approval
    assert fields["head"] == git(feature, "rev-parse", "HEAD")
    assert fields["base"] == git(feature, "rev-parse", "main")
    assert "prompt on stdin" in fields["command"] and "diff --git" not in fields["command"]
    assert body == APPROVE.rstrip() + "\n"


def test_review_code_changes_requested_and_unparseable(project, feature, monkeypatch, capsys):
    monkeypatch.setenv("FLEETKIT_DRYRUN_REPLY", CHANGES)
    assert ask(monkeypatch, feature, "review-code", "--json") == 2
    info = json.loads(capsys.readouterr().out)
    assert info["verdict"] == "CHANGES_REQUESTED" and info["blocking"] == 1 and info["exit"] == 2
    assert info["dryrun"] is True
    assert Path(info["path"]).is_file()
    monkeypatch.setenv("FLEETKIT_DRYRUN_REPLY", "I think it is probably fine.")
    assert ask(monkeypatch, feature, "review-code") == 4
    assert "VERDICT: UNPARSEABLE" in capsys.readouterr().out
    assert len(saved(project, "review-code-*.md")) == 2  # the unparseable reply is kept too


def test_review_code_refusals(project, feature, set_config, monkeypatch, capsys):
    assert ask(monkeypatch, feature, "review-code", "--base", "HEAD") == 3
    assert "nothing to review" in capsys.readouterr().err
    assert ask(monkeypatch, feature, "review-code", "--", "nothing/here") == 3
    assert ask(monkeypatch, feature, "review-code", "--head", "no-such-ref") == 3
    assert ask(monkeypatch, feature, "review-code", "--bogus-flag") == 3  # usage is 3: 2 means changes
    commit_file(feature, "big.txt", "x" * 9000 + "\n")
    set_config("[second]\nmax_input_bytes = 6000\n")
    assert ask(monkeypatch, feature, "review-code") == 3
    assert "-- <path>" in capsys.readouterr().err
    assert ask(monkeypatch, feature, "review-code", "--", "docs") == 0  # narrowed by pathspec
    (run,) = dryruns(project)
    assert "docs/b.md" in run["prompt"] and "big.txt" not in run["prompt"]


def test_round_budget(project, feature, set_config, monkeypatch, capsys):
    assert ask(monkeypatch, feature, "review-code", "--round", "2") == 0
    assert ask(monkeypatch, feature, "review-code", "--round", "3") == 3
    err = capsys.readouterr().err
    assert "rarely converge" in err and "record the decision" in err
    assert ask(monkeypatch, feature, "review-code", "--round", "3", "--force-round") == 0
    assert saved(project, "review-code-*-r3.md")
    set_config("[second]\nmax_rounds = 1\n")
    assert ask(monkeypatch, feature, "review-spec", "docs/b.md", "--round", "2") == 3
    assert len(dryruns(project)) == 2  # refusals send nothing


def test_review_code_includes_spec_and_default_base(project, feature, monkeypatch):
    (feature / "spec.md").write_text("The widget must frobnicate.\n")
    assert ask(monkeypatch, feature, "review-code", "--spec", "spec.md", "--head", "feat") == 0
    assert "The widget must frobnicate." in dryruns(project)[0]["prompt"]


# --- review-spec and verify -------------------------------------------------

def test_review_spec_sends_only_the_spec(project, feature, set_config, monkeypatch, capsys):
    (feature / "design.md").write_text("# Design\nStore rows in one table.\n")
    monkeypatch.setenv("FLEETKIT_DRYRUN_REPLY", CHANGES)
    assert ask(monkeypatch, feature, "review-spec", "design.md") == 2
    (run,) = dryruns(project)
    assert "Store rows in one table." in run["prompt"] and "diff --git" not in run["prompt"]
    assert "review round 1" in run["prompt"] and Path(run["cwd"]).parent.name == "tmp"
    assert saved(project, "review-spec-*-r1.md")
    assert ask(monkeypatch, feature, "review-spec", "missing.md") == 3
    (feature / "empty.md").write_text("\n")
    assert ask(monkeypatch, feature, "review-spec", "empty.md") == 3
    set_config('[guards]\nprotected_paths = ["private"]\n')
    (feature / "private").mkdir()
    (feature / "private" / "plan.md").write_text("secret plan\n")
    assert ask(monkeypatch, feature, "review-spec", "private/plan.md") == 3
    assert "protected_paths" in capsys.readouterr().err
    assert len(dryruns(project)) == 1


def test_verify_sends_earlier_findings_and_new_diff(project, feature, monkeypatch, capsys):
    monkeypatch.setenv("FLEETKIT_DRYRUN_REPLY", CHANGES)
    assert ask(monkeypatch, feature, "review-code", "--round", "2") == 2
    (review,) = saved(project, "review-code-*.md")
    commit_file(feature, "a.py", "print('fixed')\n", "fix the finding")
    monkeypatch.setenv("FLEETKIT_DRYRUN_REPLY", "VERDICT: APPROVE\nAll blocking findings are fixed.\n")
    assert ask(monkeypatch, feature, "verify", str(review)) == 0
    run = dryruns(project)[-1]
    assert run["job"] == "verify" and "Drops the last row." in run["prompt"]
    assert "print('fixed')" in run["prompt"] and "fleetkit review" not in run["prompt"]
    assert saved(project, "verify-*-r2.md")  # the round comes from the review being verified
    assert ask(monkeypatch, feature, "verify", "no-such-review.md") == 3


# --- consult ----------------------------------------------------------------

def test_consult(project, feature, set_config, monkeypatch, capsys, tmp_path):
    (feature / "ctx.txt").write_text("context line\n")
    (feature / "huge.txt").write_text("y" * (second.FILE_CAP + 50))
    monkeypatch.setenv("FLEETKIT_DRYRUN_REPLY", "Use one table.\n")
    out_file = tmp_path / "answer.md"
    assert ask(monkeypatch, feature, "consult", "One table or two?", "--file", "ctx.txt",
               "--file", "huge.txt", "--out", str(out_file)) == 0
    assert capsys.readouterr().out == "Use one table.\n"
    assert out_file.read_text() == "Use one table.\n"
    (run,) = dryruns(project)
    assert run["mode"] == "read-only" and run["cwd"] == str(feature)
    assert "One table or two?" in run["prompt"] and "--- ctx.txt ---\ncontext line" in run["prompt"]
    assert "[truncated at %d bytes]" % second.FILE_CAP in run["prompt"]
    (note,) = (project.state_dir / "consults").glob("*.md")
    assert "## Question\n\nOne table or two?" in note.read_text() and "Use one table." in note.read_text()
    set_config("[second]\nmax_input_bytes = 5000\n")
    assert ask(monkeypatch, feature, "consult", "Again?", "--file", "huge.txt") == 3
    assert ask(monkeypatch, feature, "consult", "Again?", "--file", "absent.txt") == 3


# --- build ------------------------------------------------------------------

def test_build(project, repo, feature, set_config, monkeypatch, capsys):
    (repo / "brief.md").write_text("Add a greeting to a.py.\n")
    brief = str(repo / "brief.md")
    assert ask(monkeypatch, repo, "build", "--prompt", brief) == 3
    assert "fleet wt new" in capsys.readouterr().err and dryruns(project) == []

    (feature / "a.py").write_text("print('one')\nprint('hello')\n")
    (feature / "new.py").write_text("x = 1\n")
    monkeypatch.setenv("FLEETKIT_DRYRUN_REPLY", "Changed a.py. Tests pass.\n")
    monkeypatch.setitem(sys.modules, "fleetkit.mode",
                        types.SimpleNamespace(current=lambda p: {"builder": "claude", "until": None}))
    monkeypatch.setattr(second, "mode", sys.modules["fleetkit.mode"], raising=False)
    assert ask(monkeypatch, feature, "build", "--prompt", brief) == 0
    out = capsys.readouterr().out
    assert "builder mode is 'claude'" in out and "Changed a.py. Tests pass." in out
    assert "?? new.py" in out and "a.py | 1 +" in out and "Nothing was committed" in out
    (run,) = dryruns(project)
    assert run["mode"] == "write" and run["cwd"] == str(feature)
    assert "Add a greeting to a.py." in run["prompt"] and "Do not commit" in run["prompt"]
    assert git(feature, "log", "--oneline").count("\n") == 2  # init + two commits: nothing new
    assert saved(project, "build-*.md")

    # from the primary clone, --workdir names the worktree; without worktrees the primary is allowed
    assert ask(monkeypatch, repo, "build", "--prompt", brief, "--workdir", str(feature)) == 0
    set_config("[project]\nworktrees = false\n")
    assert ask(monkeypatch, repo, "build", "--prompt", brief) == 0
    assert ask(monkeypatch, repo, "build", "--prompt", "absent.md") == 3


def test_inspect_runs_git_with_care(project, repo, feature, tmp_path, monkeypatch):
    marker, hook = tmp_path / "ran", tmp_path / "monitor.sh"
    hook.write_text("#!/bin/sh\n: > '%s'\n" % marker)
    hook.chmod(0o755)
    git(feature, "config", "core.fsmonitor", str(hook))  # a program a plain `git status` would run
    (feature / "new.py").write_text("x = 1\n")
    before = second._git_entry(feature)
    assert before[0] == "file" and second._git_entry(repo)[0] == "dir"
    out = second._inspect(project, feature, before, [])
    assert "?? new.py" in out and "$ git diff --stat" in out and not marker.exists()
    if sys.platform == "darwin" and os.path.exists("/usr/bin/sandbox-exec"):
        monkeypatch.delenv("FLEETKIT_DRYRUN")  # after a sandboxed build git runs inside the sandbox too
        wrapped = second._inspect(project, feature, before, ["sandbox-exec"])
        if "sandbox_apply" not in wrapped:  # this process may itself be inside a sandbox
            assert "?? new.py" in wrapped and "git failed" not in wrapped and not marker.exists()
    monkeypatch.setenv("FLEETKIT_DRYRUN", "1")
    git(feature, "status", "--short")  # the control: without that care, git does run the program
    assert marker.exists()
    # a .git entry that changed during the build means git is not run at all
    (feature / ".git").write_text("gitdir: /somewhere/else\n")
    out = second._inspect(project, feature, before, [])
    assert "git was not run" in out and "$ git" not in out


# --- real execution through second.command ----------------------------------

def tool_config(script, extra=""):
    path = Path(os.environ["HOME"]) / "tool.py"
    path.write_text(script)
    return "[second]\nsandbox = \"off\"\ncommand = '\"%s\" \"%s\" {prompt_file} {mode}'\n%s" % (
        sys.executable, path, extra)


def test_real_run_gets_prompt_on_stdin_and_in_file(project, feature, set_config, monkeypatch, capsys):
    monkeypatch.delenv("FLEETKIT_DRYRUN")
    monkeypatch.setenv("GH_TOKEN", "not-for-the-tool")
    set_config(tool_config(
        "import os, sys\n"
        "stdin = sys.stdin.read()\n"
        "same = open(sys.argv[1]).read() == stdin\n"
        "ok = same and 'diff --git' in stdin and sys.argv[2] == 'read-only' and 'GH_TOKEN' not in os.environ\n"
        "print('VERDICT: APPROVE' if ok else 'VERDICT: CHANGES_REQUESTED\\n- BLOCKING | x:1 | bad run')\n"))
    assert ask(monkeypatch, feature, "review-code") == 0
    assert "without a sandbox" in capsys.readouterr().err
    assert not (project.state_dir / "reviews" / "dryrun-1.json").exists()
    assert not list((project.state_dir / "reviews" / "tmp").iterdir())


def test_dry_run_value_other_than_one_runs_nothing(project, feature, set_config, monkeypatch, capsys):
    monkeypatch.setenv("FLEETKIT_DRYRUN", "true")
    set_config(tool_config("import sys\nsys.exit(7)\n"))  # a real run of this tool would fail
    assert ask(monkeypatch, feature, "review-code") == 0
    assert (project.state_dir / "reviews" / "dryrun-1.json").exists()


def test_real_run_failures(project, feature, set_config, monkeypatch, capsys):
    monkeypatch.delenv("FLEETKIT_DRYRUN")
    set_config(tool_config("import sys\nsys.stderr.write('quota exhausted')\nsys.exit(7)\n"))
    assert ask(monkeypatch, feature, "review-code") == 4
    assert "exited 7: quota exhausted" in capsys.readouterr().err
    set_config(tool_config("pass\n"))
    assert ask(monkeypatch, feature, "consult", "Anything?") == 4
    set_config(tool_config("import time\ntime.sleep(30)\n", "timeout_minutes = 0.005\n"))
    started = time.time()
    assert ask(monkeypatch, feature, "review-code") == 4
    assert time.time() - started < 10 and "timed out" in capsys.readouterr().err
    assert not list((project.state_dir / "reviews" / "tmp").iterdir())  # removed after a failure too
    set_config("[second]\nsandbox = \"off\"\ncommand = 'no-such-tool-anywhere {mode}'\n")
    assert ask(monkeypatch, feature, "review-code") == 3
    assert "not on PATH" in capsys.readouterr().err
    assert not list((project.state_dir / "reviews" / "jobs").iterdir())


def test_resolved_program_and_wrapper_failure(project, feature, set_config, monkeypatch, capsys, tmp_path):
    monkeypatch.delenv("FLEETKIT_DRYRUN")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "mytool").write_text("#!/bin/sh\n")
    (bindir / "mytool").chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ["PATH"])
    set_config("[second]\ncommand = 'mytool {mode}'\n")
    ran = []

    def execute(argv, cwd, prompt, timeout):
        ran.append(argv)
        return 0, "VERDICT: APPROVE\n", ""

    monkeypatch.setattr(second, "sandbox", lambda *a, **k: ([], {"kind": "none", "profile": ""}))
    monkeypatch.setattr(second, "_execute", execute)
    assert ask(monkeypatch, feature, "review-code") == 0
    assert ran == [[str(bindir / "mytool"), "read-only"]]  # the path that was found, not the bare name
    out = capsys.readouterr().out
    assert "dry run" not in out
    (path,) = saved(project, "review-code-*.md")
    assert "dryrun" not in second.split_header(path.read_text())[0]

    monkeypatch.setattr(second, "sandbox", lambda *a, **k: (["sandbox-exec", "-p", "(version 1)"], {}))
    monkeypatch.setattr(second, "_execute", lambda *a: (71, "", "sandbox-exec: sandbox_apply: Operation not permitted\n"))
    assert ask(monkeypatch, feature, "review-code") == 4
    err = capsys.readouterr().err
    assert "sandbox-exec (the sandbox wrapper, before mytool started) exited 71" in err
    monkeypatch.setattr(second, "_execute", lambda *a: (7, "", "mytool: quota exhausted\n"))
    assert ask(monkeypatch, feature, "review-code") == 4
    assert "mytool exited 7" in capsys.readouterr().err


@pytest.mark.skipif(os.name != "posix", reason="process groups and signals")
@pytest.mark.parametrize("signame", ["SIGINT", "SIGTERM"])
def test_interrupt_stops_the_tool_and_its_children(project, feature, set_config, monkeypatch, tmp_path, signame):
    import signal
    import threading
    monkeypatch.delenv("FLEETKIT_DRYRUN")
    monkeypatch.setattr(second, "STOP_GRACE", 0.5)
    pids = tmp_path / "pids"
    set_config(tool_config(  # the tool starts a child that ignores a polite stop, then both sleep
        "import subprocess, sys, time, os\n"
        "kid = subprocess.Popen([sys.executable, '-c', 'import signal, time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)'])\n"
        "open(%r, 'w').write('%%d %%d' %% (os.getpid(), kid.pid))\n"
        "time.sleep(60)\n" % str(pids)))

    def interrupt():
        for _ in range(200):
            if pids.exists() and len(pids.read_text().split()) == 2:
                break
            time.sleep(0.05)
        os.kill(os.getpid(), getattr(signal, signame))

    before = signal.getsignal(signal.SIGTERM)
    thread = threading.Thread(target=interrupt)
    thread.start()
    try:
        with pytest.raises((KeyboardInterrupt, SystemExit)):
            monkeypatch.chdir(feature)
            second.cli("ask", ["review-code"])
    finally:
        thread.join()
    assert signal.getsignal(signal.SIGTERM) is before
    for pid in map(int, pids.read_text().split()):
        for _ in range(100):
            try:
                os.kill(pid, 0)
            except OSError:
                break
            time.sleep(0.05)
        else:
            os.kill(pid, 9)
            pytest.fail("process %d outlived the interrupted command" % pid)
    assert not list((project.state_dir / "reviews" / "tmp").iterdir())
    assert not list((project.state_dir / "reviews" / "jobs").iterdir())


# --- consult autosave and prune ---------------------------------------------

def test_autosave_is_off_by_default_and_saves_matching_agents(project, set_config, event, tmp_path):
    payload = {"agent_id": "a1", "agent_type": "advisor", "last_assistant_message": "Pick option B."}
    assert second.on_subagent_stop(event("SubagentStop", **payload)) is None
    assert not (project.state_dir / "consults").exists()
    set_config('[second]\nautosave_agent_types = ["advisor", "review-*"]\n')
    assert second.on_subagent_stop(event("SubagentStop", **payload)) is None
    assert second.on_subagent_stop(event("SubagentStop", **dict(payload, agent_type="builder"))) is None
    (note,) = (project.state_dir / "consults").glob("*.md")
    assert note.name == "agent-advisor-a1.md" and note.read_text().endswith("Pick option B.\n")

    transcript = tmp_path / "agent.jsonl"
    rows = [{"type": "assistant", "message": {"content": [{"type": "text", "text": "early"}]}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "Final: go with A."},
                                                         {"type": "tool_use", "name": "Read"}]}},
            {"type": "user", "message": {"content": "thanks"}}]
    transcript.write_text("".join(json.dumps(r) + "\n" for r in rows) + "not json\n")
    ev = event("SubagentStop", agent_id="a2", agent_type="review-fast", agent_transcript_path=str(transcript))
    assert second.on_subagent_stop(ev) is None
    assert (project.state_dir / "consults" / "agent-review-fast-a2.md").read_text().endswith("Final: go with A.\n")
    # a report delivered through the hand-back tool wins over whatever the agent said afterwards,
    # and the stop event repeating with a later remark does not replace it
    rows += [{"type": "assistant", "message": {"content": [
                 {"type": "tool_use", "name": "SubagentHandback", "input": {"message": "Report: A, because X."}}]}},
             {"type": "assistant", "message": {"content": [{"type": "text", "text": "Nothing more to add."}]}}]
    transcript.write_text("".join(json.dumps(r) + "\n" for r in rows))
    for remark in ("Nothing more to add.", "Still done."):
        ev = event("SubagentStop", agent_id="a4", agent_type="advisor", agent_transcript_path=str(transcript),
                   last_assistant_message=remark)
        assert second.on_subagent_stop(ev) is None
    assert (project.state_dir / "consults" / "agent-advisor-a4.md").read_text().endswith("Report: A, because X.\n")
    # a parent transcript's own rows are never taken for the subagent's answer
    ev = event("SubagentStop", agent_id="a3", agent_type="advisor", transcript_path=str(transcript))
    assert second.on_subagent_stop(ev) is None
    assert not (project.state_dir / "consults" / "agent-advisor-a3.md").exists()


def test_prune(project, feature, set_config, monkeypatch):
    assert ask(monkeypatch, feature, "review-code") == 0
    assert ask(monkeypatch, feature, "consult", "Keep this?") == 0
    reviews, consults = project.state_dir / "reviews", project.state_dir / "consults"
    old = time.time() - 40 * 86400
    old_review = reviews / "review-code-old-r1.md"
    old_review.write_text("old\n")
    old_consult = consults / "old.md"
    old_consult.write_text("old\n")
    left = reviews / "tmp" / "review-code-leftover"
    git(project.primary, "worktree", "add", "--detach", "-q", str(left), "HEAD")
    fresh_tree = reviews / "tmp" / "review-code-running"
    git(project.primary, "worktree", "add", "--detach", "-q", str(fresh_tree), "HEAD")
    old_job, fresh_job = reviews / "jobs" / "build-old", reviews / "jobs" / "build-running"
    for d in (old_job, fresh_job):
        d.mkdir()
        (d / "prompt.md").write_text("brief\n")
    for p in (old_review, old_consult, left, old_job):
        os.utime(str(p), (old, old))
    assert len(second.prune(project, dry_run=True)) == 4 and old_review.exists() and left.exists()
    removed = second.prune(project)
    assert len(removed) == 4 and all(r.startswith("second: ") for r in removed)
    assert not old_review.exists() and not old_consult.exists() and not left.exists()
    assert not old_job.exists() and fresh_job.exists()
    assert fresh_tree.exists() and len(list(reviews.glob("review-code-*.md"))) == 1
    assert str(left) not in git(project.primary, "worktree", "list")
    assert second.prune(project) == []
    assert len(second.prune(set_config("[second]\nretain_days = 0\n"))) == 4  # the review, the consult and their two dry-run records
