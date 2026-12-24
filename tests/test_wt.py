import json

import pytest

from conftest import commit_file, git
from fleetkit import FleetError, claims, cli, config, wt


def run(monkeypatch, repo, argv, sid="s-a"):
    monkeypatch.chdir(repo)
    if sid:
        monkeypatch.setenv("FLEETKIT_SESSION_ID", sid)
    else:
        monkeypatch.delenv("FLEETKIT_SESSION_ID", raising=False)
    return cli.main(["wt"] + argv)


def land(repo, slug):
    """Fast-forward the protected branch to the branch, as a landing would."""
    git(repo, "merge", "-q", "--ff-only", slug)


def age_claim(project, name, minutes):
    p = project.state_dir / "claims" / (name + ".json")
    rec = json.loads(p.read_text())
    rec["heartbeat"] -= minutes * 60
    p.write_text(json.dumps(rec))


def test_new_creates_worktree_branch_and_claim(monkeypatch, repo, project, capsys):
    assert run(monkeypatch, repo, ["new", "fix-parser"]) == 0
    path = repo.parent / "proj-fix-parser"
    out = capsys.readouterr().out
    assert str(path) in out and "cd " in out
    assert (path / "README.md").is_file()
    assert git(path, "symbolic-ref", "--short", "HEAD") == "fix-parser"
    c = claims.all(project)[0]
    assert c["name"] == "fix-parser" and c["session_id"] == "s-a" and c["worktree"] == str(path)


def test_new_without_a_session_takes_no_claim(monkeypatch, repo, project, capsys):
    assert run(monkeypatch, repo, ["new", "a1"], sid=None) == 0
    assert "FLEETKIT_SESSION_ID" in capsys.readouterr().out
    assert claims.all(project) == [] and (repo.parent / "proj-a1").is_dir()


def test_new_uses_the_prefix_and_the_start_point(monkeypatch, repo, set_config):
    first = git(repo, "rev-parse", "HEAD")
    commit_file(repo, "later.txt")
    project = set_config('[project]\nworktree_prefix = "wt_"\n')
    path = wt.new(project, "old-base", ref=first)
    assert path == repo.parent / "wt_old-base"
    assert git(path, "rev-parse", "HEAD") == first and not (path / "later.txt").exists()


@pytest.mark.parametrize("slug", ["Upper", "-lead", "has space", "a/b", "", "x..y", "main"])
def test_new_refuses_a_bad_slug(project, slug):
    with pytest.raises(FleetError):
        wt.new(project, slug)


def test_new_refuses_existing_branch_path_claim_and_bad_ref(repo, project):
    git(repo, "branch", "taken")
    with pytest.raises(FleetError) as exc:
        wt.new(project, "taken")
    assert "already exists" in str(exc.value)
    (repo.parent / "proj-dir-there").mkdir()
    with pytest.raises(FleetError) as exc:
        wt.new(project, "dir-there")
    assert "already exists" in str(exc.value)
    with pytest.raises(FleetError):
        wt.new(project, "from-nowhere", ref="no-such-ref")
    claims.take(project, "busy", "s-other")
    with pytest.raises(FleetError) as exc:
        wt.new(project, "busy", sid="s-a")
    assert "s-other" in str(exc.value)
    assert not (repo.parent / "proj-busy").exists()
    assert not git(repo, "branch", "--list", "busy", "from-nowhere", "dir-there")


def test_done_refuses_unmerged_work(monkeypatch, repo, project, capsys):
    path = wt.new(project, "feature", sid="s-a")
    commit_file(path, "f.txt")
    assert run(monkeypatch, repo, ["done", "feature"]) == 1
    err = capsys.readouterr().err
    assert "not merged" in err and "fleet land integrate feature" in err
    assert path.is_dir() and claims.all(project)
    with pytest.raises(SystemExit):  # there is no --force for unmerged work
        run(monkeypatch, repo, ["done", "feature", "--force"])


def test_done_refuses_a_dirty_worktree_and_lists_the_files(repo, project):
    path = wt.new(project, "feature", sid="s-a")
    commit_file(path, "f.txt")
    land(repo, "feature")
    (path / "f.txt").write_text("edited\n")
    (path / "scratch.log").write_text("x\n")
    with pytest.raises(FleetError) as exc:
        wt.done(project, "feature", sid="s-a")
    assert "uncommitted" in str(exc.value) and "f.txt" in str(exc.value)
    with pytest.raises(FleetError):  # tracked changes are never discarded
        wt.done(project, "feature", discard_untracked=True, sid="s-a")
    git(path, "checkout", "--", "f.txt")
    with pytest.raises(FleetError) as exc:
        wt.done(project, "feature", sid="s-a")
    assert "scratch.log" in str(exc.value) and "--discard-untracked" in str(exc.value)
    removed = wt.done(project, "feature", discard_untracked=True, sid="s-a")
    assert len(removed) == 3 and not path.exists()


