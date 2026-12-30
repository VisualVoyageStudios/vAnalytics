from sqlalchemy import Column, String, DateTime
from datetime import datetime
from models.user import Base


class ProcessedWebhook(Base):
    """One row per payment-provider event we've already handled.
    The primary key makes a replayed webhook fail with IntegrityError."""

    __tablename__ = "processed_webhooks"

    id         = Column(String, primary_key=True)
    created_at = Column(DateTime, default=datetime.utcnow)