"""Starting Ziya in the home directory.

A terminal opens in the home directory, so a first ``ziya`` with no
``--root`` has ``$HOME`` as its startup directory.  The server reports that
this root is too broad for a project, offers a new directory instead, and
creates that directory when the project is created.  Choosing the home
directory is still allowed.

Starting in a subdirectory of a repository is the other common miss: the
server reports the repository root so the dialog can offer it.

Unit tests cover ``app.utils.project_root_advice``; the API tests assert
the seam the first-run dialog and the New Project form use (``/startup``,
``/root-advice`` and ``POST /projects`` with ``createDirectory``), and that
``/last-accessed`` does not make a too-broad project on its own.
"""
import os

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    """A home directory two levels deep, so it has a parent that is not a
    filesystem root, plus an isolated Ziya data directory."""
    home = tmp_path / "people" / "sam"
    home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    ziya_home = tmp_path / "ziya-data"
    ziya_home.mkdir()
    monkeypatch.setenv("ZIYA_HOME", str(ziya_home))
    monkeypatch.delenv("ZIYA_EXPLICIT_ROOT", raising=False)
    from app.utils import instance_id
    instance_id.reset_cache_for_tests()
    yield home
    instance_id.reset_cache_for_tests()


@pytest.fixture
def client(fake_home):
    from app.api.projects import router
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def _project_records(tmp_path):
    projects = tmp_path / "ziya-data" / "projects"
    if not projects.is_dir():
        return []
    return [p.name for p in projects.iterdir() if (p / "project.json").exists()]


# ---------------------------------------------------------------------------
# broad_root_kind
# ---------------------------------------------------------------------------

class TestBroadRootKind:
    def test_home_is_home(self, fake_home):
        from app.utils.project_root_advice import broad_root_kind
        assert broad_root_kind(str(fake_home)) == "home"

    def test_tilde_and_trailing_separator_are_home(self, fake_home):
        from app.utils.project_root_advice import broad_root_kind
        assert broad_root_kind("~") == "home"
        assert broad_root_kind(str(fake_home) + os.sep) == "home"

    def test_directory_inside_home_is_not_broad(self, fake_home):
        from app.utils.project_root_advice import broad_root_kind
        (fake_home / "work" / "proj").mkdir(parents=True)
        assert broad_root_kind(str(fake_home / "work" / "proj")) is None
        assert broad_root_kind(str(fake_home / "work")) is None

    def test_parent_of_home_is_above_home(self, fake_home):
        from app.utils.project_root_advice import broad_root_kind
        assert broad_root_kind(str(fake_home.parent)) == "above-home"

    def test_filesystem_root(self, fake_home):
        from app.utils.project_root_advice import broad_root_kind
        root = os.path.abspath(os.sep)
        assert broad_root_kind(root) == "filesystem-root"

    def test_sibling_sharing_a_name_prefix_is_not_above_home(self, fake_home):
        """``/people/sa`` is a string prefix of ``/people/sam`` but does not
        contain it."""
        from app.utils.project_root_advice import broad_root_kind
        sibling = fake_home.parent / "sa"
        sibling.mkdir()
        assert broad_root_kind(str(sibling)) is None
        # Positive control: the real parent is still reported.
        assert broad_root_kind(str(fake_home.parent)) == "above-home"

    def test_unrelated_directory_is_not_broad(self, fake_home, tmp_path):
        from app.utils.project_root_advice import broad_root_kind
        other = tmp_path / "elsewhere"
        other.mkdir()
        assert broad_root_kind(str(other)) is None

    def test_empty_path_is_not_broad(self, fake_home):
        from app.utils.project_root_advice import broad_root_kind
        assert broad_root_kind("") is None

    def test_symlink_to_home_is_home(self, fake_home, tmp_path):
        from app.utils.project_root_advice import broad_root_kind
        link = tmp_path / "link-to-home"
        try:
            os.symlink(str(fake_home), str(link))
        except (OSError, NotImplementedError):
            pytest.skip("symlinks not available")
        assert broad_root_kind(str(link)) == "home"

    def test_comparison_uses_normcase(self, fake_home, monkeypatch):
        """Windows paths compare case-insensitively: ``C:\\Users\\Sam`` and
        ``c:\\users\\sam`` are one directory.  ``os.path.normcase`` is the
        identity on POSIX, so stand in a lowercasing one and present the
        home directory in a different case."""
        from app.utils.project_root_advice import broad_root_kind
        monkeypatch.setattr(os.path, "normcase", lambda p: p.lower())
        shouted = str(fake_home.parent / "SAM")
        # realpath of a non-existent upper-case name keeps the name as given
        # on a case-sensitive filesystem and maps to the real one otherwise;
        # either way it must be recognised.
        assert broad_root_kind(shouted) == "home"


