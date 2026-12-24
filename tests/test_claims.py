import json

import pytest

from fleetkit import FleetError, claims, cli, dispatch, state


def age(project, name, minutes):
    """Move a claim's clock back, as if ``minutes`` had passed without a heartbeat."""
    p = project.state_dir / "claims" / (name + ".json")
    rec = json.loads(p.read_text())
    rec["heartbeat"] -= minutes * 60
    rec["claimed_at"] -= minutes * 60
    p.write_text(json.dumps(rec))
    return rec


def run(monkeypatch, repo, argv, sid="s-a"):
    monkeypatch.chdir(repo)
    if sid:
        monkeypatch.setenv("FLEETKIT_SESSION_ID", sid)
    else:
        monkeypatch.delenv("FLEETKIT_SESSION_ID", raising=False)
    return cli.main(argv)


def test_take_creates_one_file_with_the_documented_fields(project):
    c = claims.take(project, "lane-1", "s-a", what="parser rewrite", worktree="/tmp/x")
    stored = state.read_json(project.state_dir / "claims" / "lane-1.json")
    assert sorted(stored) == ["claimed_at", "heartbeat", "host", "name", "session_id", "what", "worktree"]
    assert stored["session_id"] == "s-a" and stored["what"] == "parser rewrite"
    assert c["stale"] is False and c["age_minutes"] == 0
    assert [x["name"] for x in claims.all(project)] == ["lane-1"]
    assert claims.for_session(project, "s-a")[0]["name"] == "lane-1"
    assert claims.for_session(project, "s-b") == [] and claims.for_session(project, None) == []


def test_take_refuses_a_name_held_by_another_session(project):
    claims.take(project, "lane-1", "s-a", what="parser")
    with pytest.raises(FleetError) as exc:
        claims.take(project, "lane-1", "s-b")
    assert "s-a" in str(exc.value) and "live" in str(exc.value) and "parser" in str(exc.value)
    with pytest.raises(FleetError) as exc:  # a live claim cannot be stolen
        claims.take(project, "lane-1", "s-b", steal=True)
    assert "live" in str(exc.value)
    assert claims.all(project)[0]["session_id"] == "s-a"


def test_stale_claim_needs_steal_and_reports_the_previous_holder(project):
    claims.take(project, "lane-1", "s-a")
    age(project, "lane-1", 121)
    assert claims.all(project)[0]["stale"] is True
    assert claims.all(project)[0]["age_minutes"] >= 121
    with pytest.raises(FleetError) as exc:
        claims.take(project, "lane-1", "s-b")
    assert "stale" in str(exc.value) and "--steal" in str(exc.value)
    c = claims.take(project, "lane-1", "s-b", steal=True)
    assert c["session_id"] == "s-b" and c["previous"]["session_id"] == "s-a"
    assert "previous" not in state.read_json(project.state_dir / "claims" / "lane-1.json")


def test_ttl_comes_from_config(set_config):
    project = set_config("[claims]\nttl_minutes = 5\n")
    claims.take(project, "fixer", "s-a")
    age(project, "fixer", 6)
    assert claims.take(project, "fixer", "s-b", steal=True)["session_id"] == "s-b"


def test_retaking_your_own_claim_refreshes_it(project):
    claims.take(project, "lane-1", "s-a", what="first")
    before = age(project, "lane-1", 500)
    c = claims.take(project, "lane-1", "s-a")
    assert c["stale"] is False and c["what"] == "first"
    assert c["heartbeat"] > before["heartbeat"] and c["claimed_at"] == before["claimed_at"]


def test_take_needs_a_session_and_a_name(project):
    with pytest.raises(FleetError) as exc:
        claims.take(project, "lane-1", None)
    assert "FLEETKIT_SESSION_ID" in str(exc.value)
    with pytest.raises(FleetError):
        claims.take(project, "  ", "s-a")
    assert claims.take(project, "a/b c", "s-a")["name"] == "a_b_c"  # one safe file name


