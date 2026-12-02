"""
Env overrides given to a WritePolicyManager must survive a project load.

The shell server builds its manager with ``merge_env_overrides(env)`` and no
project root.  The first write check calls ``_ensure_loaded_for_root``; when a
readable ``project.json`` claims the root, ``load_for_project`` rebuilt the
policy from the defaults and the env overrides were gone for the rest of the
process: a signed ``SAFE_WRITE_PATHS`` grant stopped working, and an
``ALWAYS_BLOCKED_COMMANDS`` addition stopped blocking.  With an encrypted
``project.json`` (unreadable in the subprocess) the load never happens, which
is why the defect was not visible on every install.
"""

import json
import os

import pytest

from app.config.write_policy import WritePolicyManager
from app.mcp_servers.write_policy import ShellWriteChecker

ENV = {
    "SAFE_WRITE_PATHS": "build/",
    "ALLOWED_WRITE_PATTERNS": "*.gen",
    "ALLOWED_INTERPRETERS": "deno",
    "ALWAYS_BLOCKED_COMMANDS": "dd",
    "ZIYA_PROJECT_WRITE_PATHS": "gen/",
}


@pytest.fixture
def proj(tmp_path, monkeypatch):
    """A home with one plaintext project.json claiming the project root."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("ZIYA_USER_CODEBASE_DIR", raising=False)
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    (root / "src" / "a.py").write_text("x = 1\n")
    pdir = tmp_path / ".ziya" / "projects" / "p1"
    pdir.mkdir(parents=True)
    (pdir / "project.json").write_text(json.dumps({
        "id": "p1", "path": str(root),
        "settings": {"writePolicy": {"safe_write_paths": ["docs/"]}},
    }))
    return str(root)


def _shell_style_manager():
    pm = WritePolicyManager()
    pm.merge_env_overrides(dict(ENV))
    return pm


def _one(cmd):
    return [(None, cmd)]


def test_project_load_happens_and_keeps_env_overrides(proj):
    pm = _shell_style_manager()
    assert pm.is_write_allowed("build/x", proj)
    # The load ran: the project's own entry is present and the root is pinned.
    assert pm._project_root == proj
    assert "docs/" in pm.policy["safe_write_paths"]
    # Every env override is still there.
    assert "build/" in pm.policy["safe_write_paths"]
    assert "gen/" in pm.policy["safe_write_paths"]
    assert "*.gen" in pm.policy["allowed_write_patterns"]
    assert "deno" in pm.policy["allowed_interpreters"]
    assert "dd" in pm.policy["always_blocked"]


def test_write_checks_agree_before_and_after_the_load(proj):
    pm = _shell_style_manager()
    for target in ("build/x", "gen/y", "src/z.gen", "docs/d"):
        assert pm.is_write_allowed(target, proj), target
    assert not pm.is_write_allowed("src/b.py", proj)


def test_forwarded_all_files_mode_survives_the_load(proj):
    pm = WritePolicyManager()
    pm.merge_env_overrides({"ZIYA_PROJECT_DIRECT_WRITE_MODE": "all_files"})
    assert pm.is_write_allowed("src/b.py", proj)
    assert pm._project_root == proj
    assert pm.is_write_allowed("src/c.py", proj)


def test_reloading_does_not_duplicate_entries(proj):
    pm = _shell_style_manager()
    pm.load_for_project("p1", proj)
    pm.load_for_project("p1", proj)
    assert pm.policy["safe_write_paths"].count("build/") == 1
    assert pm.policy["always_blocked"].count("dd") == 1


def test_a_manager_without_env_overrides_is_unchanged(proj):
    pm = WritePolicyManager()
    assert pm.is_write_allowed("docs/d", proj)
    assert not pm.is_write_allowed("build/x", proj)
    assert "dd" not in pm.policy["always_blocked"]


def test_seam_shell_checker_keeps_the_added_block_and_the_grant(proj):
    """Through the shell's checker, across the load the first check triggers."""
    c = ShellWriteChecker(_shell_style_manager())
    c.set_project_root(proj)
    # First check triggers the project load.
    ok, reason = c.check("cp src/a.py build/a.py", _one)
    assert ok, reason
    assert c.pm._project_root == proj
    # Second check runs against the reloaded policy.
    ok, reason = c.check("cp src/a.py build/b.py", _one)
    assert ok, reason
    ok, reason = c.check("dd if=src/a.py of=/tmp/a", _one)
    assert not ok and "never allowed" in reason
    ok, _ = c.check("cp src/a.py src/b.py", _one)
    assert not ok
