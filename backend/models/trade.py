from sqlalchemy import Column
from sqlalchemy import String
from sqlalchemy import Float
from sqlalchemy import DateTime
from sqlalchemy import UniqueConstraint

from datetime import datetime

from models.user import Base


class Trade(Base):

    __tablename__ = "trades"

    # MT5 ticket numbers are only unique per broker account, not across all users,
    # so uniqueness is (account, ticket). A global unique ticket made the second
    # user to import a colliding ticket silently lose that trade.
    # (Manual trades have no ticket; NULLs never collide.)
    __table_args__ = (
        UniqueConstraint("account_id", "ticket", name="uq_trades_account_ticket"),
    )

    id = Column(
        String,
        primary_key=True
    )

    account_id = Column(
        String,
        nullable=False
    )

    symbol = Column(
        String,
        nullable=False
    )

    order_type = Column(
        String,
        nullable=False
    )

    lot_size = Column(
        Float,
        nullable=False
    )

    open_price = Column(
        Float,
        nullable=False
    )

    close_price = Column(
        Float,
        nullable=False
    )

    profit = Column(
        Float,
        nullable=False
    )

    stop_loss = Column(
        Float,
        nullable=True
    )

    take_profit = Column(
        Float,
        nullable=True
    )

    created_at = Column(
        DateTime,
        default=datetime.utcnow
    )

    ticket = Column(
        String,
        nullable=True
    )
