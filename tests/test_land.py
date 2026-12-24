import json
import os
import re
import subprocess

import pytest

from conftest import commit_file, git
from fleetkit import cli, config, land, ledger

_V = [int(x) for x in re.findall(r"\d+", subprocess.check_output(["git", "--version"]).decode())[:2]]
pytestmark = pytest.mark.skipif(_V < [2, 38], reason="git 2.38+ is needed for merge-tree --write-tree")


@pytest.fixture
def fleet(repo, monkeypatch, capsys):
    def _run(*argv):
        monkeypatch.chdir(repo)
        monkeypatch.delenv("FLEETKIT_LANDING", raising=False)
        capsys.readouterr()
        try:
            rc = cli.main(list(argv))
        except SystemExit as exc:
            rc = exc.code
        captured = capsys.readouterr()
        return rc, captured.out + captured.err
    return _run


def configure(repo, text):
    (repo / "fleet.toml").write_text(text)
    git(repo, "commit", "-qam", "config")
    return config.find_project(repo)


def branch_with(worktree, slug, name="feat.txt", text="x\n"):
    wt = worktree(slug)
    commit_file(wt, name, text)
    return wt


def test_clean_landing_builds_a_merge_commit(repo, worktree, fleet, project):
    branch_with(worktree, "feat")
    base = commit_file(repo, "main.txt")
    rc, out = fleet("land", "integrate", "feat")
    assert rc == 0 and "fleet wt done feat" in out
    parents = git(repo, "log", "-1", "--format=%P").split()
    assert parents[0] == base and len(parents) == 2 and (repo / "feat.txt").exists()
    row = ledger.landings(project, 5)[0]
    assert (row["branch"], row["base"], row["merged_sha"]) == ("feat", base, git(repo, "rev-parse", "HEAD"))
    assert row["tree"] == git(repo, "rev-parse", "HEAD^{tree}") and row["override_reason"] is None
    rc, out = fleet("land", "integrate", "feat")
    assert rc == 0 and "nothing to land" in out


def test_fast_forward_lands_the_branch_tip(repo, worktree, fleet):
    wt = branch_with(worktree, "feat")
    assert fleet("land", "integrate", "feat")[0] == 0
    assert git(repo, "rev-parse", "main") == git(wt, "rev-parse", "HEAD")


def test_conflict_dirty_primary_and_missing_branch_refuse(repo, worktree, fleet):
    branch_with(worktree, "feat", "README.md", "theirs\n")
    base = commit_file(repo, "README.md", "ours\n")
    (repo / "README.md").write_text("dirty\n")
    rc, out = fleet("land", "check", "feat")
    assert rc == 1 and "README.md" in out and "uncommitted" in out and "2 refusal" in out
    assert fleet("land", "integrate", "feat", "--override", "really urgent", "--by", "a")[0] == 1
    assert git(repo, "rev-parse", "main") == base
    assert fleet("land", "check", "nope")[0] == 1


def test_failing_preflight_refuses_and_override_records(repo, worktree, fleet):
    project = configure(repo, "[land]\npreflight = ['test -f feat.txt', 'echo boom-marker; exit 3']\n")
    branch_with(worktree, "feat")
    rc, out = fleet("land", "check", "feat")
    assert rc == 1 and "boom-marker" in out and "exit 3" in out and "Log:" in out
    assert not list((project.state_dir / "land" / "tmp").iterdir())
    assert fleet("land", "integrate", "feat", "--override", "really urgent")[0] == 2
    rc, out = fleet("land", "integrate", "feat", "--override", "really urgent", "--by", "alice")
    assert rc == 0 and (repo / "feat.txt").exists()
    row = ledger.landings(project, 1)[0]
    assert (row["by"], row["override_reason"]) == ("alice", "really urgent")
    assert "overridden" in [c["status"] for c in row["checks"]]


def test_secret_scan_sees_the_landing_range(repo, worktree, fleet):
    configure(repo, "[land]\nsecret_scan = 'git log --format=%s {range} | grep -q leak && exit 1 || exit 0'\n")
    wt = branch_with(worktree, "feat")
    assert fleet("land", "check", "feat")[0] == 0
    commit_file(wt, "b.txt", message="leak")
    rc, out = fleet("land", "check", "feat")
    assert rc == 1 and "secret-scan" in out


