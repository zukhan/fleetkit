import json
import sys
import types

import pytest

import fleetkit
from conftest import commit_file, git
from fleetkit import FleetError, claims, cli, inbox, state, sweep


def stub(monkeypatch, name, **funcs):
    """Stand in for another subsystem's module, whether or not the real one exists yet."""
    mod = types.ModuleType("fleetkit." + name)
    for key, value in funcs.items():
        setattr(mod, key, value)
    monkeypatch.setitem(sys.modules, "fleetkit." + name, mod)
    monkeypatch.setattr(fleetkit, name, mod, raising=False)
    return mod


def missing(monkeypatch, name):
    monkeypatch.setitem(sys.modules, "fleetkit." + name, None)
    monkeypatch.delattr(fleetkit, name, raising=False)


@pytest.fixture(autouse=True)
def others(monkeypatch):
    stub(monkeypatch, "tidy", open_rows=lambda project: {"queue": [], "for_human": []})
    stub(monkeypatch, "ledger", latest_run=lambda project, kind="watch": None,
         open_issues=lambda project: [])


def run(monkeypatch, repo, capsys, *argv):
    monkeypatch.chdir(repo)
    assert cli.main(["sweep"] + list(argv)) == 0
    return capsys.readouterr().out


def test_first_sweep_shows_the_state_and_the_second_shows_nothing(monkeypatch, repo, project, capsys):
    out = run(monkeypatch, repo, capsys)
    assert "latest landings on main:" in out and "init" in out
    cursor = state.read_json(project.state_dir / "sweep" / "cursor.json")
    assert cursor["sha"] == git(repo, "rev-parse", "HEAD")
    assert sorted(cursor) == ["claims", "inbox_ids", "rows", "sha", "time"]
    out = run(monkeypatch, repo, capsys)
    assert out.startswith("nothing changed since ") and len(out.splitlines()) == 1


def test_landings_since_the_cursor_first_parent_and_capped(monkeypatch, repo, worktree, capsys):
    run(monkeypatch, repo, capsys)
    wt = worktree("feature")
    commit_file(wt, "a.txt", message="inner commit one")
    commit_file(wt, "b.txt", message="inner commit two")
    git(repo, "merge", "-q", "--no-ff", "-m", "land feature", "feature")
    commit_file(repo, "c.txt", message="direct commit")
    out = run(monkeypatch, repo, capsys)
    assert "landings on main (2):" in out and "land feature" in out and "direct commit" in out
    assert "inner commit" not in out and "sweep: 2 landings" in out
    for i in range(23):
        commit_file(repo, "f%d.txt" % i, message="landing %d" % i)
    out = run(monkeypatch, repo, capsys)
    assert "landings on main (23):" in out and "... and 3 more" in out
    assert len([ln for ln in out.splitlines() if "landing " in ln]) == 20
    git(repo, "reset", "-q", "--hard", "HEAD~24")  # the cursor's commit is gone from main
    assert "rewound or rewritten" in run(monkeypatch, repo, capsys)


def test_claim_changes_and_stale_claims(monkeypatch, repo, project, capsys):
    claims.take(project, "lane-1", "s-a", what="parser")
    out = run(monkeypatch, repo, capsys)
    assert "held: lane-1, session s-a (parser)" in out
    claims.take(project, "lane-2", "s-b")
    out = run(monkeypatch, repo, capsys)
    assert "new: lane-2, session s-b" in out and "lane-1" not in out
    claims.release(project, "lane-2")
    p = project.state_dir / "claims" / "lane-1.json"
    rec = json.loads(p.read_text())
    rec["heartbeat"] -= 3 * 3600
    p.write_text(json.dumps(rec))
    out = run(monkeypatch, repo, capsys)
    assert "released: lane-2 (was session s-b)" in out and "stale: lane-1, session s-a" in out
    assert "stale: lane-1" in run(monkeypatch, repo, capsys)  # stale claims are listed until handled
    claims.take(project, "lane-1", "s-c", steal=True)
    assert "new holder: lane-1, session s-c (was session s-a)" in run(monkeypatch, repo, capsys)
    assert run(monkeypatch, repo, capsys).startswith("nothing changed")


