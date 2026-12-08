"""A SKILL.md that has not changed is not read or tokenized again.

Stall report of 2026-12-05 ("event loop did not run a callback within 4s"):
the loop and all four turn-start workers were inside
``bench.collect_items -> SkillStorage -> discover_all_skills ->
parse_skill_md``.  Every discovery read and tokenized every SKILL.md (196
files, 0.55 s on an idle machine), ``collect_items`` runs it twice, and
every turn start calls ``collect_items``.
"""
import os
import time

import pytest

from app.services import skill_discovery as sd
from app.services.token_service import TokenService


def _write(root, name, body="word " * 50, age=3600.0):
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    md = d / "SKILL.md"
    md.write_text(f"---\nname: {name}\ndescription: about {body.split()[0]}\n---\n{body}\n")
    when = time.time() - age
    os.utime(md, (when, when))
    return md


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A workspace with two skills; counts SKILL.md reads and tokenizations."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ZIYA_HOME", str(home / ".ziya"))
    getattr(sd, "_parse_cache", {}).clear()
    ws = tmp_path / "ws"
    skills = ws / ".ziya" / "skills"
    _write(skills, "alpha")
    _write(skills, "beta", body="other " * 80)

    reads, counted = [], []
    real_parse = sd.parse_skill_md
    real_count = TokenService.count_tokens

    def parse(path):
        if str(path).startswith(str(tmp_path)):
            reads.append(str(path))
        return real_parse(path)

    def count(self, text):
        counted.append(len(text))
        return real_count(self, text)

    monkeypatch.setattr(sd, "parse_skill_md", parse)
    monkeypatch.setattr(TokenService, "count_tokens", count)
    return ws, skills, reads, counted


def _mine(ws, ts, load_body=False):
    found = sd.discover_all_skills(str(ws), ts, load_body=load_body)
    return {s.name: s for s in found if s.skillPath and s.skillPath.startswith(str(ws))}


def _facts(skills):
    return {n: (s.id, s.description, s.tokenCount, s.prompt, s.skillPath, s.createdAt)
            for n, s in skills.items()}


def test_a_second_discovery_reads_and_tokenizes_nothing(world):
    ws, _skills, reads, counted = world
    ts = TokenService()
    first = _mine(ws, ts)
    assert set(first) == {"alpha", "beta"}
    assert len(reads) == 2 and len(counted) == 2          # the path ran
    assert all(s.tokenCount > 0 for s in first.values())

    second = _mine(ws, TokenService())                   # a new service, as each request makes
    assert len(reads) == 2 and len(counted) == 2          # 4 and 4 without the cache
    assert _facts(second) == _facts(first)


def test_the_full_body_comes_from_the_same_read(world):
    ws, _skills, reads, counted = world
    ts = TokenService()
    light = _mine(ws, ts, load_body=False)
    full = _mine(ws, ts, load_body=True)
    assert len(reads) == 2 and len(counted) == 2
    assert light["alpha"].prompt == "" and full["alpha"].prompt.startswith("word word")
    assert light["alpha"].tokenCount == full["alpha"].tokenCount


def test_an_edited_file_is_read_again(world):
    ws, skills, reads, _counted = world
    ts = TokenService()
    before = _mine(ws, ts)["alpha"]
    _write(skills, "alpha", body="changed " * 120, age=1800.0)
    after = _mine(ws, ts)["alpha"]
    assert len(reads) == 3
    assert after.description == "about changed" != before.description
    assert after.tokenCount > before.tokenCount
    # And is remembered in its turn.
    assert _mine(ws, ts)["alpha"].description == "about changed" and len(reads) == 3


def test_a_file_written_a_moment_ago_is_not_remembered(world):
    """Two writes inside one timestamp tick can leave the same size, time
    and inode.  A file that new is read every time."""
    ws, skills, reads, _counted = world
    md = _write(skills, "gamma", body="first " * 10, age=0.0)
    ts = TokenService()
    assert _mine(ws, ts)["gamma"].description == "about first"
    stamp = os.stat(md)
    md.write_text(md.read_text().replace("first", "later"))    # same length, same inode
    os.utime(md, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))    # and the same time
    again = os.stat(md)
    assert (again.st_mtime_ns, again.st_size, again.st_ino) == (
        stamp.st_mtime_ns, stamp.st_size, stamp.st_ino)
    assert _mine(ws, ts)["gamma"].description == "about later"
    assert reads.count(str(md)) == 2


def test_a_deleted_skill_is_gone(world):
    ws, skills, _reads, _counted = world
    ts = TokenService()
    assert "beta" in _mine(ws, ts)
    (skills / "beta" / "SKILL.md").unlink()
    assert set(_mine(ws, ts)) == {"alpha"}


def test_another_token_service_is_asked_itself(world):
    """Only the shipped TokenService's count is remembered; a caller's own
    counter is not answered from it."""
    ws, _skills, _reads, _counted = world

    class Seven:
        def count_tokens(self, text):
            return 7

    real = _mine(ws, TokenService())["alpha"].tokenCount
    assert real > 7
    assert _mine(ws, Seven())["alpha"].tokenCount == 7
    assert _mine(ws, TokenService())["alpha"].tokenCount == real


def test_a_caller_cannot_change_what_is_remembered(world):
    ws, _skills, _reads, _counted = world
    ts = TokenService()
    first = _mine(ws, ts)["alpha"]
    first.description = "overwritten"
    first.name = "zeta"
    again = _mine(ws, ts)
    assert again["alpha"].description == "about word"


def test_skill_storage_list_reads_each_file_once(world, tmp_path):
    """The outer surface: what ``bench.collect_items`` calls for each turn."""
    from app.storage.skills import SkillStorage
    ws, _skills, reads, _counted = world

    def names():
        storage = SkillStorage(tmp_path / "projdir", TokenService(), workspace_path=str(ws))
        return {s.name for s in storage.list()}

    assert {"alpha", "beta"} <= names()
    assert len(reads) == 2                                # 4 without the cache
    assert {"alpha", "beta"} <= names()
    assert len(reads) == 2                                # 8 without the cache
