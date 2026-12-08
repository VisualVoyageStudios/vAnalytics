from fastapi import Depends
from fastapi import HTTPException
from fastapi.security import HTTPBearer
from fastapi.security import HTTPAuthorizationCredentials

from jose import jwt
from jose.exceptions import JWTError
from sqlalchemy.orm import Session

from auth_token import SECRET_KEY
from auth_token import ALGORITHM
from database import get_db
from models.user import User

security = HTTPBearer()


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=401,
        detail="Invalid token",
        headers={"WWW-Authenticate": "Bearer"},
    )


def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: Session = Depends(get_db),
):
    """Validate the bearer token AND check it against the database.

    A valid signature alone isn't enough: the user must still exist, and the
    token's `tv` (token version) must match the user's current token_version, so
    changing a password or deleting an account really does end old sessions.

    The subscription tier is read from the database on every request rather than
    from the token, so it can never be stale (or forged into the token)."""
    try:
        payload = jwt.decode(credentials.credentials, SECRET_KEY, algorithms=[ALGORITHM])
    except JWTError:
        raise _unauthorized()

    # OAuth state tokens are signed with the same key - never accept one as a login
    if "purpose" in payload:
        raise _unauthorized()

    user_id = payload.get("user_id")
    if not user_id:
        raise _unauthorized()

    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise _unauthorized()

    try:
        token_version = int(payload.get("tv", 0))
    except (TypeError, ValueError):
        raise _unauthorized()
    if token_version != (user.token_version or 0):
        raise _unauthorized()

    return {
        "user_id":           user.id,
        "email":             user.email,
        "subscription_type": user.subscription_type or "free",
        "is_premium":        bool(user.is_premium),
    }