# ---------------------------------------------------------------------------
# enclosing_repository_root
# ---------------------------------------------------------------------------

def _repo(path, marker=".git", as_file=False):
    """Make ``path`` a repository root."""
    path.mkdir(parents=True, exist_ok=True)
    if as_file:
        (path / marker).write_text("gitdir: elsewhere\n")
    else:
        (path / marker).mkdir()
    return path


class TestEnclosingRepositoryRoot:
    def test_subdirectory_of_a_repository_reports_its_root(self, fake_home):
        from app.utils.project_root_advice import enclosing_repository_root
        repo = _repo(fake_home / "work" / "repo")
        deep = repo / "src" / "pkg"
        deep.mkdir(parents=True)
        assert enclosing_repository_root(str(deep)) == str(repo)
        assert enclosing_repository_root(str(repo / "src")) == str(repo)

    def test_the_repository_root_itself_reports_nothing(self, fake_home):
        from app.utils.project_root_advice import enclosing_repository_root
        repo = _repo(fake_home / "work" / "repo")
        assert enclosing_repository_root(str(repo)) is None

    def test_git_file_of_a_worktree_or_submodule_counts(self, fake_home):
        from app.utils.project_root_advice import enclosing_repository_root
        repo = _repo(fake_home / "work" / "tree", as_file=True)
        (repo / "docs").mkdir()
        assert enclosing_repository_root(str(repo / "docs")) == str(repo)

    def test_other_version_control_markers_count(self, fake_home):
        from app.utils.project_root_advice import enclosing_repository_root
        repo = _repo(fake_home / "work" / "hgrepo", marker=".hg")
        (repo / "lib").mkdir()
        assert enclosing_repository_root(str(repo / "lib")) == str(repo)

    def test_nearest_repository_wins(self, fake_home):
        from app.utils.project_root_advice import enclosing_repository_root
        outer = _repo(fake_home / "work" / "outer")
        inner = _repo(outer / "vendor" / "inner")
        (inner / "src").mkdir()
        assert enclosing_repository_root(str(inner / "src")) == str(inner)

    def test_a_repository_at_the_home_directory_is_never_offered(self, fake_home):
        """A dotfiles repository makes ``$HOME`` a git root.  Offering it
        would send the user straight back to the too-broad project."""
        from app.utils.project_root_advice import enclosing_repository_root
        _repo(fake_home)
        notes = fake_home / "work" / "notes"
        notes.mkdir(parents=True)
        assert enclosing_repository_root(str(notes)) is None
        # Positive control: a repository below home on the same path is found.
        _repo(fake_home / "work")
        assert enclosing_repository_root(str(notes)) == str(fake_home / "work")

    def test_a_too_broad_start_reports_nothing(self, fake_home):
        from app.utils.project_root_advice import enclosing_repository_root
        _repo(fake_home.parent)
        assert enclosing_repository_root(str(fake_home)) is None
        assert enclosing_repository_root(str(fake_home.parent)) is None

    def test_a_start_that_is_its_own_project_is_left_alone(self, fake_home):
        """A package directory with its own build file inside a larger
        repository is a deliberate place to start."""
        from app.utils.project_root_advice import enclosing_repository_root
        repo = _repo(fake_home / "work" / "mono")
        package = repo / "packages" / "app"
        package.mkdir(parents=True)
        (package / "pyproject.toml").write_text("[project]\n")
        assert enclosing_repository_root(str(package)) is None
        # Positive control: below the package, the repository is reported.
        (package / "src").mkdir()
        assert enclosing_repository_root(str(package / "src")) == str(repo)

    def test_a_makefile_alone_does_not_make_a_subdirectory_its_own_project(self, fake_home):
        """Make and CMake trees have a build file in every directory."""
        from app.utils.project_root_advice import enclosing_repository_root
        repo = _repo(fake_home / "work" / "cproj")
        src = repo / "src"
        src.mkdir()
        (src / "Makefile").write_text("all:\n")
        (src / "CMakeLists.txt").write_text("")
        assert enclosing_repository_root(str(src)) == str(repo)

    def test_no_repository_reports_nothing(self, fake_home):
        from app.utils.project_root_advice import enclosing_repository_root
        plain = fake_home / "work" / "plain" / "data"
        plain.mkdir(parents=True)
        assert enclosing_repository_root(str(plain)) is None
        assert enclosing_repository_root("") is None

    def test_repository_outside_the_home_directory(self, fake_home, tmp_path):
        from app.utils.project_root_advice import enclosing_repository_root
        repo = _repo(tmp_path / "srv" / "repo")
        (repo / "a" / "b").mkdir(parents=True)
        assert enclosing_repository_root(str(repo / "a" / "b")) == str(repo)


