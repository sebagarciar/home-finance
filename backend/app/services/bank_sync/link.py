"""Link flow: start a consent, then complete it from the pasted landing URL.

Production redirect URLs must be HTTPS and the app is a local http one, so v1 is
paste-back: the user does the bank's SCA, lands on a (dead) HTTPS page, and
pastes that URL into the app. Used about twice a year per bank.
"""
from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qsl, urlparse

from sqlalchemy import select
from sqlalchemy.orm import Session

from ...models import BankConnection, BankConnectionAccount
from .errors import BankSyncError
from .provider import BankSyncProvider

LINK_TTL = timedelta(minutes=15)
CONSENT_DAYS = 180  # providers/banks may shorten it; we record what we actually get


class LinkError(Exception):
    """The pasted URL is unusable (bad/reused/expired state, no code)."""


def _aware(dt: datetime | None) -> datetime | None:
    return dt.replace(tzinfo=UTC) if dt is not None and dt.tzinfo is None else dt


def start_connection(
    db: Session, provider: BankSyncProvider, institution: str, country: str, redirect_url: str,
    now: datetime | None = None,
) -> tuple[BankConnection, str]:
    now = now or datetime.now(UTC)
    # Drop abandoned attempts so pending rows don't pile up.
    for stale in db.execute(
        select(BankConnection).where(
            BankConnection.status == "pending",
            BankConnection.institution == institution,
        )
    ).scalars():
        db.delete(stale)
    state = secrets.token_hex(16)
    start = provider.start_link(
        institution, country, redirect_url, state, now + timedelta(days=CONSENT_DAYS)
    )
    conn = BankConnection(
        provider=provider.name, institution=institution, country=country, status="pending",
        link_state=state, link_state_expires_at=now + LINK_TTL,
    )
    db.add(conn)
    db.commit()
    return conn, start.url


def _carry_over(old: BankConnection, new: BankConnection) -> None:
    """A reconnect keeps account mappings and watermarks (matched by IBAN tail + currency)."""
    for na in new.accounts:
        for oa in old.accounts:
            if oa.currency == na.currency and oa.iban_masked == na.iban_masked:
                na.account_id = oa.account_id
                na.sync_from = oa.sync_from
                break
    new.last_success_at = old.last_success_at


def complete_connection(
    db: Session, provider: BankSyncProvider, landing_url: str, now: datetime | None = None,
) -> BankConnection:
    now = now or datetime.now(UTC)
    params = dict(parse_qsl(urlparse(landing_url.strip()).query))
    state = params.get("state")
    if not state or "code" not in params:
        raise LinkError("That URL has no state/code. Paste the full address from the browser.")
    conn = db.execute(
        select(BankConnection).where(BankConnection.link_state == state)
    ).scalar_one_or_none()
    if conn is None or conn.status != "pending":
        raise LinkError("Unknown or already used link. Start the connection again.")
    expires = _aware(conn.link_state_expires_at)
    if expires is None or expires < now:
        raise LinkError("This link expired (15 min). Start the connection again.")

    result = provider.complete_link(params)  # may raise BankSyncError
    conn.status = "active"
    conn.link_state = None  # single use
    conn.link_state_expires_at = None
    conn.provider_state = result.provider_state
    conn.valid_until = result.valid_until
    conn.last_error = None
    conn.last_ok = None
    conn.accounts = [
        BankConnectionAccount(
            remote_id=a.remote_id, remote_name=a.name, currency=a.currency,
            iban_masked=a.iban_masked,
        )
        for a in result.accounts
    ]
    # One session per user per bank (Redsys): the new consent replaces the old one.
    for old in db.execute(
        select(BankConnection).where(
            BankConnection.id != conn.id,
            BankConnection.provider == conn.provider,
            BankConnection.institution == conn.institution,
            BankConnection.status != "pending",
        )
    ).scalars():
        _carry_over(old, conn)
        try:
            provider.revoke(old.provider_state or {})
        except BankSyncError:
            pass  # it's being replaced anyway
        db.delete(old)
    db.commit()
    return conn


def remove_connection(db: Session, provider: BankSyncProvider, conn: BankConnection) -> None:
    try:
        provider.revoke(conn.provider_state or {})
    except BankSyncError:
        pass
    db.delete(conn)
    db.commit()
