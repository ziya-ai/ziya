"""A turn start discovers the skills once.

Stall reports of 2026-12-21: every ``ziya-turn-ui`` worker was in
``resolve_bench_prompt -> bench.prompt_inputs -> SkillStorage.list ->
discover_all_skills`` (directory walks and stats), and the report's own
figures give the turn on screen 155 to 341 s of waiting for one of those
workers.  ``prompt_inputs`` listed the skills twice (once for the bench
items, once for the always-on set), a third time under an agent overlay,
and loaded the body of each always-on file skill with ``storage.get``,
which discovers every skill again to return one.

Real SkillStorage over real SKILL.md files; discoveries are counted at
``discover_all_skills``.
"""
import pytest

from app.services import bench as svc
from app.services import skill_discovery as sd
from app.services.token_service import TokenService
from app.storage.skills import SkillStorage

PID = "p1"
NAMES = ("alpha-skill", "beta-skill", "gamma-skill")


def _make_skill(root, name):
    d = root / name
    (d / "scripts").mkdir(parents=True)
    (d / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: about {name}\n---\nBODY-OF-{name}\n")
    (d / "scripts" / "run.py").write_text("print('x')\n")
    return d


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ZIYA_HOME", str(home / ".ziya"))
    project = tmp_path / "ws"
    dirs = {n: _make_skill(project / ".skills", n) for n in NAMES}
    storage = SkillStorage(tmp_path / "projects" / PID, TokenService(),
                           workspace_path=str(project))
    monkeypatch.setattr(svc, "_skill_storage", lambda pid: storage)
    monkeypatch.setattr(svc, "_mcp_items", lambda: [])
    import app.mcp.builtin_tools as bt
    monkeypatch.setattr(bt, "is_builtin_category_enabled", lambda c: True)
    for n in NAMES:
        svc.place(PID, None, f"skill:{n}", "project", "always")

    discoveries, real = [], sd.discover_all_skills

    def counting(*a, **k):
        discoveries.append(k.get("load_body", True))
        return real(*a, **k)

    monkeypatch.setattr(sd, "discover_all_skills", counting)
    return storage, dirs, discoveries


def test_a_turn_start_with_three_pinned_file_skills_discovers_once(env):
    storage, dirs, discoveries = env
    pi = svc.prompt_inputs(PID, None)
    # The path ran and its result reached the prompt: every body, with the
    # resource manifest that only a loaded body carries.
    assert sorted(pi.always_names) == sorted(NAMES)
    for n in NAMES:
        assert f"[Active Skill: {n}]\nBODY-OF-{n}" in pi.system_prompt_addition
        assert f"Skill directory: {dirs[n]}" in pi.system_prompt_addition
    assert pi.system_prompt_addition.count("<file>scripts/run.py</file>") == 3
    # One listing, bodies unloaded.  Five without the fix: two listings and
    # one full discovery per pinned skill.
    assert discoveries == [False]


def test_the_body_read_directly_is_what_storage_get_returns(env):
    storage, dirs, discoveries = env
    listed = {s.name: s for s in storage.list()}
    for n in NAMES:
        assert listed[n].prompt == ""                       # control: list() leaves it out
        direct = svc._with_body(storage, listed[n])
        via_get = storage.get(listed[n].id)
        skip = {"lastUsedAt"}                               # stamped "now" by each discovery
        assert direct.model_dump(exclude=skip) == via_get.model_dump(exclude=skip)
        assert direct.prompt == f"BODY-OF-{n}" and direct.resourceManifest


def test_an_edited_skill_file_is_read_at_the_next_turn(env):
    import os
    import time
    storage, dirs, discoveries = env
    assert "BODY-OF-alpha-skill" in svc.prompt_inputs(PID, None).system_prompt_addition
    md = dirs["alpha-skill"] / "SKILL.md"
    md.write_text(md.read_text().replace("BODY-OF-alpha-skill", "REWRITTEN-BODY"))
    old = time.time() - 600
    os.utime(md, (old, old))                                # not a racy stamp: remembered
    text = svc.prompt_inputs(PID, None).system_prompt_addition
    assert "REWRITTEN-BODY" in text and "BODY-OF-alpha-skill" not in text


def test_a_stored_skill_is_used_as_listed(env):
    """A stored (JSON) skill comes from list() with its prompt: no lookup."""
    storage, dirs, discoveries = env
    builtin = next(s for s in storage.list() if s.isBuiltIn and s.prompt)
    gets = []
    real_get = storage.get
    storage.get = lambda sid: (gets.append(sid), real_get(sid))[1]
    assert svc._with_body(storage, builtin) is builtin
    assert gets == []


def test_a_skill_whose_file_is_gone_falls_back_to_the_lookup(env):
    storage, dirs, discoveries = env
    listed = {s.name: s for s in storage.list()}
    (dirs["beta-skill"] / "SKILL.md").unlink()
    del discoveries[:]
    out = svc._with_body(storage, listed["beta-skill"])
    assert discoveries == [True]                            # storage.get ran its discovery
    assert out is listed["beta-skill"]                      # and found nothing: as before


def test_load_skill_body_refuses_what_is_not_a_skill_directory(env, tmp_path):
    storage, dirs, discoveries = env
    listed = {s.name: s for s in storage.list()}
    stored = next(s for s in storage.list() if s.isBuiltIn)
    assert sd.load_skill_body(stored) is None               # no skillPath
    sop = listed["alpha-skill"].model_copy(update={"skillPath": str(tmp_path / "x.sop.md")})
    (tmp_path / "x.sop.md").write_text("# sop\n")
    assert sd.load_skill_body(sop) is None                  # a file, not a directory
    renamed = listed["alpha-skill"].model_copy(update={"name": "someone-else"})
    assert sd.load_skill_body(renamed) is None              # the file names another skill


def test_passing_a_listing_to_collect_items_does_not_list_again(env):
    storage, dirs, discoveries = env
    skills = storage.list()
    del discoveries[:]
    with_listing = svc.collect_items(PID, skills=skills)
    assert discoveries == []
    without = svc.collect_items(PID)
    assert discoveries == [False]
    # Same items; a listing orders file skills by the time it was made.
    assert sorted(i.spec.key for i in with_listing) == sorted(i.spec.key for i in without)
    assert any(i.spec.key == "skill:alpha-skill" for i in with_listing)