def test_new_inbox_notes_are_shown_once_and_shortened(monkeypatch, repo, project, capsys):
    run(monkeypatch, repo, capsys)
    inbox.send(project, "blocked: " + "x" * 400, sender="lane-3")
    out = run(monkeypatch, repo, capsys)
    assert "inbox (1 new, 1 unread)" in out and "from lane-3: blocked: xxx" in out
    line = [ln for ln in out.splitlines() if "from lane-3" in ln][0]
    assert line.endswith("...") and len(line) < 300
    assert "sweep: 1 new note" in out
    assert run(monkeypatch, repo, capsys).startswith("nothing changed")
    assert "inbox (1 new, 1 unread)" in run(monkeypatch, repo, capsys, "--all")


def test_open_rows_come_from_tidy_and_only_new_ones_print(monkeypatch, repo, capsys):
    rows = {"queue": ["- [ ] lane-1: rewrite the parser"], "for_human": ["- pick a licence"]}
    stub(monkeypatch, "tidy", open_rows=lambda project: rows)
    out = run(monkeypatch, repo, capsys)
    assert "queue (1 open):" in out and "rewrite the parser" in out
    assert "for the human (1 open):" in out and "pick a licence" in out
    assert run(monkeypatch, repo, capsys).startswith("nothing changed")
    rows["queue"].append("- [ ] lane-2: add the importer")
    out = run(monkeypatch, repo, capsys)
    assert "queue (2 open):" in out and "add the importer" in out and "rewrite the parser" not in out
    assert "for the human" not in out


def test_quiet_worktree_with_a_live_claim(monkeypatch, repo, set_config, worktree, capsys):
    project = set_config("[sweep]\nquiet_hours = 1\n")
    wt = worktree("feature")
    claims.take(project, "feature", "s-a", worktree=str(wt))
    claims.take(project, "lane-1", "s-b")  # no worktree: never reported as quiet
    out = run(monkeypatch, repo, capsys)
    assert "quiet worktrees" not in out
    real = state.now
    monkeypatch.setattr(state, "now", lambda: real() + 90 * 60)  # under the 120 minute claim ttl
    out = run(monkeypatch, repo, capsys)
    assert "quiet worktrees:" in out and "feature: no commit for 1.5 h (session s-a" in out
    assert "sweep: 1 quiet" in out


def test_red_watch_run_and_open_issues(monkeypatch, repo, capsys):
    stub(monkeypatch, "ledger", open_issues=lambda project: [{"id": 1}, {"id": 2}],
         latest_run=lambda project, kind="watch": {"id": 7, "status": "red", "sha": "abcdef0123456789"})
    out = run(monkeypatch, repo, capsys)
    assert "main:" in out and "RED at abcdef0123" in out and "2 open issues" in out
    assert "main is red, 2 open issues" in out.splitlines()[-1]
    stub(monkeypatch, "ledger", open_issues=lambda project: [],
         latest_run=lambda project, kind="watch": {"id": 8, "status": "green", "sha": "abc"})
    assert run(monkeypatch, repo, capsys).startswith("nothing changed")


def test_sweep_survives_a_missing_or_failing_subsystem(monkeypatch, repo, project, capsys):
    def refuse(project):
        raise FleetError("fleet/queue.md is missing")
    stub(monkeypatch, "tidy", open_rows=refuse)
    missing(monkeypatch, "ledger")
    inbox.send(project, "still delivered")
    out = run(monkeypatch, repo, capsys)
    assert "still delivered" in out and "latest landings on main" in out
    assert "unavailable: queue and for-human items (fleet/queue.md is missing)" in out
    assert "unavailable: watch runs and issues" in out
    missing(monkeypatch, "tidy")
    out = run(monkeypatch, repo, capsys)
    assert "unavailable: queue" in out and out.splitlines()[-1].startswith("nothing changed")


def test_all_peek_and_json(monkeypatch, repo, project, capsys):
    claims.take(project, "lane-1", "s-a")
    out = run(monkeypatch, repo, capsys, "--peek")
    assert "held: lane-1" in out
    assert not (project.state_dir / "sweep" / "cursor.json").exists()
    assert "held: lane-1" in run(monkeypatch, repo, capsys)
    assert run(monkeypatch, repo, capsys).startswith("nothing changed")
    out = run(monkeypatch, repo, capsys, "--all")
    assert "held: lane-1" in out and "latest landings on main" in out
    report = json.loads(run(monkeypatch, repo, capsys, "--all", "--json"))
    assert [s["title"] for s in report["sections"]] == ["latest landings on main", "claims"]
    assert report["unavailable"] == [] and report["since"] is None
    report = json.loads(run(monkeypatch, repo, capsys, "--json"))
    assert report["sections"] == [] and report["summary"] == "nothing changed"
