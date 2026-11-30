"""run_bank_sync: fetch booked rows from each mapped remote account and feed the
normal import pipeline (`preview_import` / `commit_import(source="bank_sync")`).

Shared by `POST /bank-sync/sync` and the scheduler. One connection failing never
blocks another. Existing statement/CSV/email import code paths are untouched.
"""
from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ...config import get_settings
from ...models import Account, BankConnection, BankConnectionAccount, Transaction
from ..importers.service import commit_import, compute_content_hash, preview_import
from .enablebanking import default_fetch_window
from .errors import (
    BankSyncError,
    ConsentExpired,
    ProviderConfigError,
    ProviderUnavailable,
    RateLimited,
)
from .provider import BankSyncProvider, PsuContext

logger = logging.getLogger(__name__)

EMAIL_AMOUNT_WINDOW_DAYS = 3
EMAIL_MERCHANT_WINDOW_DAYS = 5


@dataclass
class ConnectionResult:
    connection_id: int
    institution: str
    ok: bool
    imported: int = 0
    skipped: int = 0
    archived_email: int = 0
    error: str | None = None


def _aware(dt: datetime | None) -> datetime | None:
    return dt.replace(tzinfo=UTC) if dt is not None and dt.tzinfo is None else dt


def apply_date_rules(rows: list) -> list:
    """BANK_SYNC_FIRST_OF_MONTH: pin matching rows to the 1st of their month."""
    needles = [n.strip().lower() for n in get_settings().bank_sync_first_of_month.split(",") if n.strip()]
    if not needles:
        return rows
    for r in rows:
        if any(n in r.raw_description.lower() for n in needles):
            r.date = r.date.replace(day=1)
    return rows


def statement_watermark(db: Session, account_id: int) -> date | None:
    """Latest live statement row: a statement upload is the source of truth up to there."""
    return db.execute(
        select(func.max(Transaction.date)).where(
            Transaction.account_id == account_id,
            Transaction.source == "statement",
            Transaction.archived.is_(False),
        )
    ).scalar_one_or_none()


def supersede_email_rows(db: Session, account_id: int, previews: list, dates: tuple[date, date]):
    """Archive provisional email rows that the bank's final rows replace.

    Email rows identical to a bank row (same hash) were never re-imported and stay.
    Others are superseded when a bank row has the same amount within 3 days, or the
    same merchant within 5 days (card authorisations differ from final amounts).
    Email rows with no counterpart stay live: they may still be pending.
    Balance is not touched: email imports already added these movements to it.
    """
    lo, hi = dates[0] - timedelta(days=EMAIL_MERCHANT_WINDOW_DAYS), dates[1] + timedelta(
        days=EMAIL_MERCHANT_WINDOW_DAYS
    )
    email_rows = db.execute(
        select(Transaction).where(
            Transaction.account_id == account_id,
            Transaction.source == "email",
            Transaction.archived.is_(False),
            Transaction.date >= lo,
            Transaction.date <= hi,
        )
    ).scalars().all()
    if not email_rows:
        return 0
    # A bank row whose content hash equals an email row's was skipped as a duplicate of
    # it, so that email row IS the row: archiving it would make the transaction vanish.
    bank_hashes = {p.dedup_hash for p in previews} | {
        compute_content_hash(account_id, p.parsed, p.normalized) for p in previews
    }
    by_amount: dict = defaultdict(list)
    by_day: dict = defaultdict(list)
    for p in previews:
        by_amount[p.parsed.amount].append(p.parsed)
        by_day[p.parsed.date].append(p.parsed.raw_description.lower())
    archived = 0
    for t in email_rows:
        if t.dedup_hash in bank_hashes:
            continue
        amount_match = any(
            abs((x.date - t.date).days) <= EMAIL_AMOUNT_WINDOW_DAYS for x in by_amount.get(t.amount, [])
        )
        key = t.raw_description.lower()[:10]
        merchant_match = bool(key.strip()) and any(
            key in d
            for off in range(-EMAIL_MERCHANT_WINDOW_DAYS, EMAIL_MERCHANT_WINDOW_DAYS + 1)
            for d in by_day.get(t.date + timedelta(days=off), [])
        )
        if amount_match or merchant_match:
            t.archived = True
            archived += 1
    return archived


