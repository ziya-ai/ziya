"""End-to-end retention acceptance: real executor, storage, CLI and wrappers; isolated state."""
import os

import pytest


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    for key, value in {
        "HOME": str(tmp_path), "ZIYA_HOME": str(tmp_path / "home"),
        "ZIYA_USER_CODEBASE_DIR": str(tmp_path / "project"),
        "ZIYA_DISABLE_PLUGINS": "1", "ZIYA_MODE": "test",
        "ZIYA_ENDPOINT": "bedrock", "ZIYA_MODEL": "sonnet4.0",
        "ZIYA_ENABLE_MCP": "true",
    }.items():
        monkeypatch.setenv(key, value)
    root = tmp_path / "project"
    root.mkdir()
    # The end-of-turn feedback poll idles for its whole window when nothing
    # arrives; every executor run here would otherwise cost ten seconds.
    monkeypatch.setattr(
        "app.streaming_tool_executor.StreamingToolExecutor._FEEDBACK_GRACE_SECONDS",
        0, raising=False)
    from app import context
    old_root = context._request_project_root.set(str(root))
    old_cid = context._request_conversation_id.set("acceptance-owner")
    # Real ALE AES-GCM/keyring, only the KEK source is test-supplied.
    from app.utils import encryption as enc
    from app.plugins.interfaces import EncryptionPolicy
    encryptor = enc.DataEncryptor()
    encryptor._policy = EncryptionPolicy(enabled=True)
    encryptor._kek = os.urandom(32)
    encryptor._kek_id = "acceptance-only"
    encryptor._keyring = enc.Keyring(tmp_path / "home" / "keyring.json")
    encryptor._initialized = True
    encryptor._generate_dek()
    monkeypatch.setattr(enc, "_encryptor", encryptor)
    assert encryptor.decrypt(encryptor.encrypt(b"positive control", category="conversation_data")) == b"positive control"
    yield root, encryptor
    context._request_project_root.reset(old_root)
    context._request_conversation_id.reset(old_cid)