def test_done_removes_worktree_branch_and_claim(monkeypatch, repo, project, capsys):
    path = wt.new(project, "feature", sid="s-a")
    commit_file(path, "f.txt")
    land(repo, "feature")
    assert run(monkeypatch, repo, ["done", "feature"]) == 0
    out = capsys.readouterr().out
    assert "worktree" in out and "branch feature" in out and "claim feature" in out
    assert not path.exists() and not git(repo, "branch", "--list", "feature")
    assert claims.all(project) == []
    assert run(monkeypatch, repo, ["done", "feature"]) == 1  # nothing by that name any more
    assert run(monkeypatch, repo, ["done", "main"]) == 1


def test_done_respects_a_live_claim_and_the_current_directory(monkeypatch, repo, project):
    path = wt.new(project, "feature", sid="s-owner")
    commit_file(path, "f.txt")
    land(repo, "feature")
    with pytest.raises(FleetError) as exc:
        wt.done(project, "feature", sid="s-chief")
    assert "s-owner" in str(exc.value)
    monkeypatch.chdir(path)
    with pytest.raises(FleetError) as exc:
        wt.done(config.find_project(path), "feature", sid="s-owner")
    assert "cd " in str(exc.value)
    monkeypatch.chdir(repo)
    age_claim(project, "feature", 500)  # a stale claim does not hold the worktree
    assert wt.done(project, "feature", sid="s-chief")


def test_done_handles_a_branch_whose_directory_is_gone(repo, project):
    git(repo, "branch", "leftover")
    assert wt.done(project, "leftover") == ["branch leftover"]


def test_list_shows_state_ahead_and_claim(monkeypatch, repo, project, capsys):
    a = wt.new(project, "open-one", sid="s-a")
    commit_file(a, "a.txt")
    commit_file(a, "b.txt")
    b = wt.new(project, "landed", sid="s-b")
    commit_file(b, "c.txt")
    land(repo, "landed")
    wt.new(project, "fresh")
    rows = dict((r["branch"], r) for r in wt.rows(project))
    assert sorted(rows) == ["fresh", "landed", "open-one"]  # the primary is not listed
    assert rows["open-one"]["merged"] is False and rows["open-one"]["ahead"] == 2
    assert rows["landed"]["merged"] is True and rows["landed"]["ahead"] == 0
    assert rows["fresh"]["fresh"] is True and rows["landed"]["fresh"] is False
    assert rows["open-one"]["claim"]["session_id"] == "s-a" and rows["fresh"]["claim"] is None
    assert rows["open-one"]["last_commit"] > 0
    assert run(monkeypatch, repo, ["list"]) == 0
    out = capsys.readouterr().out
    assert "open-one" in out and "ahead 2" in out and "claimed by s-a" in out and "unclaimed" in out
    assert run(monkeypatch, repo, ["list", "--json"]) == 0
    assert len(json.loads(capsys.readouterr().out)) == 3


def test_sweep_lists_then_removes_only_merged_clean_unclaimed(monkeypatch, repo, project, capsys):
    paths = {}
    for slug, sid in (("landed", "s-a"), ("other", "s-other"), ("dirty", "s-a"), ("open", "s-a")):
        paths[slug] = wt.new(project, slug, sid=sid)
        commit_file(paths[slug], slug + ".txt")
        if slug != "open":
            git(repo, "merge", "-q", "--no-ff", "-m", "land " + slug, slug)
    paths["fresh"] = wt.new(project, "fresh", sid="s-a")
    (paths["dirty"] / "note.txt").write_text("keep me\n")
    assert run(monkeypatch, repo, ["sweep"]) == 0
    out = capsys.readouterr().out
    assert "remove  landed" in out and "--apply" in out
    assert all(p.is_dir() for p in paths.values())  # listing removes nothing
    assert run(monkeypatch, repo, ["sweep", "--apply"]) == 0
    out = capsys.readouterr().out
    assert "removed landed" in out
    for slug, why in (("other", "claimed by live session s-other"), ("dirty", "untracked"),
                      ("open", "not merged"), ("fresh", "no commits yet")):
        assert paths[slug].is_dir()
        assert [ln for ln in out.splitlines() if ln.startswith("keep") and slug in ln and why in ln]
    assert not paths["landed"].exists() and (repo / "README.md").is_file()
    assert sorted(c["name"] for c in claims.all(project)) == ["dirty", "fresh", "open", "other"]
    age_claim(project, "other", 500)
    assert run(monkeypatch, repo, ["sweep", "--apply"]) == 0
    assert not paths["other"].exists()


def test_sweep_leaves_detached_and_internal_worktrees(repo, project, tmp_path):
    git(repo, "worktree", "add", "-q", "--detach", str(tmp_path / "proj-detached"))
    inner = project.state_dir / "watch-tree"
    git(repo, "worktree", "add", "-q", str(inner), "-b", "internal")
    rows = wt.rows(project)
    assert [r["branch"] for r in rows] == [None]
    assert wt._skip_reason(rows[0], None) == "detached HEAD"
