from sqlalchemy import Column, String, Integer, DateTime, Text
from datetime import datetime
from models.user import Base


class Payment(Base):
    """One row per payment received by hand (bank transfer or crypto), or per complimentary grant.
    A customer's access is derived from these rows (see recompute_entitlement in app.py)."""
    __tablename__ = "payments"

    id             = Column(String, primary_key=True)
    invoice_number = Column(String, unique=True, nullable=True, index=True)   # none for complimentary grants
    user_id        = Column(String, nullable=False, index=True)
    customer_email = Column(String, nullable=False)

    plan           = Column(String, nullable=False)      # monthly | lifetime
    method         = Column(String, nullable=False)      # eft | crypto | grant
    status         = Column(String, nullable=False, default="confirmed")   # confirmed | void

    amount_cents   = Column(Integer, nullable=False)     # money in whole cents — no float rounding in the ledger
    currency       = Column(String, nullable=False)      # ZAR | USD

    reference      = Column(String, nullable=True)       # bank reference as it appeared on the statement
    crypto_coin    = Column(String, nullable=True)
    crypto_txid    = Column(String, nullable=True, index=True)

    paid_at        = Column(DateTime, nullable=False)    # when the money arrived
    period_start   = Column(DateTime, nullable=True)     # monthly only: the 30 days this payment covers
    period_end     = Column(DateTime, nullable=True)

    notes          = Column(Text, nullable=True)
    recorded_by    = Column(String, nullable=True)
    created_at     = Column(DateTime, default=datetime.utcnow)

    void_reason    = Column(Text, nullable=True)
    voided_at      = Column(DateTime, nullable=True)
    voided_by      = Column(String, nullable=True)