# ---------------------------------------------------------------------------
# suggested_project_dir / ensure_project_dir
# ---------------------------------------------------------------------------

class TestSuggestedProjectDir:
    def test_is_a_new_directory_under_home_and_is_not_created(self, fake_home):
        from app.utils.project_root_advice import broad_root_kind, suggested_project_dir
        got = suggested_project_dir()
        assert got == os.path.join(str(fake_home), "ziya-projects", "my-project")
        assert not os.path.exists(got), "suggesting a directory must not create it"
        assert not (fake_home / "ziya-projects").exists()
        assert broad_root_kind(got) is None

    def test_skips_a_directory_that_already_has_content(self, fake_home):
        from app.utils.project_root_advice import suggested_project_dir
        taken = fake_home / "ziya-projects" / "my-project"
        taken.mkdir(parents=True)
        (taken / "notes.txt").write_text("x")
        assert suggested_project_dir() == os.path.join(
            str(fake_home), "ziya-projects", "my-project-2")

    def test_reuses_an_empty_directory(self, fake_home):
        from app.utils.project_root_advice import suggested_project_dir
        empty = fake_home / "ziya-projects" / "my-project"
        empty.mkdir(parents=True)
        assert suggested_project_dir() == str(empty)

    def test_skips_a_file_of_that_name(self, fake_home):
        from app.utils.project_root_advice import suggested_project_dir
        (fake_home / "ziya-projects").mkdir()
        (fake_home / "ziya-projects" / "my-project").write_text("a file")
        assert suggested_project_dir().endswith("my-project-2")


class TestEnsureProjectDir:
    def test_creates_missing_parents(self, fake_home):
        from app.utils.project_root_advice import ensure_project_dir
        target = fake_home / "a" / "b" / "c"
        ensure_project_dir(str(target))
        assert target.is_dir()

    def test_existing_directory_is_left_alone(self, fake_home):
        from app.utils.project_root_advice import ensure_project_dir
        target = fake_home / "existing"
        target.mkdir()
        (target / "keep.txt").write_text("keep")
        ensure_project_dir(str(target))
        assert (target / "keep.txt").read_text() == "keep"

    def test_refuses_a_file(self, fake_home):
        from app.utils.project_root_advice import ensure_project_dir
        f = fake_home / "a-file"
        f.write_text("x")
        with pytest.raises(ValueError, match="not a directory"):
            ensure_project_dir(str(f))
        assert f.read_text() == "x"

    def test_refuses_a_path_through_a_file(self, fake_home):
        from app.utils.project_root_advice import ensure_project_dir
        f = fake_home / "a-file"
        f.write_text("x")
        with pytest.raises(ValueError):
            ensure_project_dir(str(f / "child"))


# ---------------------------------------------------------------------------
# API seam used by the first-run dialog
# ---------------------------------------------------------------------------

