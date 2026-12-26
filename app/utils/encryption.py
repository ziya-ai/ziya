"""
Application Level Encryption (ALE) for data at rest.

Implements envelope encryption:
- Data Encryption Keys (DEKs): AES-256-GCM, one per project, stored wrapped
- Key Encryption Keys (KEKs): derived from plugin provider (Midway/KMS/passphrase)

This module is the single integration point for all storage layers.
Callers use get_encryptor() and call encrypt()/decrypt().

File format for encrypted data:
    ZIYA-ALE-V1\\x00  (12 bytes magic)
    version           (1 byte, currently 0x01)
    dek_id_len        (1 byte)
    dek_id            (variable, utf-8)
    nonce             (12 bytes, AES-GCM)
    ciphertext+tag    (variable, AES-256-GCM authenticated)

When the policy requires encryption and it cannot be done (no KEK, a failed
self-test, no usable DEK), ``encrypt()`` raises ``EncryptionUnavailableError``
and nothing is written: ``is_enabled()`` stays True so that every caller of
the form ``encrypt(x) if is_enabled(c) else x`` refuses instead of writing
plaintext.  A policy with ``required=False`` (the ``ZIYA_ENCRYPTION_KEY``
opt-in) keeps the older behaviour: a warning, then plaintext.

A KEK that no longer unwraps the keyring's active DEK has been replaced.
That is reported and writes are refused under either kind of policy; no new
DEK is generated, since that would leave everything already encrypted
unreadable without saying so.  When the previous KEK is supplied alongside
the new one (``ZIYA_ENCRYPTION_KEY_PREVIOUS``, or a provider's
``previous_keks()``), the DEKs are re-wrapped under the new KEK.
"""

import hashlib
import json
import os
import struct
import time
import threading
from pathlib import Path
from typing import Any, Dict, Optional

from app.utils.logging_utils import logger

MAGIC = b"ZIYA-ALE-V1\x00"
FORMAT_VERSION = 1


class EncryptionUnavailableError(RuntimeError):
    """Encryption is required and cannot be done.  Nothing was encrypted, and
    the caller must not write the data in plaintext."""

# Lazy-loaded to avoid hard dependency for community users
_cryptography_available: Optional[bool] = None


def _ensure_cryptography():
    """Check that the cryptography library is installed."""
    global _cryptography_available
    if _cryptography_available is None:
        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: F401
            _cryptography_available = True
        except ImportError:
            _cryptography_available = False
    if not _cryptography_available:
        raise ImportError(
            "Encryption requires the 'cryptography' package. "
            "Install with: pip install cryptography"
        )


