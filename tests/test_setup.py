import os
import subprocess

import pytest

from conftest import git, make_payload
from fleetkit import cli, config, session, setup


def _fresh(tmp_path, monkeypatch):
    d = tmp_path / "fresh"
    d.mkdir()
    git(d, "init", "-q", "-b", "main")
    git(d, "commit", "-q", "--allow-empty", "-m", "init")
    monkeypatch.chdir(d)
    return d


def test_init_writes_config_and_ledgers_once(tmp_path, monkeypatch, capsys):
    d = _fresh(tmp_path, monkeypatch)
    assert config.find_project(d) is None
    assert cli.main(["init"]) == 0
    assert config.find_project(d).cfg.get("context.soft") == 150000
    for name in ("queue.md", "decisions.md", "for-human.md", "RESUME_STATE.template.md"):
        assert (d / "fleet" / name).is_file(), name
    (d / "fleet.toml").write_text("[context]\nsoft = 5\n")
    (d / "fleet" / "queue.md").write_text("mine\n")
    assert cli.main(["init"]) == 0
    assert (d / "fleet.toml").read_text().startswith("[context]")
    assert (d / "fleet" / "queue.md").read_text() == "mine\n"
    assert cli.main(["init", "--force"]) == 0
    assert config.find_project(d).cfg.get("context.soft") == 150000
    assert not (d / "CLAUDE.md").exists()


def test_init_claude_md_block_is_replaced_not_duplicated(tmp_path, monkeypatch):
    d = _fresh(tmp_path, monkeypatch)
    (d / "CLAUDE.md").write_text("# My project\n\nkeep me\n")
    assert cli.main(["init", "--claude-md", "--agents-md"]) == 0
    assert cli.main(["init", "--claude-md"]) == 0
    text = (d / "CLAUDE.md").read_text()
    assert text.startswith("# My project\n\nkeep me\n")
    assert text.count(setup.START) == 1 and text.count(setup.END) == 1
    assert setup.START in (d / "AGENTS.md").read_text()


def test_doctor_reports_unconfigured_then_configured(tmp_path, monkeypatch, capsys):
    d = _fresh(tmp_path, monkeypatch)
    assert cli.main(["doctor"]) == 0
    assert "fleet init" in capsys.readouterr().out
    cli.main(["init"])
    levels = {name: level for level, name, _ in setup.checks()}
    assert levels["config"] == "ok" and levels["state"] == "ok" and levels["hooks"] == "warn"
    session.touch(config.find_project(d), make_payload("SessionStart", d))
    assert {n: l for l, n, _ in setup.checks()}["hooks"] == "ok"
    (d / "fleet.toml").write_text("[context\n")
    assert cli.main(["doctor"]) == 1
    (d / "fleet.toml").write_text('[project]\nprotected_branch = "nope"\n')
    assert cli.main(["doctor", "--json"]) == 1


def test_doctor_warns_about_a_hard_line_that_is_too_low(tmp_path, monkeypatch):
    d = _fresh(tmp_path, monkeypatch)
    cli.main(["init"])

    def line(body):
        (d / "fleet.toml").write_text("[context]\n" + body)
        return {name: (level, text) for level, name, text in setup.checks()}.get("context lines")

    assert line("") is None                                   # the defaults are fine
    assert line("soft = 150000\nhard = 0\n") is None          # 0 switches the hard line off
    level, text = line("soft = 150000\nhard = 150000\n")
    assert level == "warn" and "not above context.soft" in text
    level, text = line("soft = 50000\nhard = 90000\n")
    assert level == "warn" and "below 100000" in text


INIT_FILES = {"fleet.toml", "fleet/queue.md", "fleet/decisions.md", "fleet/for-human.md",
              "fleet/RESUME_STATE.template.md"}


def _head_files(d):
    return set(git(d, "show", "--name-only", "--format=", "HEAD").split())


def test_init_without_commit_says_both_ways_to_commit(tmp_path, monkeypatch, capsys):
    d = _fresh(tmp_path, monkeypatch)
    assert cli.main(["init"]) == 0
    out = capsys.readouterr().out
    assert "fleet init --commit" in out and "your own terminal" in out
    assert "guard refuses" in out
    assert git(d, "rev-list", "--count", "HEAD") == "1"  # nothing was committed
    # The files written by a plain init are picked up by a later --commit.
    assert cli.main(["init", "--commit"]) == 0
    assert _head_files(d) == INIT_FILES
    assert "Commit fleet.toml" not in capsys.readouterr().out


