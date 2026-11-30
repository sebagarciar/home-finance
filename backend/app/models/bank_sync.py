from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import JSON, Date, DateTime, ForeignKey, Integer, Numeric, String, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..db import Base


class BankConnection(Base):
    """One consent with one bank through one provider. Swappable: everything the
    provider needs is in the opaque `provider_state` JSON."""

    __tablename__ = "bank_connections"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    institution: Mapped[str] = mapped_column(String(120), nullable=False)
    country: Mapped[str] = mapped_column(String(2), nullable=False)
    # pending | active | expired | revoked | error
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="pending")
    provider_state: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    valid_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Single-use link `state` (CSRF) with a short TTL, only while pending.
    link_state: Mapped[str | None] = mapped_column(String(64), unique=True)
    link_state_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_ok: Mapped[bool | None] = mapped_column()
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(String(512))
    # Set after a rate limit: skip this connection until then.
    retry_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    accounts: Mapped[list[BankConnectionAccount]] = relationship(
        back_populates="connection", cascade="all, delete-orphan"
    )


class BankConnectionAccount(Base):
    """A remote (bank-side) account, mapped to at most one app `Account`.
    Many remote accounts can map to one app account (Revolut's currency pockets)."""

    __tablename__ = "bank_connection_accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    connection_id: Mapped[int] = mapped_column(
        ForeignKey("bank_connections.id", ondelete="CASCADE"), nullable=False
    )
    remote_id: Mapped[str] = mapped_column(String(128), nullable=False)
    remote_name: Mapped[str] = mapped_column(String(160), nullable=False, default="")
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    iban_masked: Mapped[str | None] = mapped_column(String(16))
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("accounts.id", ondelete="SET NULL")
    )
    # Never import rows dated on/before this (the statement watermark).
    sync_from: Mapped[date | None] = mapped_column(Date)
    # Latest bank-reported balance, shown as a one-click suggestion. Never auto-applied.
    balance_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    balance_currency: Mapped[str | None] = mapped_column(String(3))
    balance_as_of: Mapped[date | None] = mapped_column(Date)
    balance_type: Mapped[str | None] = mapped_column(String(8))
    balance_fetched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    connection: Mapped[BankConnection] = relationship(back_populates="accounts")
