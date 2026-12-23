"""External folders are allowed per project, not per server process.

The allowlist behind "Add External Path" was one module-level set
(folder_service._explicit_external_paths).  With two projects open on one
server, a folder added to project A was readable from project B and an
accepted Apply target there, and B's prompt listed it as a place a diff
could land.

Each test adds a folder to project A and asserts the grant holds for A
(the path ran) and does not hold for B.
"""

import os
from types import SimpleNamespace

import pytest

from app.context import get_project_root_or_none, set_project_root
from app.services import folder_service as fs
from app.utils.external_paths import ProjectExternalPaths, external_paths_for

BODY = "int delta = 500;\nint kvDelta = 4000;\nint other = 1;\n"


def _patch(abs_path):
    rel = str(abs_path).lstrip("/")
    return (
        f"diff --git a/{rel} b/{rel}\n--- a/{rel}\n+++ b/{rel}\n"
        "@@ -1,3 +1,3 @@\n int delta = 500;\n-int kvDelta = 4000;\n+int kvDelta = 5000;\n int other = 1;\n"
    )


@pytest.fixture
def two(tmp_path, monkeypatch):
    """Projects a/ and b/; ws/pkg (outside both) is added to a only."""
    a = tmp_path / "projA"
    b = tmp_path / "projB"
    pkg = tmp_path / "ws" / "pkg"
    for d in (a, b, pkg):
        d.mkdir(parents=True)
    target = pkg / "hal.cpp"
    target.write_text(BODY)
    # A fresh allowlist of the type the service really holds.  While that is
    # still a plain set, the isolation assertions below fail, as they should.
    monkeypatch.setattr(fs, "_explicit_external_paths", type(fs._explicit_external_paths)())
    monkeypatch.delenv("ZIYA_INCLUDE_DIRS", raising=False)
    saved = get_project_root_or_none()
    set_project_root(str(a))
    external_paths_for(str(a)).add(str(pkg))
    try:
        yield SimpleNamespace(a=str(a), b=str(b), pkg=str(pkg), target=target)
    finally:
        set_project_root(saved)


# ── The registry itself ─────────────────────────────────────────────

class TestRegistry:
    def test_a_folder_belongs_to_the_root_it_was_added_under(self, tmp_path):
        reg = ProjectExternalPaths()
        reg.for_root(str(tmp_path / "a")).add("/ws/x")
        assert "/ws/x" in reg.for_root(str(tmp_path / "a"))
        assert "/ws/x" not in reg.for_root(str(tmp_path / "b"))
        assert len(reg.roots()) == 1

    def test_set_interface_follows_the_current_request(self, tmp_path):
        reg = ProjectExternalPaths()
        saved = get_project_root_or_none()
        try:
            set_project_root(str(tmp_path / "a"))
            reg.add("/ws/x")
            assert "/ws/x" in reg and list(reg) == ["/ws/x"] and len(reg) == 1
            assert reg.copy() == {"/ws/x"}
            set_project_root(str(tmp_path / "b"))
            assert "/ws/x" not in reg and list(reg) == [] and len(reg) == 0
            reg.clear()                       # clears b's (empty) set only
            assert "/ws/x" in reg.for_root(str(tmp_path / "a"))
        finally:
            set_project_root(saved)

    def test_a_symlinked_root_is_the_same_project(self, tmp_path):
        real = tmp_path / "real"
        real.mkdir()
        link = tmp_path / "link"
        try:
            link.symlink_to(real, target_is_directory=True)
        except OSError:
            pytest.skip("symlinks not available")
        reg = ProjectExternalPaths()
        reg.for_root(str(link)).add("/ws/x")
        assert "/ws/x" in reg.for_root(str(real))

    def test_iteration_is_a_snapshot(self, tmp_path):
        reg = ProjectExternalPaths()
        live = reg.for_root(str(tmp_path))
        live.update({"/a", "/b"})
        saved = get_project_root_or_none()
        try:
            set_project_root(str(tmp_path))
            for _ in reg:
                live.add("/c")                # must not raise "changed size"
        finally:
            set_project_root(saved)
        assert "/c" in live


# ── Seams ───────────────────────────────────────────────────────────

def test_the_service_holds_a_per_project_registry():
    assert isinstance(fs._explicit_external_paths, ProjectExternalPaths)


