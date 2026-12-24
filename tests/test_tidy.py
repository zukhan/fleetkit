import datetime
import json
import sys
import types

import pytest

from conftest import ROOT, commit_file, tool
from fleetkit import cli, config, session, tidy

TODAY = datetime.date(2030, 6, 15)
QUEUE = (
    "<!-- header\n     second line -->\n"
    "# Queue\n\n"
    "- [ ] add-login: add the login page (lane: -, tier: 1)\n"
    "- [x] fix-crash: stop the crash on empty input (lane: lane-1, tier: 2)\n"
    "- [ ] export: export to csv (lane: lane-2, tier: 3)\n"
)
DECISIONS = (
    "- 2030-01-02 chief: use sqlite for the ledger. Why: no server to run\n"
    "- 2030-06-10 lane-1: keep the old flag. Why: two callers still read it\n"
)
FOR_HUMAN = (
    "- [ ] 2030-06-12 lane-2: pick the export format. Recommendation: csv, cheap to change later\n"
    "- [x] 2030-06-01 chief: approve the new name. Recommendation: yes\n"
)


def ledgers(root, queue=QUEUE, decisions=DECISIONS, for_human=FOR_HUMAN):
    d = root / "fleet"
    d.mkdir(exist_ok=True)
    for name, text in (("queue.md", queue), ("decisions.md", decisions), ("for-human.md", for_human)):
        if text is not None:
            (d / name).write_text(text)
    return d


@pytest.fixture
def plain(tmp_path):
    """A project outside git: root and primary are the same directory and nothing is tracked."""
    d = tmp_path / "plain"
    d.mkdir()
    (d / "fleet.toml").write_text("")
    return config.find_project(d)


def test_parse_row_accepts_the_three_formats():
    q = tidy.parse_row("queue", "- [x] a.b-c_1: do it (now) (lane: lane-1, tier: 2)")
    assert q["slug"] == "a.b-c_1" and q["done"] and q["lane"] == "lane-1" and q["tier"] == "2"
    assert q["what"] == "do it (now)"
    d = tidy.parse_row("decisions", "- 2030-01-02 chief: use sqlite. Why: no server")
    assert d["date"] == datetime.date(2030, 1, 2) and d["who"] == "chief" and d["reason"] == "no server"
    h = tidy.parse_row("for_human", "- [ ] 2030-01-02 lane-1: pick one. Recommendation: the first")
    assert not h["done"] and h["recommendation"] == "the first"


@pytest.mark.parametrize("kind,line", [
    ("queue", "- [ ] no-meta: missing the lane and tier"),
    ("queue", "- [ ] bad tier: x (lane: -, tier: 4)"),
    ("queue", "* [ ] star: x (lane: -, tier: 1)"),
    ("decisions", "- 2030-13-40 chief: bad date. Why: x"),
    ("decisions", "- 2030-01-02 chief: no reason given"),
    ("for_human", "- [ ] lane-1: no date. Recommendation: x"),
    ("for_human", "- [ ] 2030-01-02 lane-1: no recommendation"),
])
def test_parse_row_rejects(kind, line):
    assert tidy.parse_row(kind, line) is None


def test_templates_are_a_three_line_comment_and_lint_clean(plain):
    d = plain.root / "fleet"
    d.mkdir()
    for name in tidy.FILES.values():
        text = (ROOT / "templates" / name).read_text()
        assert len(text.splitlines()) == 3 and text.startswith("<!--") and text.rstrip().endswith("-->")
        (d / name).write_text(text)
    assert tidy.lint(plain) == []
    assert tidy.open_rows(plain) == {"queue": [], "for_human": []}


def test_the_format_in_each_template_header_parses():
    samples = {
        "queue": "- [ ] slug: what (lane: -, tier: 1)",
        "decisions": "- 2030-01-01 who: decision. Why: reason",
        "for_human": "- [ ] 2030-01-01 from: what is needed. Recommendation: text",
    }
    for kind, sample in samples.items():
        assert tidy.parse_row(kind, sample) is not None
        fmt = tidy._FORMATS[kind]
        assert fmt in (ROOT / "templates" / tidy.FILES[kind]).read_text()
        assert fmt in (tidy.__doc__ or "")