class TestStartupReportsBroadRoot:
    def test_home_startup_root_is_flagged_with_a_suggestion(self, client, fake_home, monkeypatch, tmp_path):
        monkeypatch.setenv("ZIYA_USER_CODEBASE_DIR", str(fake_home))
        body = client.get("/api/v1/projects/startup").json()
        assert body["root"] == str(fake_home)
        assert body["explicit"] is False
        assert body["rootKind"] == "home"
        assert body["suggestedProjectDir"] == os.path.join(
            str(fake_home), "ziya-projects", "my-project")
        # /startup stays a pure read: nothing created on disk or in the store.
        assert not os.path.exists(body["suggestedProjectDir"])
        assert body["hasAnyProjects"] is False
        assert _project_records(tmp_path) == []

    def test_project_directory_startup_root_is_not_flagged(self, client, fake_home, monkeypatch):
        proj = fake_home / "work" / "proj"
        proj.mkdir(parents=True)
        monkeypatch.setenv("ZIYA_USER_CODEBASE_DIR", str(proj))
        body = client.get("/api/v1/projects/startup").json()
        assert body["root"] == str(proj)
        assert body["rootKind"] is None
        assert body["suggestedProjectDir"] is None

    def test_explicit_home_is_still_reported_as_home(self, client, fake_home, monkeypatch):
        """``ziya --root ~`` opens the home project without the dialog (the
        client honours ``explicit``); the kind is still reported truthfully."""
        monkeypatch.setenv("ZIYA_USER_CODEBASE_DIR", str(fake_home))
        monkeypatch.setenv("ZIYA_EXPLICIT_ROOT", "true")
        body = client.get("/api/v1/projects/startup").json()
        assert body["explicit"] is True
        assert body["rootKind"] == "home"


class TestStartupReportsRepositoryRoot:
    def test_start_inside_a_repository_reports_its_root(self, client, fake_home, monkeypatch, tmp_path):
        repo = _repo(fake_home / "work" / "repo")
        (repo / "src").mkdir()
        monkeypatch.setenv("ZIYA_USER_CODEBASE_DIR", str(repo / "src"))
        body = client.get("/api/v1/projects/startup").json()
        assert body["root"] == str(repo / "src")
        assert body["rootKind"] is None
        assert body["repositoryRoot"] == str(repo)
        # Still a pure read.
        assert _project_records(tmp_path) == []

    def test_start_at_the_repository_root_reports_none(self, client, fake_home, monkeypatch):
        repo = _repo(fake_home / "work" / "repo")
        monkeypatch.setenv("ZIYA_USER_CODEBASE_DIR", str(repo))
        body = client.get("/api/v1/projects/startup").json()
        assert body["repositoryRoot"] is None

    def test_home_start_reports_none_even_when_home_is_a_repository(self, client, fake_home, monkeypatch):
        _repo(fake_home)
        monkeypatch.setenv("ZIYA_USER_CODEBASE_DIR", str(fake_home))
        body = client.get("/api/v1/projects/startup").json()
        assert body["rootKind"] == "home"
        assert body["repositoryRoot"] is None


class TestRootAdviceEndpoint:
    def test_reports_home(self, client, fake_home):
        r = client.get("/api/v1/projects/root-advice", params={"path": str(fake_home)})
        assert r.status_code == 200, r.text
        assert r.json() == {
            "path": str(fake_home), "kind": "home", "exists": True,
            "repositoryRoot": None,
        }

    def test_expands_tilde(self, client, fake_home):
        r = client.get("/api/v1/projects/root-advice", params={"path": "~"})
        assert r.status_code == 200, r.text
        assert r.json()["kind"] == "home"
        assert r.json()["path"] == str(fake_home)

    def test_new_directory_under_home_is_fine_and_reported_missing(self, client, fake_home):
        target = fake_home / "ziya-projects" / "my-project"
        r = client.get("/api/v1/projects/root-advice", params={"path": str(target)})
        assert r.status_code == 200, r.text
        assert r.json() == {
            "path": str(target), "kind": None, "exists": False,
            "repositoryRoot": None,
        }
        assert not target.exists(), "advice must not create the directory"

    def test_reports_parent_of_home(self, client, fake_home):
        r = client.get("/api/v1/projects/root-advice", params={"path": str(fake_home.parent)})
        assert r.json()["kind"] == "above-home"

    def test_reports_the_repository_a_directory_is_inside(self, client, fake_home):
        """A directory picked in a browser or typed by hand gets the same
        repository-root advice as the startup directory."""
        repo = _repo(fake_home / "work" / "repo")
        (repo / "src" / "pkg").mkdir(parents=True)
        r = client.get("/api/v1/projects/root-advice", params={"path": str(repo / "src" / "pkg")})
        assert r.status_code == 200, r.text
        assert r.json() == {
            "path": str(repo / "src" / "pkg"), "kind": None, "exists": True,
            "repositoryRoot": str(repo),
        }

    def test_a_repository_root_reports_no_enclosing_repository(self, client, fake_home):
        repo = _repo(fake_home / "work" / "repo")
        r = client.get("/api/v1/projects/root-advice", params={"path": str(repo)})
        assert r.json()["kind"] is None
        assert r.json()["repositoryRoot"] is None

    def test_home_inside_a_dotfiles_repository_reports_no_repository(self, client, fake_home):
        _repo(fake_home)
        r = client.get("/api/v1/projects/root-advice", params={"path": str(fake_home)})
        assert r.json()["kind"] == "home"
        assert r.json()["repositoryRoot"] is None