def test_release(project):
    claims.take(project, "lane-1", "s-a")
    with pytest.raises(FleetError) as exc:
        claims.release(project, "lane-1", "s-b")
    assert "s-a" in str(exc.value)
    assert claims.release(project, "lane-1", "s-a") is True
    assert claims.release(project, "lane-1", "s-a") is False
    claims.take(project, "lane-1", "s-a")
    assert claims.release(project, "lane-1") is True  # no session id: force
    assert claims.all(project) == []


def test_heartbeat_refreshes_only_the_main_sessions_own_claims(project, event):
    claims.take(project, "lane-1", "s-a")
    claims.take(project, "lane-2", "s-b")
    age(project, "lane-1", 500)
    age(project, "lane-2", 500)
    assert claims.on_heartbeat(event("Stop", session_id="s-a", agent_id="agent-1")) is None
    assert claims.all(project)[0]["stale"] is True  # a subagent does not refresh
    res = dispatch.run_handlers(event("Stop", session_id="s-a"), ["claims:on_heartbeat"])
    assert res.context == [] and res.block is None
    by_name = dict((c["name"], c) for c in claims.all(project))
    assert by_name["lane-1"]["stale"] is False and by_name["lane-2"]["stale"] is True
    assert claims.on_heartbeat(event("UserPromptSubmit", session_id="s-none")) is None


def test_prune_removes_claims_stale_for_a_week(project):
    claims.take(project, "old", "s-a")
    claims.take(project, "stale", "s-a")
    claims.take(project, "live", "s-a")
    age(project, "old", 8 * 1440 + 121)
    age(project, "stale", 3 * 1440)
    removed = claims.prune(project)
    assert len(removed) == 1 and "old" in removed[0]
    assert [c["name"] for c in claims.all(project)] == ["live", "stale"]


def test_cli_take_list_mine_release(monkeypatch, repo, project, capsys):
    assert run(monkeypatch, repo, ["claim", "take", "lane-1", "--what", "parser"]) == 0
    assert run(monkeypatch, repo, ["claim", "take", "lane-1"], sid="s-b") == 1
    assert "s-a" in capsys.readouterr().err
    assert run(monkeypatch, repo, ["claim", "take", "lane-2"], sid="s-b") == 0
    capsys.readouterr()
    assert run(monkeypatch, repo, ["claim", "list", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [c["name"] for c in listed] == ["lane-1", "lane-2"] and listed[0]["stale"] is False
    assert run(monkeypatch, repo, ["claim", "mine"], sid="s-b") == 0
    out = capsys.readouterr().out
    assert "lane-2" in out and "lane-1" not in out
    assert run(monkeypatch, repo, ["claim", "release", "lane-1"], sid="s-b") == 1
    assert run(monkeypatch, repo, ["claim", "release", "lane-1"]) == 0
    assert run(monkeypatch, repo, ["claim", "release", "lane-1"]) == 1  # nothing left to release
    assert run(monkeypatch, repo, ["claim", "release", "lane-2", "--force"], sid=None) == 0
    assert claims.all(project) == []


def test_cli_steal_prints_the_previous_holder(monkeypatch, repo, project, capsys):
    claims.take(project, "lane-1", "s-old", what="abandoned")
    age(project, "lane-1", 200)
    assert run(monkeypatch, repo, ["claim", "take", "lane-1", "--steal"]) == 0
    assert "s-old" in capsys.readouterr().out


def test_cli_without_a_session_id(monkeypatch, repo, capsys):
    assert run(monkeypatch, repo, ["claim", "take", "lane-1"], sid=None) == 1
    assert "FLEETKIT_SESSION_ID" in capsys.readouterr().err
    assert run(monkeypatch, repo, ["claim", "mine"], sid=None) == 1
    assert run(monkeypatch, repo, ["claim", "list"], sid=None) == 0  # listing needs no identity
    assert "no claims" in capsys.readouterr().out
    assert run(monkeypatch, repo, ["claim"], sid=None) == 2
