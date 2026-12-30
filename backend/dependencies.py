from fastapi import Depends, HTTPException
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
import jwt
from sqlalchemy.orm import Session

from auth_token import SECRET_KEY, ALGORITHM
from database import get_db
from models.user import User

security = HTTPBearer()


def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: Session = Depends(get_db),
):
    """Validates the JWT *and* that the user still exists and the token hasn't
    been revoked (password change / account takeover cleanup bumps token_version).
    Returns a plain dict so existing `current_user["user_id"]` code keeps working."""
    try:
        payload = jwt.decode(credentials.credentials, SECRET_KEY, algorithms=[ALGORITHM])
    except jwt.PyJWTError:
        raise HTTPException(status_code=401, detail="Invalid token")

    # OAuth state tokens carry `purpose`; real login tokens carry `tv`.
    if payload.get("purpose") or "tv" not in payload or not payload.get("user_id"):
        raise HTTPException(status_code=401, detail="Invalid token")

    user = db.query(User).filter(User.id == payload["user_id"]).first()
    if not user or (user.token_version or 0) != payload["tv"]:
        raise HTTPException(status_code=401, detail="Session expired — please sign in again")

    return {
        "user_id":           user.id,
        "email":             user.email,
        "subscription_type": user.subscription_type or "free",
        "is_premium":        bool(user.is_premium),
    }