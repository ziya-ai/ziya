"""Encryption that the policy requires is never replaced by plaintext, and a
replaced key encryption key (KEK) is reported instead of papered over
(app/utils/encryption.py; audit .ziya/audit_1212/E/RESULT.md section 5).

Every test runs the real DataEncryptor against a throwaway ZIYA_HOME, with
the policy and the KEK supplied by a provider object defined here.  No real
key material is read.
"""
import json
import os
from pathlib import Path

import pytest

pytest.importorskip("cryptography")

import app.plugins as plugins
import app.utils.encryption as enc_mod
from app.plugins.interfaces import EncryptionPolicy
from app.utils.encryption import (DataEncryptor, EncryptionUnavailableError, Keyring, WrappedDEK,
                                  is_encrypted)

K1, K2, K3 = b"\x01" * 32, b"\x02" * 32, b"\x03" * 32
SECRET = b'{"conversation": "secret"}'


class Provider:
    provider_id = "test"
    priority = 0

    def __init__(self, kek, kid, previous=(), **policy):
        self.kek, self.kid, self.previous = kek, kid, list(previous)
        self.policy = dict(enabled=True, kek_source="file", **policy)

    def should_apply(self):
        return True

    def get_encryption_policy(self):
        return EncryptionPolicy(**self.policy)

    def derive_kek(self):
        return self.kek

    def get_kek_identifier(self):
        return self.kid

    def previous_keks(self):
        return self.previous


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path))
    monkeypatch.delenv("ZIYA_ENCRYPTION_KEY", raising=False)
    monkeypatch.delenv("ZIYA_ENCRYPTION_KEY_PREVIOUS", raising=False)
    monkeypatch.setattr(plugins, "_encryption_providers", [])
    monkeypatch.setattr(enc_mod, "_encryptor", None)
    return tmp_path


def make(monkeypatch, provider=None):
    """A fresh encryptor (as after a restart), installed as the singleton."""
    monkeypatch.setattr(plugins, "_encryption_providers", [provider] if provider else [])
    e = DataEncryptor()
    monkeypatch.setattr(enc_mod, "_encryptor", e)
    return e


def keyring_bytes(home):
    p = home / "keyring.json"
    return p.read_bytes() if p.exists() else None


# -- (1) required encryption never becomes plaintext -------------------------

def test_required_and_no_kek_refuses_to_encrypt(home, monkeypatch):
    e = make(monkeypatch, Provider(None, "none"))
    assert e.is_enabled("conversation_data")          # callers still go to encrypt()
    with pytest.raises(EncryptionUnavailableError, match="KEK"):
        e.encrypt(SECRET, "conversation_data")
    assert "unavailable" in e.unavailable_reason()
    assert e.decrypt(SECRET) == SECRET                 # reading plaintext still works
    # A category the policy never encrypts is still written.
    assert e.encrypt(SECRET, "task_definition") == SECRET


def test_optional_and_no_kek_still_falls_back_to_plaintext(home, monkeypatch):
    e = make(monkeypatch, Provider(None, "none", required=False))
    assert not e.is_enabled("conversation_data")
    assert e.encrypt(SECRET, "conversation_data") == SECRET
    assert e.unavailable_reason() is None and not e.is_required()


@pytest.mark.parametrize("required", [True, False])
def test_failed_self_test(home, monkeypatch, required):
    monkeypatch.setattr(DataEncryptor, "_self_test", lambda self: False)
    e = make(monkeypatch, Provider(K1, "k1", required=required))
    if required:
        with pytest.raises(EncryptionUnavailableError, match="self-test"):
            e.encrypt(SECRET, "conversation_data")
    else:
        assert e.encrypt(SECRET, "conversation_data") == SECRET


@pytest.mark.parametrize("required", [True, False])
def test_no_active_dek(home, monkeypatch, required):
    e = make(monkeypatch, Provider(K1, "k1", required=required))
    assert is_encrypted(e.encrypt(SECRET, "conversation_data"))     # the path works first
    for w in e._keyring._entries.values():
        w.status = "decrypt-only"
    if required:
        with pytest.raises(EncryptionUnavailableError, match="no active DEK"):
            e.encrypt(SECRET, "conversation_data")
    else:
        assert e.encrypt(SECRET, "conversation_data") == SECRET