def test_init_commit_commits_only_its_files_and_leaves_the_rest(tmp_path, monkeypatch, capsys):
    d = _fresh(tmp_path, monkeypatch)
    (d / "staged.txt").write_text("staged by the user\n")
    git(d, "add", "staged.txt")
    (d / "stray.txt").write_text("untracked\n")
    assert cli.main(["init", "--commit"]) == 0
    out = capsys.readouterr().out
    assert "committed on main" in out
    assert _head_files(d) == INIT_FILES
    assert git(d, "log", "-1", "--format=%s") == setup.COMMIT_MESSAGE
    assert sorted(git(d, "status", "--porcelain").splitlines()) == ["?? stray.txt", "A  staged.txt"]


def test_init_commit_again_is_a_no_op_until_a_file_changes(tmp_path, monkeypatch, capsys):
    d = _fresh(tmp_path, monkeypatch)
    assert cli.main(["init", "--commit"]) == 0
    head = git(d, "rev-parse", "HEAD")
    capsys.readouterr()
    assert cli.main(["init", "--commit"]) == 0
    assert "nothing to commit" in capsys.readouterr().out
    assert git(d, "rev-parse", "HEAD") == head
    with (d / "fleet.toml").open("a") as fh:
        fh.write("\n# edited by hand\n")
    (d / "notes.txt").write_text("not a file init owns\n")
    assert cli.main(["init", "--commit", "--claude-md"]) == 0
    assert _head_files(d) == {"fleet.toml", "CLAUDE.md"}
    assert git(d, "status", "--porcelain") == "?? notes.txt"


def test_init_commit_refuses_outside_a_git_repository(tmp_path, monkeypatch, capsys):
    d = tmp_path / "plain"
    d.mkdir()
    monkeypatch.chdir(d)
    assert cli.main(["init", "--commit"]) == 1
    assert "not a git repository" in capsys.readouterr().err
    assert not (d / "fleet.toml").exists()
    assert cli.main(["init"]) == 0  # without --commit a plain directory is still set up
    assert (d / "fleet.toml").is_file()


def test_init_commit_refuses_during_a_merge_and_on_a_detached_head(tmp_path, monkeypatch, capsys):
    d = _fresh(tmp_path, monkeypatch)
    git(d, "checkout", "-q", "-b", "side")
    git(d, "commit", "-q", "--allow-empty", "-m", "side")
    git(d, "checkout", "-q", "main")
    git(d, "merge", "-q", "--no-ff", "--no-commit", "side")
    assert cli.main(["init", "--commit"]) == 1
    assert "merge is in progress" in capsys.readouterr().err
    assert not (d / "fleet.toml").exists()
    git(d, "merge", "--abort")
    git(d, "checkout", "-q", "--detach")
    assert cli.main(["init", "--commit"]) == 1
    assert "detached" in capsys.readouterr().err
    assert not (d / "fleet.toml").exists()


def test_init_commit_refuses_an_ignored_ledger_directory(tmp_path, monkeypatch, capsys):
    d = _fresh(tmp_path, monkeypatch)
    (d / ".gitignore").write_text("fleet/\n")
    head = git(d, "rev-parse", "HEAD")
    assert cli.main(["init", "--commit"]) == 1
    assert "ignored by git" in capsys.readouterr().err
    assert git(d, "rev-parse", "HEAD") == head


def test_init_commit_passes_the_landing_hook(tmp_path, monkeypatch, capsys):
    d = _fresh(tmp_path, monkeypatch)
    assert cli.main(["init", "--commit"]) == 0
    assert cli.main(["land", "install"]) == 0
    with pytest.raises(subprocess.CalledProcessError):  # the hook is live for an ordinary commit
        git(d, "commit", "-q", "--allow-empty", "-m", "by hand")
    head = git(d, "rev-parse", "HEAD")
    with (d / "fleet.toml").open("a") as fh:
        fh.write("\n# edited by hand\n")
    assert cli.main(["init", "--commit"]) == 0
    assert git(d, "rev-parse", "HEAD") != head and _head_files(d) == {"fleet.toml"}
