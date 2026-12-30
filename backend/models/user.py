from sqlalchemy import Column, String, DateTime, Boolean, Float, Integer
from sqlalchemy.orm import declarative_base
from datetime import datetime

Base = declarative_base()

class User(Base):

    __tablename__ = "users"

    id = Column(String, primary_key=True)
    email = Column(String, unique=True)
    password_hash = Column(String)
    is_premium = Column(Boolean, default=False)
    created_at = Column(DateTime, default=datetime.utcnow)

    subscription_type        = Column(String, default="free")

    premium_until            = Column(DateTime, nullable=True)   # monthly access runs until this moment
    total_paid                = Column(Float, default=0)
    ls_subscription_id        = Column(String, nullable=True)
    ls_customer_id             = Column(String, nullable=True)
    payment_provider           = Column(String, nullable=True)
    external_subscription_id   = Column(String, nullable=True)
    external_customer_id       = Column(String, nullable=True)

    # ── Added for account security ──
    # Paystack's email_token — needed to cancel a subscription via their API
    external_subscription_token = Column(String, nullable=True)
    # True once a trusted provider (Google) has proven the user owns the email
    email_verified      = Column(Boolean, default=False)
    # False for Google-only accounts (their stored password hash is random / unusable)
    has_usable_password = Column(Boolean, default=True)
    # Bumped on password change / takeover cleanup — invalidates every older JWT
    token_version       = Column(Integer, default=0)