def _sync_remote_account(
    db: Session, provider: BankSyncProvider, conn: BankConnection,
    ra: BankConnectionAccount, today: date, psu: PsuContext | None,
) -> tuple[int, int, int]:
    assert ra.account_id is not None
    last = _aware(conn.last_success_at)
    start, end = default_fetch_window(last.date() if last else None, today)
    floor = ra.sync_from
    wm = statement_watermark(db, ra.account_id)
    if wm is not None and (floor is None or wm > floor):
        floor = wm
    if floor is not None and floor + timedelta(days=1) > start:
        start = floor + timedelta(days=1)
    rows = []
    if start <= end:
        rows = provider.fetch_transactions(conn.provider_state or {}, ra.remote_id, start, end, psu)
        rows = apply_date_rules(rows)
        rows = [r for r in rows if floor is None or r.date > floor]

    previews = preview_import(db, ra.account_id, rows)
    batch = [p for p in previews if not p.in_db]
    # `force` keeps genuine same-day repeats that carry no id; DB duplicates are excluded above.
    result = commit_import(db, ra.account_id, batch, source="bank_sync", force=True)
    archived = 0
    if rows:
        archived = supersede_email_rows(
            db, ra.account_id, previews, (min(r.date for r in rows), max(r.date for r in rows))
        )
        db.commit()

    try:  # the balance suggestion is best-effort: never fail a sync over it
        bal = provider.fetch_balance(conn.provider_state or {}, ra.remote_id)
    except BankSyncError as exc:
        logger.info("balance fetch failed for %s: %s", conn.institution, exc)
        bal = None
    if bal is not None:
        ra.balance_amount, ra.balance_currency = bal.amount, bal.currency
        ra.balance_as_of, ra.balance_type = bal.as_of, bal.balance_type
        ra.balance_fetched_at = datetime.now(UTC)
        db.commit()
    return result.imported, len(previews) - len(batch), archived


def sync_connection(
    db: Session, provider: BankSyncProvider, conn: BankConnection,
    psu: PsuContext | None = None, now: datetime | None = None,
) -> ConnectionResult:
    now = now or datetime.now(UTC)
    res = ConnectionResult(conn.id, conn.institution, ok=False)
    try:
        valid = _aware(conn.valid_until)
        if valid is not None and valid <= now:
            raise ConsentExpired("consent expired")
        known = set(db.execute(select(Account.id)).scalars())
        for ra in conn.accounts:
            if ra.account_id is None or ra.account_id not in known:
                continue  # unmapped remote accounts are ignored
            i, s, a = _sync_remote_account(db, provider, conn, ra, now.date(), psu)
            res.imported += i
            res.skipped += s
            res.archived_email += a
        conn.last_ok, conn.last_error, conn.retry_after = True, None, None
        conn.last_success_at = now
        res.ok = True
    except ConsentExpired as exc:
        db.rollback()
        conn.status, conn.last_ok, conn.last_error = "expired", False, str(exc)[:512]
        res.error = str(exc)
    except RateLimited as exc:
        db.rollback()
        conn.last_ok, conn.last_error = False, str(exc)[:512]
        conn.retry_after = now + exc.retry_after
        res.error = str(exc)
    except ProviderConfigError as exc:
        db.rollback()
        conn.status, conn.last_ok, conn.last_error = "error", False, str(exc)[:512]
        res.error = str(exc)
    except (ProviderUnavailable, BankSyncError) as exc:
        db.rollback()
        conn.last_ok, conn.last_error = False, str(exc)[:512]
        res.error = str(exc)
    except Exception as exc:  # noqa: BLE001 — one bad connection must not stop the others
        logger.exception("bank sync failed for connection %s", conn.id)
        db.rollback()
        conn.last_ok, conn.last_error = False, f"{type(exc).__name__}: {exc}"[:512]
        res.error = conn.last_error
    conn.last_run_at = now
    db.commit()
    return res


def run_bank_sync(
    db: Session, provider: BankSyncProvider, *, connection_ids: list[int] | None = None,
    force: bool = False, psu: PsuContext | None = None, now: datetime | None = None,
) -> list[ConnectionResult]:
    now = now or datetime.now(UTC)
    q = select(BankConnection).where(BankConnection.status == "active")
    if connection_ids is not None:
        q = q.where(BankConnection.id.in_(connection_ids))
    results: list[ConnectionResult] = []
    for conn in db.execute(q.order_by(BankConnection.id)).scalars().all():
        retry = _aware(conn.retry_after)
        if not force and retry is not None and retry > now:
            continue  # rate-limited: wait for the next slot
        results.append(sync_connection(db, provider, conn, psu=psu, now=now))
    return results
