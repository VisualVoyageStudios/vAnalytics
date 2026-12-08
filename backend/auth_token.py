import os
import uuid
from datetime import datetime, timedelta, timezone

from jose import jwt

# The signing key must come from the environment. There is deliberately no
# fallback value: a key that lives in the repo lets anyone forge a login token.
_INSECURE_DEFAULTS = {"voyager-analytics", "changeme", "secret"}

SECRET_KEY = os.getenv("SECRET_KEY", "").strip()
if not SECRET_KEY or SECRET_KEY.lower() in _INSECURE_DEFAULTS:
    raise RuntimeError(
        "SECRET_KEY is not set (or is a known default). Set a long random value, e.g. "
        "python -c \"import secrets; print(secrets.token_urlsafe(48))\""
    )
if len(SECRET_KEY) < 32:
    print("WARNING: SECRET_KEY is shorter than 32 characters - use a longer random value.", flush=True)

ALGORITHM = "HS256"

ACCESS_TOKEN_EXPIRE_MINUTES = 10080  # 7 days
STATE_TOKEN_EXPIRE_MINUTES = 10      # OAuth round-trips only need a few minutes


def create_access_token(data: dict):
    to_encode = data.copy()
    # Access tokens never carry a "purpose" claim - that marks state tokens (below),
    # and get_current_user rejects anything that has one.
    to_encode.pop("purpose", None)
    to_encode["exp"] = datetime.now(timezone.utc) + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


def create_state_token(purpose: str, extra: dict = None) -> str:
    """Short-lived signed token for the OAuth `state` parameter.

    `purpose` ("google", "ctrader", ...) is baked in so a state token minted for one
    flow can't be replayed in another, and can't be used as a login token."""
    payload = dict(extra or {})
    payload["purpose"] = purpose
    payload["nonce"] = uuid.uuid4().hex
    payload["exp"] = datetime.now(timezone.utc) + timedelta(minutes=STATE_TOKEN_EXPIRE_MINUTES)
    return jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)


def decode_state_token(token: str, purpose: str) -> dict:
    """Return the state payload, or raise if it is invalid, expired or for another flow."""
    payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    if payload.get("purpose") != purpose:
        raise ValueError("State token was issued for a different purpose")
    return payload
