"""
Listing shadow sessions works where the OS has no POSIX uid.

Reported on Windows 2026-12-05: shadow_list failed with "module 'os' has no
attribute 'getuid'".  Listing checks the sessions directory with
assert_private_dir, which compared the owner against os.getuid().  Shadow
sessions cannot run on Windows, so the listing is simply empty there.

Windows is simulated: sys.platform is win32 and os has no getuid.
"""
import asyncio
import os
import sys

import pytest

from app.shadow import client, registry


@pytest.fixture
def windows_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delattr(os, "getuid", raising=False)
    return tmp_path


def test_listing_is_empty_instead_of_raising(windows_home):
    assert client.list_sessions() == []
    assert registry.sessions_dir().is_dir()


def test_the_tool_reports_no_sessions(windows_home):
    from app.mcp.tools import shadow_tools
    tool = next(cls for cls in vars(shadow_tools).values()
                if isinstance(cls, type) and getattr(cls, "name", None) == "shadow_list")()
    result = asyncio.run(tool.execute())
    assert result["ok"] is True and result["count"] == 0, result


def test_posix_still_refuses_a_directory_it_does_not_own(tmp_path, monkeypatch):
    if sys.platform == "win32" or not hasattr(os, "getuid"):
        pytest.skip("POSIX ownership check")
    from app.shadow import sock_server
    d = tmp_path / "d"
    d.mkdir()
    monkeypatch.setattr(os, "getuid", lambda: os.stat(d).st_uid + 1)
    with pytest.raises(RuntimeError, match="not owned"):
        sock_server.assert_private_dir(str(d))