@pytest.mark.parametrize("mode,code", [("off", 0), ("warn", 0), ("refuse", 1)])
def test_stop_the_line(repo, worktree, fleet, mode, code):
    project = configure(repo, "[land]\nstop_the_line = '%s'\n" % mode)
    branch_with(worktree, "feat")
    assert fleet("land", "check", "feat")[0] == 0
    ledger.record_run(project, "watch", "a" * 40, "red")
    rc, out = fleet("land", "check", "feat")
    assert rc == code and ("stop-the-line" in out) == (mode != "off")
    assert fleet("land", "integrate", "feat", "--override", "known red, fix landing", "--by", "a")[0] == 0


def test_hook_blocks_plain_merges_and_allows_integrate(repo, worktree, fleet, monkeypatch):
    monkeypatch.delenv("FLEETKIT_LANDING", raising=False)
    foreign = repo / ".git" / "hooks" / "reference-transaction"
    foreign.parent.mkdir(exist_ok=True)
    foreign.write_text("#!/bin/sh\necho \"$1\" >> \"$(dirname \"$0\")/seen\"\n")
    foreign.chmod(0o755)
    assert fleet("land", "install")[0] == 0 and fleet("land", "install")[0] == 0
    assert "hook: installed" in fleet("land", "status")[1]
    branch_with(worktree, "feat")
    base = git(repo, "rev-parse", "main")
    assert subprocess.run(["git", "merge", "-q", "feat"], cwd=str(repo), stderr=subprocess.PIPE).returncode != 0
    assert git(repo, "rev-parse", "main") == base
    git(repo, "reset", "-q", "--hard")
    git(repo, "branch", "other")                       # other refs are free
    assert fleet("land", "integrate", "feat")[0] == 0 and git(repo, "rev-parse", "main") != base
    assert "prepared" in (foreign.parent / "seen").read_text()   # the chained hook ran
    assert fleet("land", "uninstall")[0] == 0
    assert "seen" in foreign.read_text() and not foreign.with_name(land.CHAINED).exists()
    git(repo, "config", "core.hooksPath", "elsewhere")
    assert fleet("land", "install")[0] == 1


def run_hook(repo, lines, landing=False):
    """Run the installed hook the way git does for the "prepared" state, with ``lines`` on stdin."""
    env = dict(os.environ)
    env.pop("FLEETKIT_LANDING", None)
    if landing:
        env["FLEETKIT_LANDING"] = "1"
    hook = repo / ".git" / "hooks" / "reference-transaction"
    return subprocess.run(["sh", str(hook), "prepared"], cwd=str(repo), env=env, stderr=subprocess.PIPE,
                          input="".join(line + "\n" for line in lines).encode()).returncode


def test_hook_refuses_deleting_the_protected_branch(repo, fleet):
    # What git writes on the hook's stdin is in githooks(5): "<old> <new> <ref>", with a new value
    # of all zeros for a deletion and an old value of all zeros when no old value was checked,
    # which is how a forced branch delete arrives.
    assert fleet("land", "install")[0] == 0
    sha, zero = git(repo, "rev-parse", "main"), "0" * 40
    main = " refs/heads/main"
    assert run_hook(repo, [zero + " " + zero + main]) == 1           # delete, no old value checked
    assert run_hook(repo, [sha + " " + zero + main]) == 1            # delete, old value checked
    assert run_hook(repo, [zero + " " + sha + " refs/heads/a", zero + " " + zero + main]) == 1
    assert run_hook(repo, [zero + " " + sha[::-1] + main]) == 1      # forced update
    assert run_hook(repo, [sha + " " + sha + main]) == 0             # no change
    assert run_hook(repo, [zero + " " + zero + main], landing=True) == 0
    assert run_hook(repo, [zero + " " + zero + " refs/heads/other"]) == 0
    assert run_hook(repo, [sha + " " + zero + " refs/heads/mainline"]) == 0
    assert run_hook(repo, [zero + " " + sha + " refs/tags/main"]) == 0


