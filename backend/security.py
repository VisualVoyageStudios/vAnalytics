import bcrypt

# bcrypt only looks at the first 72 bytes (and newer versions raise on longer input)
MAX_PASSWORD_BYTES = 72

_DUMMY_HASH = bcrypt.hashpw(b"voyager-dummy", bcrypt.gensalt()).decode("utf-8")


def hash_password(password: str) -> str:
    raw = password.encode("utf-8")
    if len(raw) > MAX_PASSWORD_BYTES:
        raise ValueError("Password is too long (max 72 bytes)")
    return bcrypt.hashpw(raw, bcrypt.gensalt()).decode("utf-8")


def verify_password(plain_password: str, hashed_password: str) -> bool:
    try:
        raw = plain_password.encode("utf-8")
        if len(raw) > MAX_PASSWORD_BYTES:
            return False
        return bcrypt.checkpw(raw, hashed_password.encode("utf-8"))
    except (ValueError, TypeError, AttributeError):
        return False


def burn_password_check() -> None:
    """Run a dummy hash check so 'unknown email' takes as long as 'wrong password'."""
    verify_password("voyager-wrong", _DUMMY_HASH)
