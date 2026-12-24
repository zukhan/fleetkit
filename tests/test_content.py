"""Checks on the role skills, agent definitions, templates and process docs."""
import re

import pytest

from conftest import ROOT

SKILLS = ["chief", "lane", "fixer", "tester", "designer"]
AGENTS = {"builder": 100, "mechanic": 30, "reviewer": 30}
OWNED = ([ROOT / "skills" / s / "SKILL.md" for s in SKILLS]
         + [ROOT / "agents" / (a + ".md") for a in AGENTS]
         + [ROOT / "templates" / n for n in ("CLAUDE.md", "AGENTS.md", "queue.md", "decisions.md",
                                              "for-human.md")]
         + [ROOT / "docs" / n for n in ("roles.md", "process.md", "lessons.md")])
BANNED = ["Maali", "finances", "CoS-", "/Users/", "Opus", "Fable", "Codex", "\u2014"]
IDS = [str(p.relative_to(ROOT)) for p in OWNED]


def frontmatter(path):
    text = path.read_text(encoding="utf-8")
    assert text.startswith("---\n"), "%s has no frontmatter" % path
    head, _, body = text[4:].partition("\n---\n")
    fields = {}
    for line in head.splitlines():
        key, sep, value = line.partition(":")
        assert sep and key.strip() == key and key, "bad frontmatter line in %s: %r" % (path, line)
        fields[key] = value.strip().strip('"')
    return fields, body


def command_surface():
    """{command: set of verbs} parsed from the "Command surface" block of ARCHITECTURE.md."""
    text = (ROOT / "docs" / "ARCHITECTURE.md").read_text(encoding="utf-8")
    block = text.split("## Command surface", 1)[1].split("```")[1]
    surface = {}
    for line in block.splitlines():
        for part in re.split(r"\s{3,}(?=fleet )", line.strip()):  # two commands can share a line
            m = re.match(r"fleet ([a-z]+)\s*(.*)", part)
            if not m:
                continue
            verbs = set()
            for alt in m.group(2).split(" | "):
                first = alt.strip().split(" ")[0] if alt.strip() else ""
                if re.match(r"^[a-z][a-z-]*$", first):
                    verbs.add(first)
            surface.setdefault(m.group(1), set()).update(verbs)
    return surface


def test_command_surface_parses():
    surface = command_surface()
    assert {"take", "release", "list", "mine"} == surface["claim"]
    assert "integrate" in surface["land"] and "review-code" in surface["ask"]
    assert surface["lint"] == set() and surface["sweep"] == set() and "prune" in surface


@pytest.mark.parametrize("name", SKILLS)
def test_skill_frontmatter(name):
    path = ROOT / "skills" / name / "SKILL.md"
    fields, body = frontmatter(path)
    assert fields["name"] == name and len(fields["description"]) > 40
    assert fields["disable-model-invocation"] == "true"
    assert set(fields) <= {"name", "description", "disable-model-invocation", "argument-hint"}
    assert 60 <= len(path.read_text().splitlines()) <= 120
    assert "fleet claim take" in body and "## Never" in body and "## Boot" in body
    assert "fleet ctx stage" in body


@pytest.mark.parametrize("name", sorted(AGENTS))
def test_agent_frontmatter(name):
    path = ROOT / "agents" / (name + ".md")
    fields, body = frontmatter(path)
    assert fields["name"] == name and len(fields["description"]) > 40
    assert int(fields["maxTurns"]) == AGENTS[name] and "model" not in fields
    tools = [t.strip() for t in fields["tools"].split(",")]
    read_only = ["Read", "Grep", "Glob", "Bash"]
    assert tools == (read_only if name == "reviewer" else read_only + ["Edit", "Write"])
    assert 30 <= len(path.read_text().splitlines()) <= 60 and "Report" in body


def test_template_sizes():
    assert len((ROOT / "templates" / "CLAUDE.md").read_text().splitlines()) <= 60
    assert len((ROOT / "templates" / "AGENTS.md").read_text().splitlines()) <= 40
    assert "fleet help" in (ROOT / "templates" / "CLAUDE.md").read_text()


def test_lessons_count_and_headings():
    text = (ROOT / "docs" / "lessons.md").read_text()
    lessons = [l for l in text.splitlines() if l.startswith("- ")]
    assert 25 <= len(lessons) <= 40
    assert 5 <= len(re.findall(r"^## ", text, re.M)) <= 6


@pytest.mark.parametrize("path", OWNED, ids=IDS)
def test_no_source_project_strings_and_no_em_dash(path):
    text = path.read_text(encoding="utf-8")
    for word in BANNED:
        assert word not in text, "%s contains %r" % (path.name, word)


@pytest.mark.parametrize("path", OWNED, ids=IDS)
def test_every_fleet_command_mentioned_exists(path):
    surface = command_surface()
    text = " ".join(path.read_text(encoding="utf-8").split())  # commands may wrap across lines
    for cmd, rest in re.findall(r"\bfleet ([a-z][a-z-]*)((?: [a-z][a-z-]*)?)", text):
        if cmd == "help":
            continue
        assert cmd in surface, "%s mentions unknown command `fleet %s`" % (path.name, cmd)
        verb = rest.strip()
        if surface[cmd] and verb:
            assert verb in surface[cmd], "%s mentions unknown `fleet %s %s`" % (path.name, cmd, verb)
        elif surface[cmd]:
            pytest.fail("%s mentions `fleet %s` without a verb" % (path.name, cmd))