def test_missing_cryptography_is_refused_when_required(home, monkeypatch):
    def boom():
        raise ImportError("Encryption requires the 'cryptography' package.")
    monkeypatch.setattr(enc_mod, "_ensure_cryptography", boom)
    e = make(monkeypatch, Provider(K1, "k1"))
    with pytest.raises(EncryptionUnavailableError, match="cryptography"):
        e.encrypt(SECRET, "conversation_data")
    e = make(monkeypatch, Provider(K1, "k1", required=False))
    assert e.encrypt(SECRET, "conversation_data") == SECRET


def test_a_policy_that_names_its_categories_passes_the_self_test(home, monkeypatch):
    # The canary used to go through encrypt(canary, "self_test"): not a named
    # category, so it came back as plaintext and the self-test "failed".
    e = make(monkeypatch, Provider(K1, "k1", categories_requiring_encryption={"conversation_data"}))
    assert e.unavailable_reason() is None
    assert is_encrypted(e.encrypt(SECRET, "conversation_data"))
    assert e.encrypt(SECRET, "session_data") == SECRET


def test_which_policies_are_required(home, monkeypatch):
    monkeypatch.setenv("ZIYA_ENCRYPTION_KEY", "pw")
    assert plugins.get_effective_encryption_policy().required is False       # the user's opt-in
    monkeypatch.setattr(plugins, "_encryption_providers", [Provider(K1, "k1")])
    assert plugins.get_effective_encryption_policy().required is True        # a provider's demand
    monkeypatch.setattr(plugins, "_encryption_providers",
                        [Provider(K1, "k1", required=False), Provider(K1, "k1")])
    assert plugins.get_effective_encryption_policy().required is True        # any


# -- the callers: nothing reaches disk ---------------------------------------

def _broken(monkeypatch):
    return make(monkeypatch, Provider(None, "none"))


def test_storage_writers_write_nothing(home, monkeypatch):
    from app.agents import chat_turn_store
    from app.config.write_policy import WritePolicyManager
    from app.storage.base import BaseStorage
    from app.utils import json_storage, task_artifacts
    _broken(monkeypatch)
    out = home / "out"
    out.mkdir()

    with pytest.raises(EncryptionUnavailableError):
        WritePolicyManager._write_json_ale_aware(out / "project.json", {"settings": {}})
    with pytest.raises(EncryptionUnavailableError):
        json_storage.write_json_file(out / "a.json", {"a": 1})
    with pytest.raises(EncryptionUnavailableError):
        stub = type("S", (), {"_infer_category": staticmethod(BaseStorage._infer_category)})()
        BaseStorage._write_json(stub, out / "chats" / "c.json", {"a": 1})
    with pytest.raises(EncryptionUnavailableError):
        chat_turn_store._write(out / "turn.json", {"a": 1})
    token = task_artifacts._collector.set({"artifacts_dir": str(out / "art")})
    try:
        uri, err = task_artifacts.save_artifact_blob("render.png", b"PNG-bytes")
    finally:
        task_artifacts._collector.reset(token)
    assert uri is None and "must be encrypted" in err

    left = [p for p in out.rglob("*") if p.is_file()]
    assert left == [], left


def test_the_same_writers_encrypt_when_the_key_is_there(home, monkeypatch):
    from app.config.write_policy import WritePolicyManager
    from app.utils import task_artifacts
    make(monkeypatch, Provider(K1, "k1"))
    pf = home / "project.json"
    WritePolicyManager._write_json_ale_aware(pf, {"settings": {"x": 1}})
    assert is_encrypted(pf.read_bytes())
    assert WritePolicyManager._read_json_ale_aware(pf) == {"settings": {"x": 1}}
    token = task_artifacts._collector.set({"artifacts_dir": str(home / "art")})
    try:
        uri, err = task_artifacts.save_artifact_blob("render.png", b"PNG-bytes")
    finally:
        task_artifacts._collector.reset(token)
    assert err is None and is_encrypted(Path(uri).read_bytes())


