"""Authenticated encryption for secrets stored at rest (tokens, AI API keys).

Format: ``aesgcm1:`` + base64url(nonce[12] || ciphertext || tag[16]), AES-256-GCM from the
``cryptography`` package. Nothing here is home-made crypto: the cipher, the nonce size and
the key derivation (HKDF-SHA256) are standard library primitives.

Key source, in order:
1. An environment variable (any string; stretched to 32 bytes with HKDF-SHA256).
2. A random 32-byte key file created on first use with owner-only permissions.

Back-compat: values written by older builds start with ``enc:`` and were XOR-obfuscated
with a key derived from guessable data. They are still readable here so existing tokens
keep working, and callers re-encrypt them with :meth:`SecretBox.migrate` (see
``database.migrate_encrypted_secrets`` and ``server.migrate_encrypted_secrets``).
Values with no prefix are treated as legacy plaintext and are migrated the same way.

A value that fails authentication decrypts to ``""`` (the user re-enters the secret),
never to the ciphertext and never to unauthenticated garbage.
"""
from __future__ import annotations

import base64
import hashlib
import logging
import os
import secrets
from typing import Optional

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

log = logging.getLogger("commitmaster.secret_box")

PREFIX = "aesgcm1:"
LEGACY_PREFIX = "enc:"
_NONCE_BYTES = 12
_HKDF_SALT = b"commitmaster-secret-box-v1"

# Columns that hold encrypted secrets, as fixed (select, update) statements.
# Written out in full on purpose: no table or column name is ever built from a
# variable, so nothing outside this file can change what these queries touch.
ENCRYPTED_SECRET_QUERIES = (
    ("SELECT id, github_token FROM github_accounts "
     "WHERE github_token IS NOT NULL AND github_token != ''",
     "UPDATE github_accounts SET github_token = ? WHERE id = ?"),
    ("SELECT user_id, openai_api_key FROM user_preferences "
     "WHERE openai_api_key IS NOT NULL AND openai_api_key != ''",
     "UPDATE user_preferences SET openai_api_key = ? WHERE user_id = ?"),
    ("SELECT user_id, claude_api_key FROM user_preferences "
     "WHERE claude_api_key IS NOT NULL AND claude_api_key != ''",
     "UPDATE user_preferences SET claude_api_key = ? WHERE user_id = ?"),
    ("SELECT user_id, gemini_api_key FROM user_preferences "
     "WHERE gemini_api_key IS NOT NULL AND gemini_api_key != ''",
     "UPDATE user_preferences SET gemini_api_key = ? WHERE user_id = ?"),
)


def _derive_key(material: str) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=_HKDF_SALT,
                info=b"commitmaster at-rest secrets").derive(material.encode("utf-8"))


def _read_or_create_key_file(path: str) -> bytes:
    """Return the 32-byte key in ``path``, creating it atomically if it does not exist."""
    if os.path.exists(path):
        with open(path, "rb") as handle:
            raw = base64.urlsafe_b64decode(handle.read().strip())
        if len(raw) != 32:
            raise ValueError(f"Encryption key file {os.path.basename(path)} is not a 32-byte key.")
        return raw
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    key = secrets.token_bytes(32)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:            # another process won the race: use its key
        return _read_or_create_key_file(path)
    with os.fdopen(fd, "wb") as handle:
        handle.write(base64.urlsafe_b64encode(key))
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    log.debug("Created a new at-rest encryption key file (%s).", os.path.basename(path))
    return key


class SecretBox:
    """Encrypt/decrypt short secrets. ``legacy_material`` reads old ``enc:`` values."""

    def __init__(self, key: bytes, legacy_material: Optional[str] = None) -> None:
        if len(key) != 32:
            raise ValueError("AES-256-GCM needs a 32-byte key.")
        self._aead = AESGCM(key)
        self._legacy_key = (hashlib.sha256(legacy_material.encode("utf-8")).digest()
                            if legacy_material else None)

    @classmethod
    def from_env_or_file(cls, env_var: str, key_path: str,
                         legacy_material: Optional[str] = None) -> "SecretBox":
        material = (os.getenv(env_var) or "").strip()
        key = _derive_key(material) if material else _read_or_create_key_file(key_path)
        return cls(key, legacy_material)

    @staticmethod
    def is_current(value: str) -> bool:
        return bool(value) and value.startswith(PREFIX)

    def encrypt(self, plaintext: str) -> str:
        if not plaintext:
            return plaintext
        if plaintext.startswith(PREFIX):
            return plaintext
        if plaintext.startswith(LEGACY_PREFIX):
            plaintext = self._legacy_decrypt(plaintext)
            if not plaintext:
                return ""
        nonce = secrets.token_bytes(_NONCE_BYTES)
        sealed = self._aead.encrypt(nonce, plaintext.encode("utf-8"), None)
        return PREFIX + base64.urlsafe_b64encode(nonce + sealed).decode("ascii")

    def decrypt(self, value: str) -> str:
        if not value:
            return value
        if value.startswith(PREFIX):
            try:
                blob = base64.urlsafe_b64decode(value[len(PREFIX):].encode("ascii"))
                nonce, sealed = blob[:_NONCE_BYTES], blob[_NONCE_BYTES:]
                return self._aead.decrypt(nonce, sealed, None).decode("utf-8")
            except (InvalidTag, ValueError, UnicodeDecodeError):
                log.warning("A stored secret failed authentication and was ignored "
                            "(wrong key or tampered value). Re-enter it to fix this.")
                return ""
        if value.startswith(LEGACY_PREFIX):
            return self._legacy_decrypt(value)
        return value                    # legacy plaintext

    def migrate(self, value: str) -> Optional[str]:
        """Return the re-encrypted value for a legacy/plaintext value, or None if no change."""
        if not value or value.startswith(PREFIX):
            return None
        if "..." in value or value == "***":     # masked display values are never secrets
            return None
        return self.encrypt(value)

    def _legacy_decrypt(self, value: str) -> str:
        if not self._legacy_key:
            return ""
        try:
            data = base64.b64decode(value[len(LEGACY_PREFIX):].encode("ascii"))
            key = self._legacy_key
            return bytes(b ^ key[i % len(key)] for i, b in enumerate(data)).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            log.warning("A legacy stored secret could not be read and was ignored.")
            return ""