def test_open_rows_reads_the_primary_and_tolerates_missing_files(project, repo, worktree):
    assert tidy.open_rows(project) == {"queue": [], "for_human": []}
    ledgers(repo)
    wt = worktree("feature")
    ledgers(wt, queue="- [ ] only-here: not landed (lane: -, tier: 1)\n")
    seen = tidy.open_rows(config.find_project(wt))
    assert seen["queue"] == ["add-login: add the login page (lane: -, tier: 1)",
                             "export: export to csv (lane: lane-2, tier: 3)"]
    assert seen["for_human"] == ["2030-06-12 lane-2: pick the export format. "
                                 "Recommendation: csv, cheap to change later"]


def test_ledger_dir_is_primary_and_edit_dir_is_this_checkout(repo, worktree, set_config):
    set_config('[ledgers]\ndir = "ops/board"\n')
    p = config.find_project(worktree("feature"))
    assert tidy.ledger_dir(p) == repo / "ops" / "board"
    assert tidy.edit_dir(p) == p.root / "ops" / "board" and p.root != repo


def test_lint_clean_and_missing_files(plain):
    assert tidy.lint(plain) == []
    ledgers(plain.root)
    assert tidy.lint(plain) == []


def test_lint_reports_bad_rows_long_rows_duplicates_and_size(tmp_path):
    d = tmp_path / "p"
    d.mkdir()
    (d / "fleet.toml").write_text("[ledgers]\nmax_line = 60\nmax_bytes = 300\n")
    project = config.find_project(d)
    ledgers(d, queue=("- [ ] one: first (lane: -, tier: 1)\n"
                      "some loose note\n"
                      "- [x] one: again (lane: -, tier: 1)\n"
                      "- [ ] long: " + "x" * 60 + " (lane: -, tier: 1)\n"),
            decisions="- 2030-01-02 chief: no reason\n" + "<!-- " + "pad " * 100 + "-->\n",
            for_human=None)
    found = {(p["file"], p["line"]): p["problem"] for p in tidy.lint(project)}
    assert "not a row" in found[("queue.md", 2)]
    assert "duplicate slug 'one' (first on line 1)" in found[("queue.md", 3)]
    assert "over the 60 limit" in found[("queue.md", 4)]
    assert "not a row" in found[("decisions.md", 1)] and "Why:" in found[("decisions.md", 1)]
    assert "over the 300 limit" in found[("decisions.md", None)]
    assert not any(f == "for-human.md" for f, _ in found)


def test_lint_cli_exit_codes_json_and_memory_index(plain, monkeypatch, capsys, tmp_path):
    monkeypatch.chdir(plain.root)
    ledgers(plain.root)
    assert cli.main(["lint"]) == 0
    assert "ok: 3 ledger file(s)" in capsys.readouterr().out
    index = tmp_path / "MEMORY.md"
    index.write_text("".join("- note %d\n" % i for i in range(151)) + "- " + "y" * 300 + "\n")
    assert cli.main(["lint", "--memory-index", str(index), "--json"]) == 1
    problems = json.loads(capsys.readouterr().out)["problems"]
    assert [p["line"] for p in problems] == [None, 152]
    assert "152 lines, over the 150 limit" in problems[0]["problem"]
    (plain.root / "fleet" / "queue.md").write_text("nonsense\n")
    assert cli.main(["lint"]) == 1
    out = capsys.readouterr().out
    assert "queue.md:1: not a row" in out and "1 problem(s)" in out
    assert cli.main(["lint", "--memory-index", str(tmp_path / "absent.md")]) == 1


def test_lint_needs_an_opted_in_project(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["lint"]) == 1
    assert "fleet init" in capsys.readouterr().err