def test_write_policy_plaintext_fallback_only_where_optional(home, monkeypatch):
    from app.config.write_policy import WritePolicyManager

    def fail(self, plaintext):
        raise ValueError("unwrap failed")
    for required in (True, False):
        e = make(monkeypatch, Provider(K1, "k1", required=required))
        e._initialize()
        monkeypatch.setattr(e, "_seal", fail.__get__(e))
        pf = home / f"p{required}.json"
        if required:
            with pytest.raises(ValueError):
                WritePolicyManager._write_json_ale_aware(pf, {"a": 1})
            assert not pf.exists()
        else:
            WritePolicyManager._write_json_ale_aware(pf, {"a": 1})
            assert json.loads(pf.read_bytes()) == {"a": 1}


# -- (2) a replaced KEK -------------------------------------------------------

@pytest.mark.parametrize("required", [True, False])
def test_a_replaced_kek_is_reported_and_no_key_is_generated(home, monkeypatch, required):
    ct = make(monkeypatch, Provider(K1, "file-K1", required=required)).encrypt(SECRET, "conversation_data")
    before = keyring_bytes(home)

    e2 = make(monkeypatch, Provider(K2, "file-K2", required=required))
    reason = e2.unavailable_reason()
    assert "replaced" in reason and "file-K1" in reason and "file-K2" in reason
    with pytest.raises(EncryptionUnavailableError, match="replaced"):
        e2.encrypt(b"new data", "conversation_data")
    with pytest.raises(ValueError, match="file-K1"):
        e2.decrypt(ct)
    with pytest.raises(EncryptionUnavailableError):
        e2._generate_dek()                               # the hourly rotation check (app/server.py)
    assert keyring_bytes(home) == before                 # nothing added, nothing rewrapped
    assert [w.status for w in e2._keyring._entries.values()] == ["active"]

    # Putting the old key back is all it takes: nothing was orphaned.
    e3 = make(monkeypatch, Provider(K1, "file-K1", required=required))
    assert e3.unavailable_reason() is None and e3.decrypt(ct) == SECRET


def test_rotation_with_the_previous_kek_supplied(home, monkeypatch):
    e1 = make(monkeypatch, Provider(K1, "file-K1"))
    ct_old = e1.encrypt(SECRET, "conversation_data")
    e1._generate_dek()                                   # a second DEK: one decrypt-only, one active
    ct_mid = e1.encrypt(b"mid", "conversation_data")

    e2 = make(monkeypatch, Provider(K2, "file-K2", previous=[K3, K1]))
    assert e2.unavailable_reason() is None
    assert e2.decrypt(ct_old) == SECRET and e2.decrypt(ct_mid) == b"mid"
    ct_new = e2.encrypt(b"new", "conversation_data")
    assert {w.kek_id for w in e2._keyring._entries.values()} == {"file-K2"}
    assert list((home / "keyring_backups").glob("keyring-*.json"))     # backed up before the rewrap

    # The old key is no longer needed, and is no longer accepted.
    e3 = make(monkeypatch, Provider(K2, "file-K2"))
    assert [e3.decrypt(c) for c in (ct_old, ct_mid, ct_new)] == [SECRET, b"mid", b"new"]
    assert "replaced" in make(monkeypatch, Provider(K1, "file-K1")).unavailable_reason()


def test_a_wrong_previous_kek_changes_nothing(home, monkeypatch):
    make(monkeypatch, Provider(K1, "file-K1")).encrypt(SECRET, "conversation_data")
    before = keyring_bytes(home)
    e2 = make(monkeypatch, Provider(K2, "file-K2", previous=[K3]))
    assert "replaced" in e2.unavailable_reason()
    assert keyring_bytes(home) == before


