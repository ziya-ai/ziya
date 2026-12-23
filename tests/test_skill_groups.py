"""
Default "by package" grouping in open core (app/utils/skill_groups.py), with
no capability metadata provider registered: each way a skill gets onto a
machine yields the group path the Bench files it under, read through
``bench.collect_items`` (what GET /bench serves), plus the install fix for a
skill whose source folder and SKILL.md name differ.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import app.plugins as plugins
from app.services import bench as svc
from app.services import skill_sources as ss
from app.services.token_service import TokenService
from app.storage.skills import SkillStorage
from app.utils import skill_groups as sg

PID = "proj1"


def _skill(root: Path, folder: str, name: str = "") -> Path:
    d = root / folder
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(f"---\nname: {name or d.name}\ndescription: d\n---\nBody.\n")
    return d


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "userhome"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "zhome"))
    project = tmp_path / "repo"
    project.mkdir()
    storage = SkillStorage(tmp_path / "zhome" / "projects" / PID, TokenService(), workspace_path=str(project))
    monkeypatch.setattr(svc, "_skill_storage", lambda pid: storage)
    monkeypatch.setattr(svc, "_mcp_items", lambda: [])
    monkeypatch.setattr(svc, "_builtin_items", lambda: [])
    monkeypatch.setattr(svc, "_project_root", lambda pid: str(project))
    monkeypatch.setattr(plugins, "_capability_metadata_providers", [])
    sg._json_cache.clear()
    sg._text_cache.clear()
    return tmp_path, home, project


def _groups() -> dict:
    return {i.name: i.groups for i in svc.collect_items(PID) if i.spec.kind == "skill" and i.provenance != "builtin"}


def _checkout(path: Path, remote: str = "") -> Path:
    (path / ".git").mkdir(parents=True)
    (path / ".git" / "config").write_text(
        '[core]\n\tbare = false\n' + (f'[remote "origin"]\n\turl = {remote}\n' if remote else ""))
    return path


# -- the rows of the table ----------------------------------------------------

def test_ziya_install_is_filed_under_its_source_and_saved_group(env):
    tmp, home, _ = env
    src = tmp / "src"
    for n in ("alpha", "beta"):
        _skill(src / "skills" / "docs", n)
    _skill(src / "skills", "gamma")
    ss.add_source({"id": "local", "kind": "folder", "path": str(src), "name": "Team Skills"})
    root = ss.install_root(None, "user")
    for n in ("alpha", "beta", "gamma"):
        ss.install_skill("local", n, root)
    prov = json.loads((root / "alpha" / ss.PROVENANCE_FILE).read_text())
    assert prov["source_name"] == "Team Skills" and prov["group"] == ["docs"]
    g = _groups()
    assert g["alpha"] == [["Team Skills", "docs"]] and g["beta"] == [["Team Skills", "docs"]]
    assert g["gamma"] == [["Team Skills"]]
    # The record alone carries it: removing the source changes nothing.
    ss.remove_source("local")
    assert _groups()["alpha"] == [["Team Skills", "docs"]]


def test_global_lock_gives_repo_then_plugin(env):
    _, home, _ = env
    agents = home / ".agents" / "skills"
    for n in ("pdf", "docx", "xlsx", "loose"):
        _skill(agents, n)
    entry = lambda plugin=None: {"source": "anthropics/skills", "sourceType": "github",  # noqa: E731
                                 "sourceUrl": "https://github.com/anthropics/skills.git",
                                 "skillFolderHash": "x", **({"pluginName": plugin} if plugin else {})}
    (home / ".agents" / ".skill-lock.json").write_text(json.dumps({"version": 3, "skills": {
        "pdf": entry("document-skills"), "docx": entry("document-skills"), "xlsx": entry()}}))
    g = _groups()
    assert g["pdf"] == [["anthropics/skills", "document-skills"]] == g["docx"]
    assert g["xlsx"] == [["anthropics/skills"]]
    assert g["loose"] == []                       # the positive cases above prove the lock was read


def test_global_lock_honours_xdg_state_home(env, monkeypatch):
    tmp, home, _ = env
    _skill(home / ".agents" / "skills", "pdf")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp / "state"))
    (tmp / "state" / "skills").mkdir(parents=True)
    (tmp / "state" / "skills" / ".skill-lock.json").write_text(
        json.dumps({"version": 3, "skills": {"pdf": {"source": "o/r"}}}))
    assert _groups()["pdf"] == [["o/r"]]


def test_a_users_own_skill_is_not_filed_under_a_locked_name(env):
    tmp, home, _ = env
    _skill(home / ".agents" / "skills", "pdf")
    _skill(tmp / "zhome" / "skills", "pdf")         # the .ziya copy wins discovery
    (home / ".agents" / ".skill-lock.json").write_text(
        json.dumps({"version": 3, "skills": {"pdf": {"source": "anthropics/skills"}}}))
    items = {i.name: i for i in svc.collect_items(PID)}
    assert items["pdf"].groups == []
    # The same lock does file the copy it governs.
    assert sg.skill_group("pdf", str(home / ".agents" / "skills" / "pdf")) == ["anthropics/skills"]


def test_project_lock_gives_repo(env):
    _, _, project = env
    _skill(project / ".agents" / "skills", "review")
    (project / "skills-lock.json").write_text(json.dumps({"version": 2, "skills": {
        "review": {"source": "acme/reviews", "sourceType": "github", "computedHash": "h"}}}))
    assert _groups()["review"] == [["acme/reviews"]]


def test_link_to_checkout_gives_remote_then_declared_group(env):
    tmp, _, _ = env
    co = _checkout(tmp / "work" / "team-skills", "git@github.com:acme/team-skills.git")
    for n in ("pager", "runbook"):
        _skill(co / "skills" / "oncall", n)
    _skill(co / "skills", "sql-review")
    root = tmp / "zhome" / "skills"
    root.mkdir(parents=True)
    for d in (co / "skills" / "oncall" / "pager", co / "skills" / "oncall" / "runbook", co / "skills" / "sql-review"):
        (root / d.name).symlink_to(d, target_is_directory=True)
    g = _groups()
    assert g["pager"] == [["acme/team-skills", "oncall"]] == g["runbook"]
    assert g["sql-review"] == [["acme/team-skills"]]


def test_checkout_without_a_remote_uses_its_folder_and_marketplace_plugins(env):
    tmp, _, _ = env
    co = _checkout(tmp / "work" / "kit")
    for n in ("a1", "a2", "b1", "b2"):
        _skill(co / "skills", n)
    (co / ".claude-plugin").mkdir()
    (co / ".claude-plugin" / "marketplace.json").write_text(json.dumps({"plugins": [
        {"name": "alpha-set", "source": "./", "skills": ["./skills/a1", "./skills/a2"]},
        {"name": "beta-set", "skills": ["./skills/b1", "./skills/b2"]},
        {"name": "remote", "source": {"source": "github", "repo": "x/y"}, "skills": ["./skills/a1"]}]}))
    root = tmp / "zhome" / "skills"
    root.mkdir(parents=True)
    for n in ("a1", "a2", "b1", "b2"):
        (root / n).symlink_to(co / "skills" / n, target_is_directory=True)
    g = _groups()
    assert g["a1"] == [["kit", "alpha-set"]] and g["b2"] == [["kit", "beta-set"]]


def test_link_to_a_folder_that_is_no_checkout_stays_ungrouped(env):
    tmp, _, _ = env
    _skill(tmp / "elsewhere", "stray")
    root = tmp / "zhome" / "skills"
    root.mkdir(parents=True)
    (root / "stray").symlink_to(tmp / "elsewhere" / "stray", target_is_directory=True)
    assert _groups()["stray"] == []


def test_folders_under_a_root_are_the_groups(env):
    tmp, _, _ = env
    root = tmp / "zhome" / "skills"
    _skill(root / "writing", "essay")
    _skill(root / "writing", "memo")
    _skill(root, "loose")
    g = _groups()
    assert g["essay"] == [["writing"]] == g["memo"] and g["loose"] == []


def test_the_toggle_has_something_to_show_with_no_plugin(env):
    """The client offers "by package" only when some item has a group."""
    tmp, _, _ = env
    _skill(tmp / "zhome" / "skills" / "writing", "essay")
    assert plugins.get_capability_metadata_providers() == []
    assert any(i.groups for i in svc.collect_items(PID))


def test_a_plugin_group_is_kept_and_the_default_not_added(env, monkeypatch):
    tmp, _, _ = env
    _skill(tmp / "zhome" / "skills" / "writing", "essay")

    class P:
        def describe(self, kind, name, path=None, config=None):
            return {"groups": [["Pkg", "Comp"]] if name == "essay" else [], "default": None}
    monkeypatch.setattr(plugins, "_capability_metadata_providers", [P()])
    assert _groups()["essay"] == [["Pkg", "Comp"]]


# -- pruning ------------------------------------------------------------------

def test_levels_that_say_nothing_are_dropped():
    out = sg.prune({
        "a": ["repo", "docs"], "b": ["repo", "docs"], "c": ["repo"],     # docs: kept
        "d": ["repo", "solo"],                                            # one skill: dropped
        "e": ["other", "all"], "f": ["other", "all"],                     # holds all of its parent: dropped
        "g": ["lone", "x"],                                               # the package row itself stays
    })
    assert out == {"a": ["repo", "docs"], "b": ["repo", "docs"], "c": ["repo"], "d": ["repo"],
                   "e": ["other"], "f": ["other"], "g": ["lone"]}


def test_remote_names():
    def name(url, tmp):
        return sg._remote_name(_checkout(tmp, url))
    import tempfile
    cases = {"https://github.com/vercel-labs/agent-skills.git": "vercel-labs/agent-skills",
             "git@github.com:acme/team-skills.git": "acme/team-skills",
             "ssh://git.example.com/acme/tools": "acme/tools",
             "/srv/git/tools.git": "tools"}
    for i, (url, want) in enumerate(cases.items()):
        with tempfile.TemporaryDirectory() as t:
            assert name(url, Path(t) / f"c{i}") == want, url


# -- Find > Install: folder name differs from the SKILL.md name -----------------

def test_install_names_the_folder_after_the_skill_so_it_appears(env):
    tmp, _, _ = env
    src = tmp / "src"
    _skill(src, "react-best-practices", name="vercel-react-best-practices")
    _skill(src, "plain")
    ss.add_source({"id": "v", "kind": "folder", "path": str(src), "name": "vercel-labs/agent-skills"})
    root = ss.install_root(None, "user")
    rec = ss.install_skill("v", "react-best-practices", root)
    assert Path(rec["path"]) == root / "vercel-react-best-practices" and rec["name"] == "vercel-react-best-practices"
    assert not (root / "react-best-practices").exists()
    # The source's folder name is kept for update checks.
    assert rec["remote_id"] == "react-best-practices"
    assert ss.update_available(ss.read_provenance(rec["path"])) is False
    (src / "react-best-practices" / "SKILL.md").write_text(
        "---\nname: vercel-react-best-practices\ndescription: d\n---\nChanged.\n")
    assert ss.update_available(ss.read_provenance(rec["path"])) is True
    # It is on the bench, and a skill whose names agree still installs as before.
    ss.install_skill("v", "plain", root)
    assert {"vercel-react-best-practices", "plain"} <= set(_groups())


def test_reinstall_removes_the_copy_an_older_version_left_under_the_source_folder(env):
    tmp, _, _ = env
    src = tmp / "src"
    _skill(src, "react", name="vercel-react")
    ss.add_source({"id": "v", "kind": "folder", "path": str(src), "name": "V"})
    root = ss.install_root(None, "user")
    old = root / "react"                              # what the old install wrote
    old.mkdir(parents=True)
    (old / "SKILL.md").write_text("---\nname: vercel-react\ndescription: d\n---\nB\n")
    (old / ss.PROVENANCE_FILE).write_text(json.dumps({"source": "v", "remote_id": "react"}))
    mine = root / "keep"                              # someone else's folder is left alone
    mine.mkdir()
    ss.install_skill("v", "react", root)
    assert not old.exists() and (root / "vercel-react" / "SKILL.md").is_file() and mine.is_dir()
