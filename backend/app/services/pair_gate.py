from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from typing import Any

# Unambiguous Crockford-like 32-char alphabet (no 0/O/1/I): 8 chars = 40 bits entropy.
_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
PAIR_TTL_SEC = 180
PAIR_MAX_ATTEMPTS = 5


def _normalize(raw: str) -> str:
    return "".join(ch for ch in (raw or "").upper() if ch.isalnum())


def _digest(code_norm: str) -> str:
    return hashlib.sha256(code_norm.encode("ascii")).hexdigest()


class DevicePairGate:
    """Ephemeral one-time device pairing gate (3-minute TTL, single-use, 5-attempt lockout)."""

    def __init__(self) -> None:
        self._hash: str = ""
        self._expires_at: float = 0.0
        self._attempts: int = 0

    def _clear_if_expired(self) -> None:
        if self._hash and time.monotonic() >= self._expires_at:
            self.cancel()

    def status(self) -> dict[str, Any]:
        self._clear_if_expired()
        if not self._hash:
            return {"active": False, "expires_in_sec": 0}
        rem = max(0, int(self._expires_at - time.monotonic()))
        return {"active": True, "expires_in_sec": rem}

    def issue(self) -> dict[str, Any]:
        raw = "".join(secrets.choice(_ALPHABET) for _ in range(8))
        formatted = f"{raw[:4]}-{raw[4:]}"
        self._hash = _digest(raw)
        self._expires_at = time.monotonic() + PAIR_TTL_SEC
        self._attempts = 0
        return {"active": True, "code": formatted, "expires_in_sec": PAIR_TTL_SEC}

    def cancel(self) -> dict[str, Any]:
        self._hash = ""
        self._expires_at = 0.0
        self._attempts = 0
        return {"active": False, "expires_in_sec": 0}

    def claim(self, raw_code: str) -> bool:
        self._clear_if_expired()
        if not self._hash:
            return False
        norm = _normalize(raw_code)
        if len(norm) == 8 and norm.isascii() and hmac.compare_digest(_digest(norm), self._hash):
            self.cancel()
            return True
        self._attempts += 1
        if self._attempts >= PAIR_MAX_ATTEMPTS:
            self.cancel()
        return False
