"""The MCP manager keeps its state under the Ziya home.

Found on the 2026-12-04 stall hunt.  ``MCPManager.__init__`` wrote the
session nonce, the approval-TTL bound and the tool-fingerprint stores to
``~/.ziya`` whatever ``ZIYA_HOME`` said.  Test runs and scratch scripts
redirect ``ZIYA_HOME``, so each one that built a manager overwrote the
running server's ``.session_nonce``: 22 tests of one suite run did, and a
benchmark did three times in three minutes.  ``ziya-approve --session`` binds
a grant to the nonce in that file, the server holds a different one, and
every grant was refused until the server restarted.

``ziya-approve`` already resolved these files under ``ZIYA_HOME``; the seam
asserted here is that the signer reads the nonce the manager wrote.
"""
import json

import pytest

from app.mcp.manager import MCPManager
from app.utils import ziya_approve


@pytest.fixture
def homes(tmp_path, monkeypatch):
    user_dir = tmp_path / "home" / ".ziya"
    ziya_home = tmp_path / "elsewhere" / "ziya"
    user_dir.mkdir(parents=True)
    ziya_home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ZIYA_HOME", str(ziya_home))
    monkeypatch.delenv("SUDO_USER", raising=False)
    return user_dir, ziya_home


def test_building_a_manager_leaves_the_user_home_alone(homes):
    user_dir, ziya_home = homes
    (user_dir / ".session_nonce").write_text("the-running-servers-nonce")
    (user_dir / "mcp_tool_fingerprints.json").write_text(json.dumps({"shell": "live"}))

    m = MCPManager()

    assert (ziya_home / ".session_nonce").read_text() == m._session_nonce   # it was written, here
    assert (user_dir / ".session_nonce").read_text() == "the-running-servers-nonce"
    assert sorted(p.name for p in user_dir.iterdir()) == [".session_nonce", "mcp_tool_fingerprints.json"]
    assert m._fingerprint_store_path.parent == ziya_home
    assert m._force_accept_store_path.parent == ziya_home
    assert m._tool_fingerprints == {}        # the user home's baseline was not loaded either


def test_the_signer_reads_the_nonce_the_manager_wrote(homes, monkeypatch):
    monkeypatch.delenv("ZIYA_APPROVE_CONFIG", raising=False)
    m = MCPManager()
    config_path = ziya_approve._mcp_config_path()
    assert ziya_approve._read_session_nonce(config_path) == m._session_nonce


def test_the_manager_reads_the_grant_the_signer_wrote(homes, monkeypatch):
    monkeypatch.delenv("ZIYA_APPROVE_CONFIG", raising=False)
    m = MCPManager()
    record = {"nonce": m._session_nonce, "delta": {"ALLOW_COMMANDS": ["ffmpeg"]},
              "scope_hash": "h", "provider": "os-credential", "granted_by": "t",
              "granted_at": 1, "signature": "c2ln"}
    written = ziya_approve._write_session_grant(ziya_approve._mcp_config_path(), record)
    assert written.parent == homes[1]
    assert m.apply_session_grant("shell") == record
