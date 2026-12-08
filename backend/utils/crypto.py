"""Encrypts third-party API tokens (Deriv, cTrader) before they are stored."""
import base64
import hashlib
import os
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken

_PREFIX = "enc:v1:"


@lru_cache(maxsize=1)
def _fernet() -> Fernet:
    # Preferred: set TOKEN_ENCRYPTION_KEY (a Fernet key) so rotating SECRET_KEY
    # doesn't make stored tokens unreadable. Fallback: derive from SECRET_KEY.
    key = os.getenv("TOKEN_ENCRYPTION_KEY", "").strip()
    if not key:
        secret = os.getenv("SECRET_KEY", "").strip()
        if not secret:
            raise RuntimeError("SECRET_KEY (or TOKEN_ENCRYPTION_KEY) must be set")
        digest = hashlib.sha256(("voyager-token-encryption:" + secret).encode()).digest()
        key = base64.urlsafe_b64encode(digest).decode()
    return Fernet(key)


def encrypt_secret(plain):
    if not plain:
        return plain
    return _PREFIX + _fernet().encrypt(plain.encode()).decode()


def decrypt_secret(stored):
    if not stored or not stored.startswith(_PREFIX):
        return stored  # empty, or a legacy plaintext value
    try:
        return _fernet().decrypt(stored[len(_PREFIX):].encode()).decode()
    except InvalidToken:
        raise ValueError("Stored token could not be decrypted (encryption key changed?)")