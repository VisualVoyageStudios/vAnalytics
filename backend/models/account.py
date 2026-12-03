from sqlalchemy import Column
from sqlalchemy import String
from sqlalchemy import DateTime

from datetime import datetime

from models.user import Base

class Account(Base):

    __tablename__ = "accounts"

    id = Column(
        String,
        primary_key=True
    )

    user_id = Column(
        String,
        nullable=False
    )

    broker = Column(
        String,
        nullable=False
    )

    account_number = Column(
        String,
        nullable=False
    )

    server = Column(
        String,
        nullable=False
    )

    investor_password = Column(
        String,
        nullable=False
    )

    status = Column(
        String,
        default="connected"
    )

    last_sync = Column(
        DateTime,
        nullable=True
    )

    created_at = Column(
        DateTime,
        default=datetime.utcnow
    )


     # ── Multi-platform support ──────────────────────
    platform  = Column(String, default="mt5")   # mt5, mt4, ctrader, deriv
    api_token = Column(String, nullable=True)   # Deriv token / cTrader access token (stored encrypted)

    # The broker's own login number for this account (MT5 "login"). The Sync Agent sends
    # it so each import lands in the right Voyager account instead of "the first one".
    external_id = Column(String, nullable=True)
