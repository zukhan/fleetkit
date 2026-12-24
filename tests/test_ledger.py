import json
import sqlite3

import pytest

from fleetkit import FleetError, cli, ledger, state


@pytest.fixture
def fleet(repo, monkeypatch, capsys):
    """fleet(*argv) runs the CLI in the primary clone and returns (exit code, stdout + stderr)."""
    def _run(*argv):
        monkeypatch.chdir(repo)
        capsys.readouterr()
        try:
            rc = cli.main(list(argv))
        except SystemExit as exc:  # argparse usage errors
            rc = exc.code
        captured = capsys.readouterr()
        return rc, captured.out + captured.err
    return _run


def test_database_is_created_in_wal_mode_with_a_schema_version(project):
    assert ledger.latest_run(project) is None
    path = project.state_dir / "land" / "ledger.sqlite3"
    assert path.is_file()
    conn = sqlite3.connect(str(path))
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA user_version").fetchone()[0] == ledger.SCHEMA_VERSION
        conn.execute("PRAGMA user_version = 99")
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(FleetError, match="newer fleetkit"):
        ledger.open_issues(project)


def test_runs_are_recorded_and_the_latest_is_per_kind(project):
    first = ledger.record_run(project, "watch", "a" * 40, "green", branch="main")
    second = ledger.record_run(project, "watch", "b" * 40, "red", detail={"exit": 1}, log_path="/x/log")
    ledger.record_run(project, "preflight", "c" * 40, "green")
    latest = ledger.latest_run(project, "watch")
    assert second == first + 1
    assert (latest["id"], latest["status"], latest["sha"]) == (second, "red", "b" * 40)
    assert latest["detail"] == {"exit": 1} and latest["log_path"] == "/x/log" and latest["ended_at"]
    assert ledger.latest_run(project, "preflight")["status"] == "green"
    assert ledger.latest_run(project, "landing") is None
    assert [r["id"] for r in ledger.runs(project, kind="watch", status="green")] == [first]
    ledger.set_run(project, first, log_path="/y/log")
    assert ledger.runs(project, kind="watch", limit=5)[1]["log_path"] == "/y/log"
    with pytest.raises(ValueError):
        ledger.record_run(project, "nightly", "d" * 40, "green")
    with pytest.raises(ValueError):
        ledger.record_run(project, "watch", "d" * 40, "green", colour="blue")


def test_file_issue_is_idempotent_on_an_unresolved_key(project):
    a = ledger.file_issue(project, "watch:main", "tests failed", detail="one", run_id=1)
    b = ledger.file_issue(project, "watch:main", "test_x failed", detail="two", run_id=2)
    other = ledger.file_issue(project, "docs:links", "broken link")
    assert a == b and other != a
    issue = ledger.get_issue(project, a)
    assert (issue["title"], issue["detail"], issue["run_id"], issue["status"]) == ("test_x failed", "two", 2, "open")
    assert "seen again in run 2" in issue["notes"][-1]["text"]
    assert [i["id"] for i in ledger.open_issues(project)] == [a, other]

    ledger.set_issue(project, a, status="claimed", owner="fixer")
    assert ledger.file_issue(project, "watch:main", "still red") == a
    assert ledger.get_issue(project, a)["status"] == "claimed"       # a claim survives a repeat
    assert ledger.get_issue(project, a)["owner"] == "fixer"

    ledger.set_issue(project, a, status="fixed")
    assert [i["id"] for i in ledger.open_issues(project)] == [other]  # fixed is not open
    assert ledger.file_issue(project, "watch:main", "red again") == a  # the fix did not hold
    reopened = ledger.get_issue(project, a)
    assert reopened["status"] == "open" and "reopened" in reopened["notes"][-1]["text"]

    ledger.set_issue(project, a, status="resolved")
    fresh = ledger.file_issue(project, "watch:main", "a new failure")
    assert fresh != a and len(ledger.issues(project, include_resolved=True)) == 3


def test_set_issue_refuses_bad_input_and_notes_are_capped(project):
    issue_id = ledger.file_issue(project, "k", "t")
    with pytest.raises(FleetError, match="no issue 999"):
        ledger.set_issue(project, 999, status="resolved")
    with pytest.raises(FleetError, match="status must be"):
        ledger.set_issue(project, issue_id, status="done")
    with pytest.raises(ValueError):
        ledger.set_issue(project, issue_id, colour="blue")
    assert ledger.get_issue(project, 999) is None
    for n in range(ledger.NOTES_KEEP + 5):
        ledger.add_note(project, issue_id, "note %d" % n)
    notes = ledger.get_issue(project, issue_id)["notes"]
    assert len(notes) == ledger.NOTES_KEEP and notes[-1]["text"] == "note %d" % (ledger.NOTES_KEEP + 4)


def test_landings_are_recorded_newest_first(project):
    ledger.record_landing(project, "one", "t1", "b1", "m1", by="alice",
                          checks=[{"name": "merge", "status": "ok"}])
    ledger.record_landing(project, "two", "t2", "b2", "m2", by="bob", override_reason="urgent fix")
    rows = ledger.landings(project, 5)
    assert [r["branch"] for r in rows] == ["two", "one"]
    assert rows[0]["override_reason"] == "urgent fix" and rows[0]["by"] == "bob" and rows[0]["at"]
    assert rows[1]["checks"] == [{"name": "merge", "status": "ok"}] and rows[1]["override_reason"] is None
    assert len(ledger.landings(project, 1)) == 1