def test_apply_and_read_check_uses_the_given_root(two):
    # The current request is a third project: only the root argument counts.
    set_project_root(os.path.dirname(two.a))
    assert fs.is_path_explicitly_allowed(str(two.target), two.a)
    assert not fs.is_path_explicitly_allowed(str(two.target), two.b)


def test_validator_rejects_the_folder_from_another_project(two):
    from app.utils.diff_utils.validation.pipeline_validator import (
        validate_diff_with_full_pipeline,
    )
    ok = validate_diff_with_full_pipeline(_patch(two.target))
    assert ok["status"] == "success", ok["model_feedback"]

    set_project_root(two.b)
    res = validate_diff_with_full_pipeline(_patch(two.target))
    assert res["can_apply"] is False
    assert "outside the project" in res["model_feedback"]
    assert two.target.read_text() == BODY


def test_external_context_path_resolves_only_for_its_project(two):
    from app.utils.file_utils import (
        ExternalPathNotAllowed, external_key, resolve_external_path,
    )
    key = external_key(str(two.target))
    assert os.path.samefile(resolve_external_path(key, two.a), two.target)
    with pytest.raises(ExternalPathNotAllowed):
        resolve_external_path(key, two.b)


def test_read_tools_see_only_the_current_projects_folders(two):
    from app.mcp.tools.fileio import _get_include_dir_prefixes
    assert two.pkg in _get_include_dir_prefixes()
    set_project_root(two.b)
    assert two.pkg not in _get_include_dir_prefixes()


def test_prompt_lists_only_the_projects_own_folders(two, monkeypatch):
    from app.utils.session_context_prompt import build_session_context_section
    monkeypatch.setattr(
        "app.config.write_policy.effective_policy_for_root",
        lambda _root="": {"safe_write_paths": [".ziya/"], "allowed_write_patterns": [],
                          "direct_write_mode": "none"},
    )

    def reach(root):
        out = build_session_context_section(project_root=root)
        return out.split("### Where a change can land", 1)[1].split("\n###", 1)[0]

    assert f"`{two.pkg}`" in reach(two.a)
    in_b = reach(two.b)
    assert two.pkg not in in_b and "It also applies under" not in in_b


def test_restore_registers_under_the_restored_project(two, monkeypatch):
    other = os.path.join(os.path.dirname(two.pkg), "other")
    os.makedirs(other)
    project = SimpleNamespace(id="pB", settings=SimpleNamespace(externalPaths=[other]))

    class FakeStorage:
        def __init__(self, *_a, **_k):
            pass

        def get_by_path(self, path):
            return project if path == os.path.abspath(two.b) else None

    import app.storage.projects as projects
    monkeypatch.setattr(projects, "ProjectStorage", FakeStorage)
    monkeypatch.setattr(fs, "_restored_projects", set())
    monkeypatch.setattr(fs, "add_external_path_to_cache", lambda *a, **k: True)

    # Restored while the current request is project a.
    fs.restore_external_paths_for_project(two.b)
    assert other in external_paths_for(two.b)
    assert other not in external_paths_for(two.a)
    assert external_paths_for(two.a) == {two.pkg}


def test_clearing_external_paths_is_scoped_to_the_project(two, tmp_path, monkeypatch):
    from app.routes import folder_routes as fr
    monkeypatch.setattr("app.utils.paths.get_ziya_home", lambda: tmp_path / "home")
    external_paths_for(two.b).add("/ws/kept")
    node = lambda: {"[external]": {"children": {}, "token_count": 0}, "src": {"token_count": 1}}
    key_a, key_b = os.path.abspath(two.a), os.path.abspath(two.b)
    with fr._cache_lock:
        fr._folder_cache[key_a] = {"timestamp": 1, "data": node()}
        fr._folder_cache[key_b] = {"timestamp": 1, "data": node()}
    try:
        assert fr.clear_external_paths() == {"cleared": 1}      # request is project a
        assert "[external]" not in fr._folder_cache[key_a]["data"]
        assert "src" in fr._folder_cache[key_a]["data"]
        assert external_paths_for(two.a) == set()
        assert not fs.is_path_explicitly_allowed(str(two.target), two.a)
        # Project b is untouched.
        assert "[external]" in fr._folder_cache[key_b]["data"]
        assert external_paths_for(two.b) == {"/ws/kept"}
    finally:
        with fr._cache_lock:
            fr._folder_cache.pop(key_a, None)
            fr._folder_cache.pop(key_b, None)