class TestLastAccessedDoesNotCreateABroadProject:
    """``/last-accessed`` creates a project for the server's working
    directory when none exist.  It must not do that for the home directory:
    that is the silent home-rooted project the first-run dialog prevents."""

    def test_home_working_directory_creates_nothing(self, client, fake_home, monkeypatch, tmp_path):
        monkeypatch.chdir(fake_home)
        r = client.get("/api/v1/projects/last-accessed")
        assert r.status_code == 404, r.text
        assert "too broad" in r.json()["detail"]
        assert _project_records(tmp_path) == []
        # The startup read still describes the situation for a client.
        monkeypatch.setenv("ZIYA_USER_CODEBASE_DIR", str(fake_home))
        body = client.get("/api/v1/projects/startup").json()
        assert body["hasAnyProjects"] is False
        assert body["rootKind"] == "home"

    def test_parent_of_home_working_directory_creates_nothing(self, client, fake_home, monkeypatch, tmp_path):
        monkeypatch.chdir(fake_home.parent)
        r = client.get("/api/v1/projects/last-accessed")
        assert r.status_code == 404, r.text
        assert _project_records(tmp_path) == []

    def test_ordinary_working_directory_still_gets_a_project(self, client, fake_home, monkeypatch, tmp_path):
        proj = fake_home / "work" / "proj"
        proj.mkdir(parents=True)
        monkeypatch.chdir(proj)
        r = client.get("/api/v1/projects/last-accessed")
        assert r.status_code == 200, r.text
        assert os.path.realpath(r.json()["path"]) == os.path.realpath(str(proj))
        assert len(_project_records(tmp_path)) == 1

    def test_an_existing_project_is_returned_from_a_home_working_directory(self, client, fake_home, monkeypatch, tmp_path):
        proj = fake_home / "work" / "proj"
        proj.mkdir(parents=True)
        made = client.post("/api/v1/projects", json={"path": str(proj)}).json()
        monkeypatch.chdir(fake_home)
        r = client.get("/api/v1/projects/last-accessed")
        assert r.status_code == 200, r.text
        assert r.json()["id"] == made["id"]
        assert len(_project_records(tmp_path)) == 1


class TestCreateProjectDirectory:
    def test_create_directory_makes_a_usable_project(self, client, fake_home):
        target = fake_home / "ziya-projects" / "my-project"
        assert not target.exists()
        r = client.post("/api/v1/projects", json={"path": str(target), "createDirectory": True})
        assert r.status_code == 200, r.text
        project = r.json()
        assert target.is_dir()
        assert os.path.realpath(project["path"]) == os.path.realpath(str(target))
        assert project["name"] == "my-project"
        # The project can be opened: GET refuses projects whose directory is
        # missing, which is what a record without the directory would hit.
        assert client.get(f"/api/v1/projects/{project['id']}").status_code == 200

    def test_without_the_flag_no_directory_is_created(self, client, fake_home):
        target = fake_home / "not-made"
        r = client.post("/api/v1/projects", json={"path": str(target)})
        assert r.status_code == 200, r.text
        assert not target.exists()

    def test_create_directory_on_a_file_is_refused_and_stores_nothing(self, client, fake_home, tmp_path):
        f = fake_home / "a-file"
        f.write_text("x")
        r = client.post("/api/v1/projects", json={"path": str(f), "createDirectory": True})
        assert r.status_code == 400, r.text
        assert "not a directory" in r.json()["detail"]
        assert _project_records(tmp_path) == []

    def test_home_can_still_be_chosen(self, client, fake_home):
        """The warning is advice, not a refusal."""
        r = client.post("/api/v1/projects", json={"path": str(fake_home)})
        assert r.status_code == 200, r.text
        assert os.path.realpath(r.json()["path"]) == os.path.realpath(str(fake_home))