def test_archive_moves_finished_rows_and_old_decisions(plain):
    d = ledgers(plain.root)
    assert tidy.archive_rows(plain, today=TODAY) == {"queue": 1, "decisions": 1, "for_human": 1}
    assert (d / "queue.md").read_text() == QUEUE.replace(
        "- [x] fix-crash: stop the crash on empty input (lane: lane-1, tier: 2)\n", "")
    assert (d / "decisions.md").read_text() == DECISIONS.splitlines(True)[1]
    assert (d / "for-human.md").read_text() == FOR_HUMAN.splitlines(True)[0]
    arch = d / "archive"
    assert (arch / "queue-2030-06.md").read_text().startswith("- [x] fix-crash:")
    assert (arch / "decisions-2030-01.md").read_text() == DECISIONS.splitlines(True)[0]
    assert (arch / "for-human-2030-06.md").read_text() == FOR_HUMAN.splitlines(True)[1]
    assert tidy.lint(plain) == []
    # a second run moves nothing, and a later one appends to the same month's file
    assert tidy.archive_rows(plain, today=TODAY) == {"queue": 0, "decisions": 0, "for_human": 0}
    (d / "queue.md").write_text("- [X] more: done too (lane: -, tier: 1)\n")
    tidy.archive_rows(plain, today=TODAY)
    assert len((arch / "queue-2030-06.md").read_text().splitlines()) == 2
    assert (d / "queue.md").read_text() == ""


def test_archive_dry_run_changes_nothing_and_keeps_unparsed_decisions(plain):
    d = ledgers(plain.root, decisions="- 2001-01-01 someone said so\n" + DECISIONS)
    before = {n: (d / n).read_text() for n in tidy.FILES.values()}
    assert tidy.archive_rows(plain, dry_run=True, today=TODAY) == {"queue": 1, "decisions": 1, "for_human": 1}
    assert before == {n: (d / n).read_text() for n in tidy.FILES.values()} and not (d / "archive").exists()
    tidy.archive_rows(plain, today=TODAY)
    assert (d / "decisions.md").read_text().startswith("- 2001-01-01 someone said so\n")


def test_prune_in_a_worktree_edits_that_checkout_not_the_primary(repo, worktree):
    ledgers(repo)
    for name in tidy.FILES.values():  # tracked files, so the worktree gets its own copies
        commit_file(repo, "fleet/" + name, (repo / "fleet" / name).read_text())
    wt = worktree("tidy")
    result = tidy.prune(config.find_project(wt), today=TODAY)
    assert result["archived"] == {"queue": 1, "decisions": 1, "for_human": 1} and not result["skipped"]
    assert (wt / "fleet" / "archive" / "queue-2030-06.md").is_file()
    assert (repo / "fleet" / "queue.md").read_text() == QUEUE and not (repo / "fleet" / "archive").exists()


def test_prune_in_the_primary_leaves_tracked_ledgers_alone(repo, monkeypatch, capsys):
    ledgers(repo)
    project = config.find_project(repo)
    assert not tidy.prune(project, dry_run=True, today=TODAY)["skipped"]  # untracked: free to edit
    commit_file(repo, "fleet/queue.md", QUEUE)
    result = tidy.prune(project, today=TODAY)
    assert result["skipped"] and result["archived"]["queue"] == 1
    assert (repo / "fleet" / "queue.md").read_text() == QUEUE
    monkeypatch.chdir(repo)
    assert cli.main(["prune"]) == 0
    out = capsys.readouterr().out
    assert "would archive 1 row(s) from queue.md" in out and "fleet wt new" in out


def test_prune_in_the_primary_is_allowed_without_worktrees(set_config, repo):
    project = set_config("[project]\nworktrees = false\n")
    ledgers(repo)
    commit_file(repo, "fleet/queue.md", QUEUE)
    result = tidy.prune(project, today=TODAY)
    assert not result["skipped"] and "fix-crash" not in (repo / "fleet" / "queue.md").read_text()


