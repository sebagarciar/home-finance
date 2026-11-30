"""bank sync connections

Revision ID: f2a3b4c5d6e7
Revises: e1f2a3b4c5d6
Create Date: 2026-11-29 00:00:00.000000

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "f2a3b4c5d6e7"
down_revision: str | None = "e1f2a3b4c5d6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "bank_connections",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("institution", sa.String(length=120), nullable=False),
        sa.Column("country", sa.String(length=2), nullable=False),
        sa.Column("status", sa.String(length=10), nullable=False),
        sa.Column("provider_state", sa.JSON()),
        sa.Column("valid_until", sa.DateTime(timezone=True)),
        sa.Column("link_state", sa.String(length=64), unique=True),
        sa.Column("link_state_expires_at", sa.DateTime(timezone=True)),
        sa.Column("last_run_at", sa.DateTime(timezone=True)),
        sa.Column("last_ok", sa.Boolean()),
        sa.Column("last_success_at", sa.DateTime(timezone=True)),
        sa.Column("last_error", sa.String(length=512)),
        sa.Column("retry_after", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
    )
    op.create_table(
        "bank_connection_accounts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("connection_id", sa.Integer(),
                  sa.ForeignKey("bank_connections.id", ondelete="CASCADE"), nullable=False),
        sa.Column("remote_id", sa.String(length=128), nullable=False),
        sa.Column("remote_name", sa.String(length=160), nullable=False, server_default=""),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("iban_masked", sa.String(length=16)),
        sa.Column("account_id", sa.Integer(),
                  sa.ForeignKey("accounts.id", ondelete="SET NULL")),
        sa.Column("sync_from", sa.Date()),
        sa.Column("balance_amount", sa.Numeric(18, 4)),
        sa.Column("balance_currency", sa.String(length=3)),
        sa.Column("balance_as_of", sa.Date()),
        sa.Column("balance_type", sa.String(length=8)),
        sa.Column("balance_fetched_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_bank_conn_accounts_conn", "bank_connection_accounts", ["connection_id"])


def downgrade() -> None:
    op.drop_index("ix_bank_conn_accounts_conn", table_name="bank_connection_accounts")
    op.drop_table("bank_connection_accounts")
    op.drop_table("bank_connections")