class WrappedDEK:
    """A Data Encryption Key entry in the keyring."""

    def __init__(self, dek_id: str, wrapped_key: bytes, kek_id: str,
                 created_at: float, status: str = "active"):
        self.dek_id = dek_id
        self.wrapped_key = wrapped_key  # DEK encrypted with KEK
        self.kek_id = kek_id
        self.created_at = created_at
        self.status = status  # "active" | "decrypt-only" | "retired"

    def to_dict(self) -> dict:
        return {
            "dek_id": self.dek_id,
            "wrapped_key": self.wrapped_key.hex(),
            "kek_id": self.kek_id,
            "created_at": self.created_at,
            "status": self.status,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "WrappedDEK":
        return cls(
            dek_id=d["dek_id"],
            wrapped_key=bytes.fromhex(d["wrapped_key"]),
            kek_id=d["kek_id"],
            created_at=d["created_at"],
            status=d.get("status", "active"),
        )


class Keyring:
    """Manages wrapped DEKs on disk at ~/.ziya/keyring.json."""

    def __init__(self, path: Optional[Path] = None):
        if path is None:
            from app.utils.paths import get_ziya_home
            path = get_ziya_home() / "keyring.json"
        self.path = path
        self._entries: Dict[str, WrappedDEK] = {}
        self._lock = threading.Lock()
        # Set when the file exists and could not be read.  Such a keyring is
        # never written: saving would replace the wrapped DEKs with nothing.
        self.load_error: Optional[str] = None
        self._load()

    def _load(self):
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text())
            entries = {}
            for entry in data.get("keys", []):
                w = WrappedDEK.from_dict(entry)
                entries[w.dek_id] = w
            self._entries = entries
        except Exception as e:
            self.load_error = f"{type(e).__name__}: {e}"
            logger.error(f"🔑 Keyring {self.path} exists but cannot be read: {self.load_error}")

    def _save(self):
        if self.load_error:
            raise EncryptionUnavailableError(
                f"The keyring at {self.path} could not be read ({self.load_error}) and is "
                "left as it is: writing it would discard the keys it holds.")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = {"keys": [w.to_dict() for w in self._entries.values()]}
        tmp = self.path.with_suffix(".tmp")
        # PenPal #134 [CWE-200]: create the temp file 0o600 ATOMICALLY rather
        # than write_text()+chmod. The old pattern left the wrapped-DEK keyring
        # world-readable (0o644 under the default umask) in the window between
        # the write and the chmod — a local reader could grab it there. os.open
        # with mode 0o600 + fchmod (umask-independent) means the file is never
        # group/world-readable at any instant.
        payload = json.dumps(data, indent=2).encode("utf-8")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            if hasattr(os, "fchmod"):  # no group/other bits on Windows
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(payload)
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        os.replace(str(tmp), str(self.path))

    def _backup(self):
        """Create a timestamped backup of the keyring before mutations."""
        if not self.path.exists():
            return
        backup_dir = self.path.parent / "keyring_backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        backup_path = backup_dir / f"keyring-{int(time.time())}.json"
        try:
            import shutil
            shutil.copy2(self.path, backup_path)
            # Keep only the 10 most recent backups
            backups = sorted(backup_dir.glob("keyring-*.json"))
            for old in backups[:-10]:
                old.unlink(missing_ok=True)
            logger.debug(f"🔑 Keyring backed up to {backup_path.name}")
        except Exception as e:
            logger.warning(f"🔑 Keyring backup failed (non-fatal): {e}")

    def get_active_dek(self) -> Optional[WrappedDEK]:
        with self._lock:
            for w in self._entries.values():
                if w.status == "active":
                    return w
        return None

    def get_dek(self, dek_id: str) -> Optional[WrappedDEK]:
        return self._entries.get(dek_id)

    def add_dek(self, wrapped: WrappedDEK):
        with self._lock:
            self._entries[wrapped.dek_id] = wrapped
            self._save()

    def rotate_active(self, new_wrapped: WrappedDEK):
        """Mark existing active DEK as decrypt-only, set new one active."""
        with self._lock:
            # PenPal #147 [CWE-667]: _backup() copies the on-disk keyring; it
            # must run under the same lock as the mutate+_save() below, or a
            # concurrent rotate/rewrap can back up a torn file (or read
            # _entries mid-mutation). Keep backup+mutate+save atomic.
            self._backup()
            for w in self._entries.values():
                if w.status == "active":
                    w.status = "decrypt-only"
            self._entries[new_wrapped.dek_id] = new_wrapped
            self._save()
        logger.info(f"🔑 DEK rotated: new DEK {new_wrapped.dek_id}")

    def rewrap_all(self, old_kek: bytes, new_kek: bytes, new_kek_id: str):
        """Re-wrap all DEKs with a new KEK (KEK rotation)."""
        _ensure_cryptography()
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        with self._lock:
            # PenPal #147 [CWE-667]: backup under the lock (see rotate_active).
            self._backup()
            for w in self._entries.values():
                if w.status == "retired":
                    continue
                # Unwrap with old KEK
                old_gcm = AESGCM(old_kek)
                nonce = w.wrapped_key[:12]
                raw_dek = old_gcm.decrypt(nonce, w.wrapped_key[12:], None)
                # Re-wrap with new KEK
                new_gcm = AESGCM(new_kek)
                new_nonce = os.urandom(12)
                new_wrapped = new_nonce + new_gcm.encrypt(new_nonce, raw_dek, None)
                w.wrapped_key = new_wrapped
                w.kek_id = new_kek_id
            self._save()
        logger.info(f"🔑 KEK rotation: re-wrapped {len(self._entries)} DEK(s)")

    @staticmethod
    def _try_unwrap(kek: bytes, w: WrappedDEK) -> Optional[bytes]:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        try:
            return AESGCM(kek).decrypt(w.wrapped_key[:12], w.wrapped_key[12:], None)
        except Exception:  # noqa: BLE001 -- InvalidTag, or a malformed entry
            return None

    def reconcile(self, kek: bytes, kek_id: str, previous_keks=None) -> Dict[str, Any]:
        """Make every DEK that can be, wrapped under ``kek``.

        A DEK the current KEK unwraps is left alone (its ``kek_id`` label is
        corrected if it differs).  One it does not unwrap is tried against
        ``previous_keks()`` (a callable, asked only when needed) and, when one
        of those unwraps it, re-wrapped under ``kek``.  Returns
        ``{"rewrapped": [...], "relabeled": [...], "orphaned": [WrappedDEK, ...]}``;
        an orphaned DEK is one no supplied KEK unwraps, and is left untouched.
        The keyring is backed up and saved only if something changed.
        """
        _ensure_cryptography()
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        out: Dict[str, Any] = {"rewrapped": [], "relabeled": [], "orphaned": []}
        olds = None
        with self._lock:
            updates = []
            for w in self._entries.values():
                if w.status == "retired":
                    continue
                if self._try_unwrap(kek, w) is not None:
                    if w.kek_id != kek_id:
                        updates.append((w, w.wrapped_key))
                        out["relabeled"].append(w.dek_id)
                    continue
                if olds is None:
                    olds = list(previous_keks() if callable(previous_keks) else previous_keks or [])
                raw = next((r for r in (self._try_unwrap(k, w) for k in olds) if r is not None), None)
                if raw is None:
                    out["orphaned"].append(w)
                    continue
                nonce = os.urandom(12)
                updates.append((w, nonce + AESGCM(kek).encrypt(nonce, raw, None)))
                out["rewrapped"].append(w.dek_id)
            if updates:
                self._backup()
                for w, wrapped in updates:
                    w.wrapped_key = wrapped
                    w.kek_id = kek_id
                self._save()
        if out["rewrapped"]:
            logger.info(f"🔑 KEK rotation: re-wrapped {len(out['rewrapped'])} DEK(s) under {kek_id}")
        return out


