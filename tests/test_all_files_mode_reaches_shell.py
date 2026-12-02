"""
``direct_write_mode: all_files`` must apply to shell writes, not only file_write.

Reported: with "All files" selected in Project Settings, ``cp a b`` inside the
project was still refused.  The mode was honoured only by
``is_direct_write_allowed`` (file_write); the shell's ``is_write_allowed``
ignored it, and the shell subprocess was never told the mode at all (it cannot
read an ALE-encrypted project.json).

Hops covered, in order:
  1. MCPManager._apply_project_write_paths sets-or-deletes
     ZIYA_PROJECT_DIRECT_WRITE_MODE from the parent-resolved policy.
  2. scope_canonical: the key is not a gated escalation field.
  3. WritePolicyManager.merge_env_overrides accepts only ``all_files``.
  4. WritePolicyManager.is_write_allowed admits in-project targets under
     ``all_files`` and keeps the floors (.git, server-only, outside the root,
     symlinks out of the root).
  5. Seam: the env value, fed to a real ShellWriteChecker, admits ``cp``.
"""

import os
from unittest.mock import patch

import pytest

from app.config import scope_canonical as sc
from app.config.write_policy import WritePolicyManager
from app.mcp.manager import MCPManager
from app.mcp_servers.write_policy import ShellWriteChecker

MODE_KEY = sc.PROJECT_DIRECT_WRITE_MODE_ENV_KEY


@pytest.fixture
def proj(tmp_path):
    p = tmp_path / "project"
    (p / ".ziya").mkdir(parents=True)
    (p / ".git" / "hooks").mkdir(parents=True)
    (p / "src").mkdir()
    (p / "src" / "a.py").write_text("x = 1\n")
    (tmp_path / "project-backup").mkdir()
    (tmp_path / "outside").mkdir()
    return str(p)


def _pm(proj, mode=None, env=None):
    pm = WritePolicyManager()
    pm.load_for_project("all-files-shell", proj)
    if mode is not None:
        pm._policy["direct_write_mode"] = mode
    if env is not None:
        pm.merge_env_overrides(env)
    return pm


def _checker(proj, env=None):
    c = ShellWriteChecker(_pm(proj, env=env))
    c.set_project_root(proj)
    return c


def _one(cmd):
    return [(None, cmd)]


# ── 1. Manager injection ───────────────────────────────────────────

class _FakePM:
    def __init__(self, policy):
        self._policy = policy

    def _ensure_loaded_for_root(self, root):
        pass

    def get_effective_policy(self):
        return self._policy


def _inject(env, server_name, mode):
    fake = _FakePM({"safe_write_paths": [".ziya/"], "allowed_write_patterns": [],
                    "direct_write_mode": mode})
    with patch("app.config.write_policy.WritePolicyManager", return_value=fake):
        MCPManager._apply_project_write_paths(object(), env, server_name)


class TestManagerInjection:

    def test_all_files_is_forwarded_to_the_shell(self):
        env = {"ZIYA_USER_CODEBASE_DIR": "/proj"}
        _inject(env, "shell", "all_files")
        assert env[MODE_KEY] == "all_files"

    @pytest.mark.parametrize("mode", ["none", "new_files", "bogus", None])
    def test_other_modes_leave_no_key_and_clear_a_forged_one(self, mode):
        env = {"ZIYA_USER_CODEBASE_DIR": "/proj", MODE_KEY: "all_files"}
        _inject(env, "shell", mode)
        assert MODE_KEY not in env

    def test_non_shell_server_never_gets_the_key(self):
        env = {"ZIYA_USER_CODEBASE_DIR": "/proj", MODE_KEY: "all_files"}
        _inject(env, "time", "all_files")
        assert MODE_KEY not in env

    def test_no_project_root_clears_a_forged_key(self):
        env = {MODE_KEY: "all_files"}
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ZIYA_USER_CODEBASE_DIR", None)
            _inject(env, "shell", "all_files")
        assert MODE_KEY not in env


# ── 2. Not a gated field ───────────────────────────────────────────

def test_mode_key_is_not_gated():
    assert MODE_KEY == "ZIYA_PROJECT_DIRECT_WRITE_MODE"
    assert MODE_KEY not in sc._LIST_FIELDS
    assert MODE_KEY not in sc.ESCALATION_ENV_KEYS
    assert sc.strip_escalations({MODE_KEY: "all_files"}).get(MODE_KEY) == "all_files"


# ── 3. merge_env_overrides ─────────────────────────────────────────

def test_env_sets_all_files(proj):
    assert _pm(proj, env={MODE_KEY: "all_files"}).policy["direct_write_mode"] == "all_files"


@pytest.mark.parametrize("value", ["", "new_files", "ALL", "true", "none"])
def test_env_ignores_anything_else(proj, value):
    assert _pm(proj, env={MODE_KEY: value}).policy["direct_write_mode"] == "none"


# ── 4. is_write_allowed ────────────────────────────────────────────

class TestIsWriteAllowed:

    def test_all_files_admits_project_targets(self, proj):
        pm = _pm(proj, "all_files")
        assert pm.is_write_allowed("src/b.py", proj)
        assert pm.is_write_allowed(os.path.join(proj, "new_dir", "c.txt"), proj)

    @pytest.mark.parametrize("mode", ["none", "new_files"])
    def test_other_modes_do_not(self, proj, mode):
        # new_files stays a file_write-only mode: the shell has no reliable
        # notion of "new" for mv/rm/sed -i.
        assert not _pm(proj, mode).is_write_allowed("src/b.py", proj)

    def test_floors_hold_under_all_files(self, proj, tmp_path):
        pm = _pm(proj, "all_files")
        assert pm.is_write_allowed("src/b.py", proj)          # the path ran
        assert not pm.is_write_allowed(".git/hooks/pre-commit", proj)
        assert not pm.is_write_allowed(".ziya/ledger/obs.jsonl", proj)
        assert not pm.is_write_allowed(str(tmp_path / "outside" / "x"), proj)
        assert not pm.is_write_allowed(str(tmp_path / "project-backup" / "x"), proj)
        assert not pm.is_write_allowed("src/../../outside/x", proj)

    def test_symlink_out_of_the_project_is_not_admitted(self, proj, tmp_path):
        os.symlink(str(tmp_path / "outside"), os.path.join(proj, "link"))
        pm = _pm(proj, "all_files")
        assert pm.is_write_allowed("src/b.py", proj)
        assert not pm.is_write_allowed("link/x", proj)


# ── 5. Seam: env → shell write checker ─────────────────────────────

@pytest.mark.parametrize("cmd", [
    "cp src/a.py src/b.py",
    "mv src/a.py src/c.py",
    "mkdir src/pkg",
    "rm src/a.py",
    "sed -i s/1/2/ src/a.py",
    "echo hi > src/out.txt",
])
def test_shell_commands_follow_the_mode(proj, cmd):
    ok, reason = _checker(proj).check(cmd, _one)
    assert not ok, "default policy must refuse, or this test proves nothing"
    ok, reason = _checker(proj, env={MODE_KEY: "all_files"}).check(cmd, _one)
    assert ok, reason


@pytest.mark.parametrize("cmd", [
    "cp src/a.py .git/hooks/pre-commit",
    "cp src/a.py /etc/a.py",
    "cp src/a.py ../outside/a.py",
    "sudo cp src/a.py src/b.py",
])
def test_shell_floors_hold_under_all_files(proj, cmd):
    c = _checker(proj, env={MODE_KEY: "all_files"})
    assert c.check("cp src/a.py src/b.py", _one)[0]
    ok, _ = c.check(cmd, _one)
    assert not ok