def test_a_renamed_kek_identifier_is_not_a_replacement(home, monkeypatch):
    ct = make(monkeypatch, Provider(K1, "old-label")).encrypt(SECRET, "conversation_data")
    e2 = make(monkeypatch, Provider(K1, "new-label"))
    assert e2.unavailable_reason() is None and e2.decrypt(ct) == SECRET
    assert [w.kek_id for w in e2._keyring._entries.values()] == ["new-label"]
    assert len(e2._keyring._entries) == 1               # and no new DEK for it


def _orphan_then_new_active(home, monkeypatch):
    """The keyring the old code left after a KEK replacement: the old DEK
    decrypt-only under K1, a new active DEK under K2."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    ct = make(monkeypatch, Provider(K1, "file-K1")).encrypt(SECRET, "conversation_data")
    raw, nonce = os.urandom(32), os.urandom(12)
    Keyring().rotate_active(WrappedDEK("newdek", nonce + AESGCM(K2).encrypt(nonce, raw, None),
                                       "file-K2", 1.0))
    return ct


def test_a_keyring_orphaned_earlier_still_works_and_heals_when_the_key_comes_back(home, monkeypatch):
    ct = _orphan_then_new_active(home, monkeypatch)
    e = make(monkeypatch, Provider(K2, "file-K2"))
    assert e.unavailable_reason() is None                # the active DEK is usable
    assert is_encrypted(e.encrypt(b"x", "conversation_data"))
    with pytest.raises(ValueError):
        e.decrypt(ct)
    healed = make(monkeypatch, Provider(K2, "file-K2", previous=[K1]))
    assert healed.decrypt(ct) == SECRET


def test_an_unreadable_keyring_is_left_alone(home, monkeypatch):
    make(monkeypatch, Provider(K1, "file-K1")).encrypt(SECRET, "conversation_data")
    (home / "keyring.json").write_bytes(b'{"keys": [{"dek_id": ')
    e = make(monkeypatch, Provider(K1, "file-K1", required=False))
    assert "cannot be read" in e.unavailable_reason()
    with pytest.raises(EncryptionUnavailableError):
        e.encrypt(SECRET, "conversation_data")
    assert (home / "keyring.json").read_bytes() == b'{"keys": [{"dek_id": '


# -- the passphrase (ZIYA_ENCRYPTION_KEY) -------------------------------------

def test_changed_passphrase_needs_the_previous_one(home, monkeypatch):
    monkeypatch.setenv("ZIYA_ENCRYPTION_KEY", "first")
    ct = make(monkeypatch).encrypt(SECRET, "conversation_data")
    assert is_encrypted(ct)
    before = keyring_bytes(home)

    monkeypatch.setenv("ZIYA_ENCRYPTION_KEY", "second")
    e2 = make(monkeypatch)
    assert "replaced" in e2.unavailable_reason() and "ZIYA_ENCRYPTION_KEY_PREVIOUS" in e2.unavailable_reason()
    with pytest.raises(EncryptionUnavailableError):
        e2.encrypt(b"x", "conversation_data")
    assert keyring_bytes(home) == before

    monkeypatch.setenv("ZIYA_ENCRYPTION_KEY_PREVIOUS", "first")
    e3 = make(monkeypatch)
    assert e3.unavailable_reason() is None and e3.decrypt(ct) == SECRET

    monkeypatch.delenv("ZIYA_ENCRYPTION_KEY_PREVIOUS")
    assert make(monkeypatch).decrypt(ct) == SECRET       # rewrapped: "second" alone is enough now


def test_legacy_static_salt_keyring_is_still_migrated(home, monkeypatch):
    monkeypatch.setenv("ZIYA_ENCRYPTION_KEY", "pw")
    with monkeypatch.context() as m:
        m.setattr(DataEncryptor, "_get_or_create_passphrase_salt",
                  lambda self: DataEncryptor._LEGACY_STATIC_SALT)
        ct = make(m).encrypt(SECRET, "conversation_data")
        legacy_id = next(iter(Keyring()._entries.values())).kek_id
    e = make(monkeypatch)                                # per-install salt now
    assert e.unavailable_reason() is None and e.decrypt(ct) == SECRET
    assert next(iter(e._keyring._entries.values())).kek_id not in (legacy_id, None)
    assert len(e._keyring._entries) == 1
