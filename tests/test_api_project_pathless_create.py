"""A project created with no directory path must still be openable.

The New Project form marks the directory as optional.  A project's path is
its working directory everywhere (X-Project-Root, the file tree, the write
policy), and GET /projects/{id} refuses a project whose directory does not
exist, so a record stored with ``path: ""`` could never be opened and
produced "Project directory no longer exists" errors.  The server now gives
such a project a directory under ~/ziya-projects, and repairs records
created before that on first open.
"""
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


@pytest.fixture
def env(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    ziya_home = home / ".ziya"
    (ziya_home / "projects").mkdir(parents=True)
    with patch.dict(os.environ, {"HOME": str(home), "ZIYA_HOME": str(ziya_home)}):
        with patch("app.api.projects.get_ziya_home", return_value=ziya_home):
            app = FastAPI()
            from app.api.projects import router
            app.include_router(router)
            yield TestClient(app), home, ziya_home


def test_pathless_create_gets_a_directory_and_opens(env):
    client, home, _ = env
    r = client.post("/api/v1/projects", json={"name": "Idea Board"})
    assert r.status_code == 200, r.text
    proj = r.json()
    assert proj["name"] == "Idea Board"
    path = Path(proj["path"])
    assert path.is_dir()
    assert path.parent == (home / "ziya-projects").resolve()
    assert path.name == "idea-board"
    # The seam that failed: opening it.
    got = client.get(f"/api/v1/projects/{proj['id']}")
    assert got.status_code == 200, got.text
    assert got.json()["path"] == proj["path"]


def test_pathless_create_without_name_keeps_default_name(env):
    client, _, _ = env
    proj = client.post("/api/v1/projects", json={}).json()
    assert proj["name"] == "Unnamed Project"
    # Path("") is "." and is_dir() would pass on the broken record.
    assert os.path.isabs(proj["path"]) and Path(proj["path"]).is_dir()
    assert Path(proj["path"]).name == "unnamed-project"


def test_two_pathless_projects_get_distinct_directories(env):
    client, _, _ = env
    a = client.post("/api/v1/projects", json={"name": "Notes"}).json()
    # The first directory holds something by the time the second is made.
    (Path(a["path"]) / "x.md").write_text("x")
    b = client.post("/api/v1/projects", json={"name": "Notes"}).json()
    assert a["id"] != b["id"]
    assert a["path"] != b["path"]
    assert Path(b["path"]).name == "notes-2"


def test_existing_pathless_record_is_repaired_on_open(env):
    client, home, ziya_home = env
    from app.storage.projects import ProjectStorage
    from app.models.project import ProjectCreate
    storage = ProjectStorage(ziya_home)
    old = storage.create(ProjectCreate(name="Old Scratch"))
    assert old.path == ""  # the broken shape written before the fix

    r = client.get(f"/api/v1/projects/{old.id}")
    assert r.status_code == 200, r.text
    path = r.json()["path"]
    assert path and Path(path).is_dir()
    assert Path(path).name == "old-scratch"
    # Persisted, and indexed by its new path.
    assert storage.get(old.id).path == path
    assert storage.get_by_path(path).id == old.id


def test_explicit_path_is_untouched(env, tmp_path):
    client, home, _ = env
    d = tmp_path / "repo"
    d.mkdir()
    proj = client.post("/api/v1/projects", json={"path": str(d)}).json()
    assert proj["path"] == str(d.resolve())
    assert not (home / "ziya-projects").exists()


def test_scratch_project_dir_slugs(tmp_path):
    from app.utils.project_root_advice import scratch_project_dir
    with patch.dict(os.environ, {"HOME": str(tmp_path)}):
        base = os.path.join(str(tmp_path), "ziya-projects")
        assert scratch_project_dir("My  Big/Idea!") == os.path.join(base, "my-big-idea")
        assert scratch_project_dir("") == os.path.join(base, "my-project")
        assert scratch_project_dir("!!!") == os.path.join(base, "my-project")
        assert scratch_project_dir("../../etc") == os.path.join(base, "etc")