def test_hook_against_real_git(repo, worktree, fleet, monkeypatch):
    monkeypatch.delenv("FLEETKIT_LANDING", raising=False)
    assert fleet("land", "install")[0] == 0
    wt = branch_with(worktree, "feat")
    base, tip = git(repo, "rev-parse", "main"), git(wt, "rev-parse", "HEAD")

    def refused(cwd, *args):
        proc = subprocess.run(["git"] + list(args), cwd=str(cwd), stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE)
        return proc.returncode != 0 and b"fleet land integrate" in proc.stderr

    assert refused(wt, "update-ref", "refs/heads/main", tip)         # forced update from elsewhere
    assert refused(repo, "reset", "-q", "--hard", tip)
    assert git(repo, "rev-parse", "main") == base
    git(repo, "reset", "-q", "--hard")                               # a reset that moves nothing
    git(repo, "branch", "other", tip)                                # other refs: create, move, tag
    git(repo, "branch", "-f", "other", base)
    git(repo, "tag", "v1", tip)
    git(repo, "pack-refs", "--all")                                  # housekeeping still works
    assert not (repo / ".git" / "refs" / "heads" / "main").exists()
    assert git(repo, "rev-parse", "main") == base
    assert fleet("land", "integrate", "feat")[0] == 0 and git(repo, "rev-parse", "main") == tip


def test_on_stop_pushes_once_per_sha(repo, tmp_path, event):
    git(tmp_path, "init", "-q", "--bare", "remote.git")
    git(repo, "remote", "add", "origin", str(tmp_path / "remote.git"))
    project = configure(repo, "[land]\nauto_push = true\n")
    git(repo, "push", "-q", "origin", "main")
    assert land.on_stop(event("Stop")) is None
    record = project.state_dir / "land" / "dryrun.json"
    assert not record.exists()                         # nothing ahead, nothing pushed
    commit_file(repo, "new.txt")
    assert land.on_stop(event("Stop", agent_id="a1")) is None and not record.exists()
    land.on_stop(event("Stop"))
    land.on_stop(event("Stop"))
    import json
    assert json.loads(record.read_text()) == [["git", "push", "origin", "main"]]


def test_dry_run_value_other_than_one_does_not_push(repo, tmp_path, event, monkeypatch):
    monkeypatch.setenv("FLEETKIT_DRYRUN", "true")
    git(tmp_path, "init", "-q", "--bare", "remote.git")
    git(repo, "remote", "add", "origin", str(tmp_path / "remote.git"))
    project = configure(repo, "[land]\nauto_push = true\n")
    git(repo, "push", "-q", "origin", "main")
    commit_file(repo, "new.txt")
    land.on_stop(event("Stop"))
    assert (project.state_dir / "land" / "dryrun.json").exists()
    assert git(repo, "rev-parse", "origin/main") != git(repo, "rev-parse", "main")


def test_failed_push_is_recorded_shown_and_retried(repo, tmp_path, worktree, fleet, monkeypatch):
    monkeypatch.setenv("FLEETKIT_DRYRUN", "0")
    git(repo, "remote", "add", "origin", str(tmp_path / "missing.git"))
    project = configure(repo, "[land]\nauto_push = true\n")
    branch_with(worktree, "feat")
    rc, out = fleet("land", "integrate", "feat")
    assert rc == 0 and "landed feat" in out and "the landing is local only" in out
    record = json.loads((project.state_dir / "land" / "pushed.json").read_text())
    assert record["result"] == "failed" and record["error"]
    rc, out = fleet("land", "status")
    assert rc == 0 and "NOT PUSHED" in out and "FAILED" in out and "fleet land status --push" in out
    assert fleet("land", "status", "--push")[0] == 1          # still no remote: failed again
    git(tmp_path, "init", "-q", "--bare", "missing.git")
    rc, out = fleet("land", "status", "--push")
    assert rc == 0 and "NOT PUSHED" not in out and "up to date" in out
    assert git(repo, "rev-parse", "origin/main") == git(repo, "rev-parse", "main")


def test_refusal_raised_as_an_error_exits_one(repo, worktree, fleet, monkeypatch):
    branch_with(worktree, "feat")
    real = land.evaluate

    def moved(project, branch, **kw):
        rep = real(project, branch, **kw)
        commit_file(repo, "late.txt")                         # the base moves during the checks
        return rep

    monkeypatch.setattr(land, "evaluate", moved)
    rc, out = fleet("land", "integrate", "feat")
    assert rc == 1 and "fleet land:" in out and "Nothing was landed" in out
    assert not (repo / "feat.txt").exists()