def _fake(monkeypatch, name, **attrs):
    module = types.ModuleType("fleetkit." + name)
    for key, value in attrs.items():
        setattr(module, key, value)
    monkeypatch.setitem(sys.modules, "fleetkit." + name, module)


def test_prune_state_calls_each_module_and_survives_failures(plain, monkeypatch):
    def boom(project):
        raise RuntimeError("disk on fire")
    for name in tidy.PRUNERS:
        monkeypatch.setitem(sys.modules, "fleetkit." + name, None)  # import raises ImportError
    _fake(monkeypatch, "ctx", prune=lambda project: ["ctx/old-handoff.json"])
    _fake(monkeypatch, "claims", prune=boom)
    _fake(monkeypatch, "inbox")  # importable, no prune function
    _fake(monkeypatch, "second", prune=lambda project: None)
    monkeypatch.setattr(session, "prune", lambda project: 2)
    result = tidy.prune_state(plain)
    assert result["removed"] == {"ctx": ["ctx/old-handoff.json"], "second": [],
                                 "session": ["2 session record(s)"]}
    assert result["errors"] == ["claims: disk on fire"]


def test_prune_cli_dry_run_and_summary(plain, monkeypatch, capsys):
    monkeypatch.chdir(plain.root)
    d = ledgers(plain.root)
    called = []
    for name in tidy.PRUNERS:
        _fake(monkeypatch, name, prune=lambda project, n=name: called.append(n) or [n + "/x"])
    assert cli.main(["prune", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "would archive 1 row(s) from queue.md" in out and "not touched in a dry run" in out
    assert called == [] and (d / "queue.md").read_text() == QUEUE
    assert cli.main(["prune", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert called == list(tidy.PRUNERS) and result["removed"]["ledger"] == ["ledger/x"]
    assert cli.main(["prune"]) == 0
    out = capsys.readouterr().out
    assert "ledger files: nothing to archive" in out and "ctx: removed 1 item(s)" in out
    _fake(monkeypatch, "ctx", prune=lambda project: 1 / 0)
    assert cli.main(["prune"]) == 1
    assert "prune failed in ctx" in capsys.readouterr().out


def test_memory_index_hook(event, repo, set_config, tmp_path):
    index = tmp_path / "memory" / "MEMORY.md"
    index.parent.mkdir()
    index.write_text("- [note](note.md): short\n")
    ev = event("PostToolUse", **tool("Write", file_path=str(index)))
    assert tidy.on_post_tool(ev) is None
    index.write_text("".join("- line %d\n" % i for i in range(200)) + "- " + "z" * 250 + "\n")
    res = tidy.on_post_tool(event("PostToolUse", **tool("Edit", file_path=str(index))))
    assert len(res.context) == 1 and res.deny is None
    text = res.context[0]
    assert "201 lines, over the 150 limit" in text and "1 line(s) over 200 characters" in text
    assert "point to notes" in text and len(text) < 400
    # other tools, other files, a missing file and the off switch all stay silent
    assert tidy.on_post_tool(event("PostToolUse", **tool("Read", file_path=str(index)))) is None
    other = tmp_path / "memory" / "notes.md"
    other.write_text(index.read_text())
    assert tidy.on_post_tool(event("PostToolUse", **tool("Write", file_path=str(other)))) is None
    assert tidy.on_post_tool(event("PostToolUse", **tool("Write", file_path=str(tmp_path / "MEMORY.md")))) is None
    assert tidy.on_post_tool(event("PostToolUse", **tool("Write"))) is None
    set_config("[memory]\nenabled = false\n")
    assert tidy.on_post_tool(event("PostToolUse", **tool("Write", file_path=str(index)))) is None


def test_memory_index_hook_resolves_a_relative_path_and_runs_through_dispatch(hook, repo):
    (repo / "MEMORY.md").write_text("x" * 500 + "\n")
    out = hook("PostToolUse", **tool("Write", file_path="MEMORY.md"))
    assert "over the index limit" in out["hookSpecificOutput"]["additionalContext"]
