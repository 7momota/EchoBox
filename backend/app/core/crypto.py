from __future__ import annotations

import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

_V2_PREFIX = "v2:"
_V2_SALT = b"echobox-app-secret-pbkdf2-v2-salt"
_V2_ITERATIONS = 300_000


class CryptoManager:
    """Symmetric Fernet encryption derived from APP_SECRET (PBKDF2 v2 with legacy v1 fallback)."""

    def __init__(self, app_secret: str) -> None:
        secret_bytes = app_secret.encode("utf-8")
        # Legacy v1 key (single SHA-256) retained for decrypting pre-existing rows seamlessly
        v1_digest = hashlib.sha256(secret_bytes).digest()
        self._fernet_v1 = Fernet(base64.urlsafe_b64encode(v1_digest))

        # Strengthened v2 key (PBKDF2-HMAC-SHA256)
        kdf = PBKDF2HMAC(
            algorithm=hashes.SHA256(),
            length=32,
            salt=_V2_SALT,
            iterations=_V2_ITERATIONS,
        )
        v2_key = base64.urlsafe_b64encode(kdf.derive(secret_bytes))
        self._fernet_v2 = Fernet(v2_key)

    def encrypt(self, plaintext: str) -> str:
        token = self._fernet_v2.encrypt(plaintext.encode("utf-8")).decode("utf-8")
        return f"{_V2_PREFIX}{token}"

    def decrypt(self, ciphertext: str) -> str:
        try:
            if ciphertext.startswith(_V2_PREFIX):
                raw = ciphertext[len(_V2_PREFIX) :].encode("utf-8")
                return self._fernet_v2.decrypt(raw).decode("utf-8")
            return self._fernet_v1.decrypt(ciphertext.encode("utf-8")).decode("utf-8")
        except InvalidToken as exc:
            raise ValueError("Failed to decrypt stored secret; check APP_SECRET") from exc


def mask_secret(value: str | None) -> str:
    """Mask sensitive secrets for safe display in API responses."""
    if not value:
        return ""
    stripped = value.strip()
    if len(stripped) <= 6:
        return "*" * len(stripped)
    if len(stripped) <= 12:
        return f"{stripped[:2]}****{stripped[-2:]}"
    return f"{stripped[:4]}****{stripped[-4:]}"