def test_issues_cli_walks_an_issue_through_its_life(fleet, project):
    rc, out = fleet("issues", "file", "--key", "watch:main", "--title", "test_pay failed", "--detail", "trace")
    assert rc == 0 and "issue 1" in out
    assert fleet("issues", "file", "--key", "watch:main", "--title", "test_pay failed")[1].startswith("issue 1")
    rc, out = fleet("issues", "list")
    assert rc == 0 and "watch:main: test_pay failed" in out and "open" in out and "0.0h" in out
    assert fleet("issues", "claim", "1")[0] == 2                       # --owner is required
    rc, out = fleet("issues", "claim", "1", "--owner", "fixer")
    assert rc == 0 and "[claimed]" in out and "fixer" in out
    assert "no unresolved issues" in fleet("issues", "list", "--owner", "nobody")[1]
    assert fleet("issues", "reassign", "1", "--owner", "lane-2")[0] == 0
    assert fleet("issues", "note", "1", "bisect points at the parser")[0] == 0
    assert "[fixed]" in fleet("issues", "fixed", "1", "--sha", "abc1234")[1]
    rc, out = fleet("issues", "show", "1")
    assert rc == 0 and "trace" in out and "lane-2" in out
    for text in ("claimed by fixer", "reassigned to lane-2", "bisect points at the parser",
                 "marked fixed by commit abc1234"):
        assert text in out
    assert fleet("issues", "resolve", "1")[0] == 0
    assert "no unresolved issues" in fleet("issues", "list")[1]
    rows = json.loads(fleet("issues", "list", "--all", "--json")[1])
    assert [(r["id"], r["status"], r["owner"]) for r in rows] == [(1, "resolved", "lane-2")]
    assert json.loads(fleet("issues", "show", "1", "--json")[1])["key"] == "watch:main"


def test_issues_cli_refusals(fleet):
    rc, out = fleet("issues", "show", "42")
    assert rc == 1 and "no issue 42" in out
    assert fleet("issues", "resolve", "42")[0] == 1
    assert fleet("issues")[0] == 2
    assert fleet("issues", "file", "--key", "only-a-key")[0] == 2


def test_prune_deletes_old_runs_resolved_issues_and_their_logs(project, set_config, monkeypatch):
    project = set_config("[land]\nretain_days = 2\n")
    logs = project.state_dir / "land" / "logs"
    logs.mkdir(parents=True)
    old = state.now() - 5 * 86400
    names = ("old.log", "kept-newest.log", "recent.log")
    for name in names:
        (logs / name).write_text("x\n")
    ledger.record_run(project, "watch", "a" * 40, "red", started_at=old, ended_at=old,
                      log_path=logs / "old.log")
    newest_old = ledger.record_run(project, "preflight", "b" * 40, "green", started_at=old,
                                   ended_at=old, log_path=logs / "kept-newest.log")
    recent = ledger.record_run(project, "watch", "c" * 40, "green", log_path=logs / "recent.log")
    outside = project.primary / "README.md"
    ledger.record_run(project, "watch", "d" * 40, "red", started_at=old, ended_at=old, log_path=outside)
    ledger.record_run(project, "watch", "e" * 40, "green")
    stale_tmp = project.state_dir / "land" / "tmp" / "stale"
    stale_tmp.mkdir(parents=True)
    (stale_tmp / "f").write_text("x")
    import os
    os.utime(str(stale_tmp), (old, old))

    keep_open = ledger.file_issue(project, "old:open", "still open")
    gone = ledger.file_issue(project, "old:resolved", "long done")
    fresh = ledger.file_issue(project, "new:resolved", "just done")
    ledger.set_issue(project, fresh, status="resolved")
    with monkeypatch.context() as m:
        m.setattr(state, "now", lambda: old)
        ledger.set_issue(project, gone, status="resolved")
        ledger.set_issue(project, keep_open, owner="someone")

    planned = ledger.prune(project, dry_run=True)
    assert (logs / "old.log").exists() and ledger.get_issue(project, gone) is not None
    removed = ledger.prune(project)
    assert removed == planned
    assert any("runs" in line for line in removed) and any("issues" in line for line in removed)
    assert "land/logs/old.log" in removed and "land/tmp/stale" in removed
    assert not (logs / "old.log").exists() and not stale_tmp.exists()
    assert (logs / "recent.log").exists() and (logs / "kept-newest.log").exists()
    assert outside.exists()                                    # never deletes outside its own dir
    ids = [r["id"] for r in ledger.runs(project, limit=50)]
    assert newest_old in ids and recent in ids and len(ids) == 3   # newest of each kind is kept
    assert ledger.get_issue(project, gone) is None
    assert ledger.get_issue(project, keep_open) is not None and ledger.get_issue(project, fresh) is not None
    assert ledger.prune(project) == []
