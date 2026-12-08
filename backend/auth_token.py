import os
import uuid
from datetime import datetime, timedelta, timezone
from jose import jwt

# ── Secret key ────────────────────────────────────────────────────────
# No default on purpose: a guessable fallback lets anyone who reads the repo
# forge login tokens. The app refuses to start without a strong key.
SECRET_KEY = os.getenv("SECRET_KEY", "").strip()

_INSECURE_VALUES = {"", "voyager-analytics", "changeme", "secret"}
if SECRET_KEY in _INSECURE_VALUES or len(SECRET_KEY) < 32:
    raise RuntimeError(
        "SECRET_KEY is missing or too weak (need 32+ random characters). "
        "Generate one with:  python -c \"import secrets; print(secrets.token_urlsafe(64))\"  "
        "then set it as the SECRET_KEY environment variable on Render."
    )

ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 10080  # 7 days


def create_access_token(data: dict) -> str:
    """Login token. Must include user_id and tv (the user's token_version)."""
    to_encode = data.copy()
    # "purpose" marks OAuth state tokens (below); a login token must never carry it,
    # and get_current_user rejects any token that does.
    to_encode.pop("purpose", None)
    now = datetime.now(timezone.utc)
    to_encode.update({
        "iat": now,
        "exp": now + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES),
    })
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


def create_state_token(purpose: str, extra: dict | None = None, minutes: int = 10) -> str:
    """Short-lived signed token for OAuth `state` (Google, cTrader).
    Carries a `purpose` claim so it can never be used as a login token."""
    payload = {**(extra or {}), "purpose": purpose, "nonce": uuid.uuid4().hex}
    payload["exp"] = datetime.now(timezone.utc) + timedelta(minutes=minutes)
    return jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)


def decode_state_token(token: str, purpose: str) -> dict:
    payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    if payload.get("purpose") != purpose:
        raise ValueError("wrong token purpose")
    return payload