class DataEncryptor:
    """
    Main encryption interface for storage layers.

    Usage:
        encryptor = get_encryptor()
        if encryptor.is_enabled():
            ciphertext = encryptor.encrypt(plaintext_bytes, category="conversation_data")
            plaintext = encryptor.decrypt(ciphertext_bytes)
    """

    # Why encryption that the policy demands cannot be done; None when it can
    # (or when there is no such demand).  While set, encrypt() refuses.
    _unavailable_reason: Optional[str] = None
    _migration_passphrase: Optional[str] = None

    def __init__(self):
        self._policy = None
        self._kek: Optional[bytes] = None
        self._kek_id: Optional[str] = None
        self._keyring: Optional[Keyring] = None
        self._initialized = False
        self._lock = threading.Lock()

    def _initialize(self):
        if self._initialized:
            return
        with self._lock:
            if self._initialized:
                return
            try:
                from app.plugins import get_effective_encryption_policy
                self._policy = get_effective_encryption_policy()
            except Exception as e:
                logger.error(f"🔐 ALE initialization failed: {e}")
                self._policy = None
                self._initialized = True
                return

            if not self._policy.enabled:
                logger.debug("🔐 ALE disabled (no encryption policy active)")
                self._initialized = True
                return

            reason, always = None, False
            try:
                reason, always = self._prepare_keys()
            except ImportError as e:
                reason = str(e)
            except Exception as e:
                reason = f"initialization failed: {type(e).__name__}: {e}"

            # Mark initialized BEFORE self-test so encrypt()/decrypt()
            # don't re-enter _initialize() and deadlock on self._lock.
            self._initialized = True

            if reason is None and not self._self_test():
                reason = "the encrypt/decrypt self-test failed"
            if reason is not None:
                self._cannot_encrypt(reason, always)
                return

            # First-time activation: snapshot existing data before any writes
            self._backup_on_first_activation()

            active = self._keyring.get_active_dek()
            logger.info(f"🔐 ALE initialized: {self._policy.kek_source} KEK, "
                        f"active DEK: {active.dek_id if active else 'none'}")

    def _cannot_encrypt(self, reason: str, always: bool = False) -> None:
        """Encryption is on by policy and cannot be done, for ``reason``.

        Under a policy that requires encryption (and, with ``always``, under
        any policy) the encryptor stays enabled and refuses to encrypt, so
        nothing is written in plaintext.  Under an optional policy it turns
        itself off, as it always did.
        """
        if always or getattr(self._policy, "required", True):
            self._unavailable_reason = reason
            why = getattr(self._policy, "policy_reason", "") or "policy"
            logger.error(
                f"🔐 ALE: encryption is required ({why}) but cannot be done: {reason}. "
                "Data that must be encrypted will NOT be written until this is fixed; "
                "nothing is written in plaintext.")
            return
        logger.warning(f"🔐 ALE: {reason} — encryption is optional here, falling back to plaintext")
        self._policy.enabled = False

    def is_required(self) -> bool:
        """True when the policy in force requires encryption: a write that
        cannot be encrypted must then be refused, not made in plaintext."""
        self._initialize()
        if self._unavailable_reason:
            return True
        return bool(self._policy and self._policy.enabled
                    and getattr(self._policy, "required", True))

    def unavailable_reason(self) -> Optional[str]:
        """Why required encryption cannot be done, or None."""
        self._initialize()
        return self._unavailable_reason

    def _prepare_keys(self):
        """Load the keyring, resolve the KEK and make sure there is an active
        DEK it unwraps.  Returns ``(reason, always)``: ``reason`` is None when
        the keys are usable; ``always`` marks a reason that refuses writes
        under an optional policy too (a replaced KEK, an unreadable keyring:
        going on would orphan data, not merely leave it unencrypted)."""
        _ensure_cryptography()
        self._keyring = Keyring()
        if self._keyring.load_error:
            return (f"the keyring {self._keyring.path} exists but cannot be read "
                    f"({self._keyring.load_error}); it was left untouched. Restore it from "
                    f"{self._keyring.path.parent / 'keyring_backups'}"), True

        self._kek = self._resolve_kek()
        if self._kek is None:
            return ("the key encryption key (KEK) is unavailable: no encryption provider "
                    "supplied one and ZIYA_ENCRYPTION_KEY is not set"), False

        found = self._keyring.reconcile(self._kek, self._kek_id, self._previous_keks)
        orphaned = {w.dek_id: w for w in found["orphaned"]}
        active = self._keyring.get_active_dek()
        if active is not None and active.dek_id in orphaned:
            return (f"the KEK has been replaced: the keyring's active DEK {active.dek_id} was "
                    f"wrapped under KEK '{active.kek_id}' and the current KEK '{self._kek_id}' "
                    "does not unwrap it. Everything already encrypted is unreadable with this "
                    "KEK, and no new key was generated. Restore the previous KEK; or supply it "
                    "alongside the new one so the DEKs are re-wrapped (ZIYA_ENCRYPTION_KEY_PREVIOUS "
                    "for a passphrase, previous_keks() for a provider); or, to give up the data "
                    f"encrypted so far, move {self._keyring.path} aside"), True
        if orphaned:
            logger.warning(
                f"🔑 {len(orphaned)} decrypt-only DEK(s) in the keyring were wrapped under a KEK "
                f"that is no longer supplied ({', '.join(sorted({w.kek_id for w in orphaned.values()}))}); "
                "files encrypted with them stay unreadable until that KEK is supplied alongside "
                "the current one.")

        if active is None:
            self._generate_dek()
        elif self._policy.dek_rotation_interval:
            age = time.time() - active.created_at
            max_age = self._policy.dek_rotation_interval.total_seconds()
            if age > max_age:
                logger.info(f"🔑 DEK age ({age/86400:.1f} days) exceeds rotation interval ({max_age/86400:.1f} days)")
                self._generate_dek()
        return None, False

    def _previous_keks(self) -> list:
        """KEKs that may have wrapped DEKs before the current one: what the
        providers name as previous, and for a passphrase the legacy
        static-salt derivation and ``ZIYA_ENCRYPTION_KEY_PREVIOUS``."""
        keks = []
        from app.plugins import get_encryption_providers
        for provider in get_encryption_providers():
            fn = getattr(provider, "previous_keks", None)
            if fn is None:
                continue
            try:
                if not provider.should_apply():
                    continue
                keks += [k for k in (fn() or []) if isinstance(k, (bytes, bytearray)) and len(k) == 32]
            except Exception as e:
                logger.warning(f"🔑 previous_keks() failed for {getattr(provider, 'provider_id', '?')}: {e}")
        current = self._migration_passphrase
        if current:
            # T1-4 migration: DEKs wrapped before per-install salts.
            keks.append(self._derive_passphrase_kek(current, self._LEGACY_STATIC_SALT))
            previous = os.environ.get("ZIYA_ENCRYPTION_KEY_PREVIOUS")
            if previous:
                keks.append(self._derive_passphrase_kek(previous, self._get_or_create_passphrase_salt()))
                keks.append(self._derive_passphrase_kek(previous, self._LEGACY_STATIC_SALT))
        return [bytes(k) for k in keks]

    def _self_test(self) -> bool:
        """Encrypt and decrypt a canary value to verify the full pipeline works."""
        try:
            canary = b"ZIYA_CANARY_" + os.urandom(16)
            # _seal, not encrypt(): the canary has no category, and a policy
            # that names its categories would otherwise hand it back as
            # plaintext and fail the test.
            encrypted = self._seal(canary)
            if not is_encrypted(encrypted):
                logger.error("🔐 Self-test: no envelope was produced")
                return False
            decrypted = self.decrypt(encrypted)
            if decrypted != canary:
                logger.error("🔐 Self-test: decrypted canary does not match original")
                return False
            logger.debug("🔐 Self-test passed: encrypt→decrypt round-trip OK")
            return True
        except Exception as e:
            logger.error(f"🔐 Self-test failed with exception: {e}")
            return False

    def _backup_on_first_activation(self):
        """
        One-time snapshot of ~/.ziya/projects/ before encryption writes begin.

        Creates ~/.ziya/pre_encryption_backup/ with a copy of all project
        data.  Only runs once — if the backup dir already exists, skips.
        """
        try:
            from app.utils.paths import get_ziya_home
            ziya_home = get_ziya_home()
            backup_dir = ziya_home / "pre_encryption_backup"

            if backup_dir.exists():
                return  # Already backed up from a previous activation

            projects_dir = ziya_home / "projects"
            if not projects_dir.exists():
                return  # Nothing to back up

            import shutil
            shutil.copytree(projects_dir, backup_dir / "projects")

            # Also back up file_states.json if it exists
            for name in ("file_states.json", "token_calibration.json"):
                src = ziya_home / name
                if src.exists():
                    shutil.copy2(src, backup_dir / name)

            logger.info(f"🔐 Pre-encryption backup created at {backup_dir}")
        except Exception as e:
            logger.warning(f"🔐 Pre-encryption backup failed (non-fatal): {e}")

    def _resolve_kek(self) -> Optional[bytes]:
        """Resolve the KEK from the configured source."""
        from app.plugins import get_encryption_providers

        # Try plugin providers first
        for provider in get_encryption_providers():
            try:
                if not provider.should_apply():
                    continue
                kek = provider.derive_kek()
                if kek and len(kek) == 32:
                    self._kek_id = provider.get_kek_identifier()
                    logger.debug(f"🔑 KEK from provider {provider.provider_id} (id: {self._kek_id[:8]}...)")
                    return kek
            except Exception as e:
                logger.warning(f"🔑 KEK derivation failed for {provider.provider_id}: {e}")

        # Fallback: passphrase from env var
        passphrase = os.environ.get("ZIYA_ENCRYPTION_KEY")
        if passphrase:
            salt = self._get_or_create_passphrase_salt()
            kek = self._derive_passphrase_kek(passphrase, salt)
            # Stash so _previous_keks() can re-derive the KEKs that may have
            # wrapped existing DEKs (legacy static salt, a previous passphrase).
            self._migration_passphrase = passphrase
            self._kek_id = f"passphrase-{hashlib.sha256(kek).hexdigest()[:12]}"
            logger.info("🔑 KEK derived from ZIYA_ENCRYPTION_KEY passphrase")
            return kek

        return None

    # Legacy salt used before per-install random salts (T1-4). Retained ONLY
    # to recompute the old KEK and migrate existing data on upgrade.
    _LEGACY_STATIC_SALT = b"ziya-ale-v1-passphrase"

    def _passphrase_salt_path(self) -> Path:
        from app.utils.paths import get_ziya_home
        return get_ziya_home() / "ale_passphrase_salt"

    def _get_or_create_passphrase_salt(self) -> bytes:
        """Return the per-install PBKDF2 salt, creating it on first use.

        A random per-install salt defeats cross-installation precomputation
        (rainbow tables): two installs with the same passphrase no longer
        derive the same KEK.
        """
        path = self._passphrase_salt_path()
        if path.exists():
            return path.read_bytes()
        salt = os.urandom(16)
        path.parent.mkdir(parents=True, exist_ok=True)
        # PenPal #134 [CWE-200]: write the salt 0o600 atomically (see
        # Keyring._save). Though the salt is less sensitive than a wrapped DEK,
        # it is still per-install secret material used in KEK derivation, and
        # the write-then-chmod window exposed it world-readable identically.
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            if hasattr(os, "fchmod"):  # no group/other bits on Windows
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(salt)
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        logger.info("🔑 Generated per-install passphrase salt")
        return salt

    @staticmethod
    def _derive_passphrase_kek(passphrase: str, salt: bytes) -> bytes:
        from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
        from cryptography.hazmat.primitives import hashes
        kdf = PBKDF2HMAC(
            algorithm=hashes.SHA256(), length=32, salt=salt, iterations=600_000,
        )
        return kdf.derive(passphrase.encode())

    def _generate_dek(self):
        """Generate a new DEK, wrap it, and store in keyring."""
        if self._unavailable_reason:
            # e.g. the periodic rotation check (app/server.py): a new DEK
            # under a KEK that does not unwrap the others would hide the fault.
            raise EncryptionUnavailableError(f"No new DEK: {self._unavailable_reason}.")
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        raw_dek = os.urandom(32)
        dek_id = hashlib.sha256(raw_dek).hexdigest()[:16]

        # Wrap DEK with KEK
        gcm = AESGCM(self._kek)
        nonce = os.urandom(12)
        wrapped = nonce + gcm.encrypt(nonce, raw_dek, None)

        entry = WrappedDEK(
            dek_id=dek_id,
            wrapped_key=wrapped,
            kek_id=self._kek_id,
            created_at=time.time(),
            status="active",
        )
        self._keyring.rotate_active(entry)

    def _unwrap_dek(self, wrapped: WrappedDEK) -> bytes:
        """Unwrap a DEK using the current KEK."""
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        gcm = AESGCM(self._kek)
        nonce = wrapped.wrapped_key[:12]
        return gcm.decrypt(nonce, wrapped.wrapped_key[12:], None)

    def is_enabled(self, category: str = "") -> bool:
        """Check if encryption is active, optionally for a category."""
        self._initialize()
        if not self._policy or not self._policy.enabled:
            return False
        if category:
            return self._policy.requires_encryption(category)
        return True

    def encrypt(self, plaintext: bytes, category: str = "") -> bytes:
        """Encrypt data, returning the binary envelope.

        Returns ``plaintext`` unchanged when the policy does not ask for this
        category to be encrypted.  Raises ``EncryptionUnavailableError`` when
        it does and encryption cannot be done: the caller writes nothing.
        """
        self._initialize()
        if not self.is_enabled(category):
            return plaintext
        if self._unavailable_reason:
            raise EncryptionUnavailableError(
                f"Refusing to write unencrypted data: {self._unavailable_reason}.")
        return self._seal(plaintext)

    def _seal(self, plaintext: bytes) -> bytes:
        """The envelope for ``plaintext`` under the active DEK."""
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        active = self._keyring.get_active_dek() if self._keyring is not None else None
        if not active:
            if getattr(self._policy, "required", True):
                raise EncryptionUnavailableError(
                    "Refusing to write unencrypted data: the keyring has no active DEK.")
            logger.error("🔐 No active DEK — cannot encrypt")
            return plaintext

        raw_dek = self._unwrap_dek(active)
        gcm = AESGCM(raw_dek)
        nonce = os.urandom(12)
        ciphertext = gcm.encrypt(nonce, plaintext, None)

        dek_id_bytes = active.dek_id.encode("utf-8")

        # Build envelope: magic + version + dek_id_len + dek_id + nonce + ciphertext
        envelope = (
            MAGIC
            + struct.pack("BB", FORMAT_VERSION, len(dek_id_bytes))
            + dek_id_bytes
            + nonce
            + ciphertext
        )
        return envelope

    def decrypt(self, envelope: bytes) -> bytes:
        """Decrypt an encrypted envelope, returning plaintext."""
        self._initialize()

        if not envelope.startswith(MAGIC):
            # Not encrypted — return as-is (plaintext backward compatibility)
            return envelope

        # CWE-476 (PenPal #148): the input IS an encrypted envelope (magic
        # matched), but if encryption is disabled or key material never
        # initialized (ZIYA_ENCRYPTION_KEY unset / KEK provider failed),
        # self._keyring / self._kek are None. Dereferencing self._keyring
        # below raised a bare AttributeError that every caller's broad
        # `except` swallows — so a genuinely-encrypted file read back as
        # None/[] and its data silently vanished. Raise a controlled,
        # descriptive error instead (mirrors encrypt()'s is_enabled guard,
        # and the "DEK not found"/"decryption failed" ValueErrors this same
        # method already raises for other unreadable-file conditions). This
        # is placed AFTER the MAGIC check so plaintext passthrough — reading
        # an unencrypted file while encryption is disabled — still works.
        if self._keyring is None or self._kek is None:
            raise ValueError(
                "Cannot decrypt an encrypted file: encryption is disabled or "
                "key material is unavailable. Set ZIYA_ENCRYPTION_KEY (or make "
                "the KEK provider reachable) to read data written while "
                "encryption was enabled."
            )

        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        offset = len(MAGIC)
        version, dek_id_len = struct.unpack_from("BB", envelope, offset)
        offset += 2

        dek_id = envelope[offset:offset + dek_id_len].decode("utf-8")
        offset += dek_id_len

        nonce = envelope[offset:offset + 12]
        offset += 12

        ciphertext = envelope[offset:]

        wrapped = self._keyring.get_dek(dek_id)
        if not wrapped:
            raise ValueError(
                f"DEK {dek_id} not found in keyring — data cannot be decrypted. "
                f"If you changed ZIYA_ENCRYPTION_KEY, the old key is needed to read "
                f"existing data. Check ~/.ziya/keyring_backups/ for recovery."
            )

        try:
            raw_dek = self._unwrap_dek(wrapped)
            gcm = AESGCM(raw_dek)
            return gcm.decrypt(nonce, ciphertext, None)
        except Exception as e:
            raise ValueError(
                f"Decryption failed for DEK {dek_id} (wrapped under KEK '{wrapped.kek_id}', "
                f"current KEK '{self._kek_id}'): {e}. "
                f"This usually means the KEK (passphrase or key file) has been replaced: "
                f"restore the previous one, or supply it alongside the new one "
                f"(ZIYA_ENCRYPTION_KEY_PREVIOUS for a passphrase) so the DEKs are re-wrapped."
            ) from e


# Singleton
_encryptor: Optional[DataEncryptor] = None
_encryptor_lock = threading.Lock()


def get_encryptor() -> DataEncryptor:
    """Get the global DataEncryptor singleton."""
    global _encryptor
    if _encryptor is None:
        with _encryptor_lock:
            if _encryptor is None:
                _encryptor = DataEncryptor()
    return _encryptor


def is_encrypted(data: bytes) -> bool:
    """Check if data starts with the ALE magic bytes."""
    return data[:len(MAGIC)] == MAGIC
