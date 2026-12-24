import json

import pytest

from fleetkit import FleetError, claims, cli, dispatch, inbox, state


def run(monkeypatch, repo, argv, sid="s-lane"):
    monkeypatch.chdir(repo)
    if sid:
        monkeypatch.setenv("FLEETKIT_SESSION_ID", sid)
    else:
        monkeypatch.delenv("FLEETKIT_SESSION_ID", raising=False)
    return cli.main(argv)


def rewrite(project, rel, **changes):
    p = project.state_dir / rel
    rec = json.loads(p.read_text())
    rec.update(changes)
    p.write_text(json.dumps(rec))


def test_register_writes_chief_json_and_takes_the_claim(monkeypatch, repo, project, capsys):
    assert inbox.chief(project) is None
    assert run(monkeypatch, repo, ["chief", "show"]) == 1
    assert run(monkeypatch, repo, ["chief", "register", "--name", "coordinator"], sid="s-chief") == 0
    ch = inbox.chief(project)
    assert sorted(ch) == ["name", "registered_at", "session_id"]
    assert ch["session_id"] == "s-chief" and ch["name"] == "coordinator"
    assert claims.all(project)[0]["name"] == "chief"
    capsys.readouterr()
    assert run(monkeypatch, repo, ["chief", "register"], sid="s-chief") == 0  # keeps its name
    assert inbox.chief(project)["name"] == "coordinator"
    assert run(monkeypatch, repo, ["chief", "show"]) == 0
    out = capsys.readouterr().out
    assert "coordinator" in out and "s-chief" in out and "live" in out


def test_register_refuses_while_another_chief_is_live_and_steals_a_stale_one(monkeypatch, repo, project, capsys):
    inbox.register(project, "s-chief", "one")
    assert run(monkeypatch, repo, ["chief", "register"], sid="s-new") == 1
    assert "s-chief" in capsys.readouterr().err
    assert inbox.chief(project)["session_id"] == "s-chief"
    rewrite(project, "claims/chief.json", heartbeat=state.now() - 3 * 3600)
    assert run(monkeypatch, repo, ["chief", "register"], sid="s-new") == 0
    assert "s-chief" in capsys.readouterr().out  # the previous holder is printed
    ch = inbox.chief(project)
    assert ch["session_id"] == "s-new" and ch["name"] == "chief"
    assert run(monkeypatch, repo, ["chief", "register"], sid=None) == 1
    assert "FLEETKIT_SESSION_ID" in capsys.readouterr().err


def test_send_stores_a_note_and_caps_the_text(monkeypatch, project):
    monkeypatch.setenv("FLEETKIT_SESSION_ID", "s-lane")
    claims.take(project, "lane-2", "s-lane")
    note = inbox.send(project, "  blocked on the schema decision  ")
    stored = state.read_json(project.state_dir / "inbox" / (note["id"] + ".json"))
    assert stored["text"] == "blocked on the schema decision" and stored["done"] is False
    assert stored["from"] == "lane-2" and stored["sent_at"] > 0 and stored["id"] == note["id"]
    assert inbox.send(project, "x", sender="tester")["from"] == "tester"
    long = inbox.send(project, "y" * 5000)
    assert len(long["text"]) == 4000 and long["truncated"] is True
    with pytest.raises(FleetError):
        inbox.send(project, "   ")
    assert [n["id"] for n in inbox.unread(project)][0] == note["id"]  # oldest first
    assert len(inbox.unread(project)) == 3


def test_sender_falls_back_to_the_session_id_then_unknown(monkeypatch, project):
    assert inbox.send(project, "a")["from"] == "unknown"
    monkeypatch.setenv("FLEETKIT_SESSION_ID", "s-lane")
    assert inbox.send(project, "b")["from"] == "s-lane"


