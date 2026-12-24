import pytest

from conftest import commit_file, git
from fleetkit import FleetError, config, ledger, state, watch


def configure(repo, extra=""):
    (repo / "fleet.toml").write_text("[watch]\ntest = 'test ! -f broken'\nmin_gap_minutes = 0\n" + extra)
    git(repo, "commit", "-qam", "config")
    return config.find_project(repo)


def test_empty_test_command_is_an_error(project):
    with pytest.raises(FleetError, match="watch.test"):
        watch.run(project)


def test_red_then_green_with_bisect(repo, capsys):
    project = configure(repo)
    assert watch.run(project) == 0
    assert watch.run(project) == 0 and "has not moved" in capsys.readouterr().out
    commit_file(repo, "fine.txt")
    bad = commit_file(repo, "broken", message="break the build")
    commit_file(repo, "later.txt")
    assert watch.run(project) == 1
    issue = ledger.open_issues(project)[0]
    assert issue["key"] == "watch:main" and issue["sha"] == bad
    assert "break the build" in issue["notes"][-1]["text"]
    run = ledger.latest_run(project, "watch")
    assert run["status"] == "red" and run["log_path"].endswith("watch-%d.log" % run["id"])
    git(repo, "rm", "-q", "broken")
    git(repo, "commit", "-qm", "fix")
    assert watch.run(project) == 0
    assert ledger.open_issues(project) == []
    assert ledger.get_issue(project, issue["id"])["status"] == "resolved"
    assert git(project.state_dir / "land" / "watch-tree", "rev-parse", "HEAD") == git(repo, "rev-parse", "main")


def test_gap_force_lock_and_loop(repo, capsys, monkeypatch):
    project = configure(repo, "")
    (repo / "fleet.toml").write_text("[watch]\ntest = 'true'\nmin_gap_minutes = 60\n")
    git(repo, "commit", "-qam", "gap")
    project = config.find_project(repo)
    assert watch.run(project) == 0
    commit_file(repo, "a.txt")
    assert watch.run(project) == 0 and "min_gap_minutes" in capsys.readouterr().out
    assert len(ledger.runs(project, kind="watch")) == 1
    with state.lock(project, "watch"):
        assert watch.run(project, force=True) == 0 and "in progress" in capsys.readouterr().out
    assert watch.run(project, force=True) == 0 and len(ledger.runs(project, kind="watch")) == 2
    naps = []
    assert watch.loop(project, 1, max_passes=2, sleep=naps.append) == 0 and naps == [60]
    monkeypatch.chdir(repo)
    assert watch.cli("watch", ["status"]) == 0 and "green" in capsys.readouterr().out
