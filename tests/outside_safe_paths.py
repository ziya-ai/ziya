"""Paths that lie under none of the write policy's default safe paths.

A test that asserts "a write to the project (or to the home directory) is
refused" is only a test of the policy when that place is not itself under a
safe write path.  /tmp is one, so a checkout, a HOME or a pytest tmp_path
under /tmp (a scratch tree; every tmp_path on Linux) turned such tests into
"allowed" for a reason that has nothing to do with what they check.

The write policy judges a target by its text (expanduser, normpath), so
these directories do not have to exist.
"""
import os

from app.config.write_policy import DEFAULT_WRITE_POLICY

BASE = "/ziya-test-outside-safe-paths"
PROJECT = BASE + "/project"
HOME = BASE + "/home"


def _under(path, parent):
    return path == parent or path.startswith(parent.rstrip(os.sep) + os.sep)


for _safe in DEFAULT_WRITE_POLICY["safe_write_paths"]:
    if _safe.startswith("/"):
        for _form in (os.path.normpath(_safe), os.path.realpath(_safe)):
            assert not _under(BASE, _form), f"{BASE} is under the safe write path {_safe}"