def test_cli_send_list_done(monkeypatch, repo, project, capsys):
    assert run(monkeypatch, repo, ["inbox", "list"]) == 0
    assert "empty" in capsys.readouterr().out
    assert run(monkeypatch, repo, ["inbox", "send", "first question"]) == 0
    assert "no chief is registered" in capsys.readouterr().out
    inbox.register(project, "s-chief", "coordinator")
    assert run(monkeypatch, repo, ["inbox", "send", "second question", "--from", "lane-9"]) == 0
    out = capsys.readouterr().out
    assert "coordinator" in out and "SendMessage" in out
    ids = [n["id"] for n in inbox.unread(project)]
    assert out.split()[2] == ids[1]
    assert run(monkeypatch, repo, ["inbox", "list"]) == 0
    out = capsys.readouterr().out
    assert "first question" in out and "lane-9" in out
    assert run(monkeypatch, repo, ["inbox", "done", ids[0]]) == 0
    assert [n["id"] for n in inbox.unread(project)] == [ids[1]]
    capsys.readouterr()
    assert run(monkeypatch, repo, ["inbox", "list"]) == 0
    assert "first question" not in capsys.readouterr().out
    assert run(monkeypatch, repo, ["inbox", "list", "--all", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [n["done"] for n in listed] == [True, False]
    assert run(monkeypatch, repo, ["inbox", "done", ids[0]]) == 1  # already done
    assert run(monkeypatch, repo, ["inbox", "done", "no-such-note"]) == 1
    assert run(monkeypatch, repo, ["inbox", "send", ""]) == 1
    assert run(monkeypatch, repo, ["inbox"]) == 2


def test_done_accepts_a_unique_part_of_an_id_and_all(project):
    a = inbox.send(project, "a")
    b = inbox.send(project, "b")
    inbox.send(project, "c")
    with pytest.raises(FleetError) as exc:  # the date prefix matches every note
        inbox.mark_done(project, a["id"][:4])
    assert "matches 3" in str(exc.value)
    assert inbox.mark_done(project, b["id"].split("-")[1]) == [b["id"]]
    assert len(inbox.mark_done(project, "all")) == 2
    assert inbox.unread(project) == []


def test_session_start_note(project, event):
    assert inbox.on_session_start(event("SessionStart", session_id="s-lane")) is None  # no chief
    inbox.register(project, "s-chief", "coordinator")
    res = inbox.on_session_start(event("SessionStart", session_id="s-lane"))
    assert len(res.context) == 1 and res.deny is None
    assert "coordinator" in res.context[0] and "fleet inbox send" in res.context[0]
    assert len(res.context[0]) < 400
    assert inbox.on_session_start(event("SessionStart", session_id="s-lane", agent_id="a1")) is None
    assert inbox.on_session_start(event("SessionStart", session_id="s-chief")) is None  # nothing unread
    inbox.send(project, "one")
    inbox.send(project, "two")
    res = dispatch.run_handlers(event("SessionStart", session_id="s-chief"), ["inbox:on_session_start"])
    assert "2 unread notes" in res.context[0] and "fleet inbox list" in res.context[0]


def test_prune_deletes_old_done_notes_and_very_old_open_ones(project):
    keep_open = inbox.send(project, "open")
    done_new = inbox.send(project, "done recently")
    done_old = inbox.send(project, "done long ago")
    ancient = inbox.send(project, "never read")
    inbox.mark_done(project, done_new["id"])
    inbox.mark_done(project, done_old["id"])
    rewrite(project, "inbox/%s.json" % done_old["id"], done_at=state.now() - 15 * 86400)
    rewrite(project, "inbox/%s.json" % ancient["id"], sent_at=state.now() - 91 * 86400)
    removed = inbox.prune(project)
    assert sorted(removed) == sorted("inbox note " + n["id"] for n in (done_old, ancient))
    left = sorted(p.stem for p in (project.state_dir / "inbox").glob("*.json"))
    assert left == sorted([keep_open["id"], done_new["id"]])
