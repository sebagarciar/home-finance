"""Bank sync (PSD2 aggregator). Off unless configured: every endpoint except
`/status` returns 503, so the app behaves exactly as before without it."""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import get_session
from ..models import Account, BankConnection, BankConnectionAccount
from ..services.bank_sync import (
    BankSyncError,
    BankSyncProvider,
    get_bank_sync_provider,
    is_configured,
)
from ..services.bank_sync.link import (
    LinkError,
    complete_connection,
    remove_connection,
    start_connection,
)
from ..services.bank_sync.sync import run_bank_sync
from ..services.slots import parse_times

router = APIRouter(prefix="/bank-sync", tags=["bank-sync"])

SUPPORTED_INSTITUTIONS = ["Banco Santander", "Revolut"]


def _provider() -> BankSyncProvider:
    if not is_configured():
        raise HTTPException(503, "Bank sync is not configured (set BANK_SYNC_PROVIDER and keys)")
    return get_bank_sync_provider()


class ConnectIn(BaseModel):
    institution: str
    country: str = Field(default="ES", min_length=2, max_length=2)


class CallbackIn(BaseModel):
    url: str


class MapIn(BaseModel):
    account_id: int | None = None
    sync_from: date | None = None


class SyncIn(BaseModel):
    connection_id: int | None = None


def _serialize_account(ra: BankConnectionAccount, accounts: dict[int, Account]) -> dict:
    app = accounts.get(ra.account_id) if ra.account_id else None
    suggestion = None
    if (
        app is not None
        and ra.balance_amount is not None
        and ra.balance_currency == app.native_currency
        and ra.balance_amount != app.current_balance
    ):
        suggestion = {
            "amount": ra.balance_amount, "currency": ra.balance_currency,
            "as_of": ra.balance_as_of, "type": ra.balance_type,
            "current_balance": app.current_balance,
        }
    return {
        "id": ra.id, "remote_name": ra.remote_name, "currency": ra.currency,
        "iban_masked": ra.iban_masked, "account_id": ra.account_id,
        "account_name": app.name if app else None, "sync_from": ra.sync_from,
        "balance_suggestion": suggestion,
    }


def _serialize(conn: BankConnection, accounts: dict[int, Account]) -> dict:
    return {
        "id": conn.id, "institution": conn.institution, "country": conn.country,
        "status": conn.status, "valid_until": conn.valid_until,
        "last_run_at": conn.last_run_at, "last_ok": conn.last_ok,
        "last_success_at": conn.last_success_at, "last_error": conn.last_error,
        "retry_after": conn.retry_after,
        "accounts": [_serialize_account(a, accounts) for a in conn.accounts],
    }


def _load(db: Session) -> list[dict]:
    accounts = {a.id: a for a in db.execute(select(Account)).scalars()}
    conns = db.execute(
        select(BankConnection).where(BankConnection.status != "pending").order_by(BankConnection.id)
    ).scalars().all()
    return [_serialize(c, accounts) for c in conns]


@router.get("/status")
def status(db: Session = Depends(get_session)):
    configured = is_configured()
    s = get_settings()
    return {
        "configured": configured,
        "institutions": SUPPORTED_INSTITUTIONS,
        "times": [t.strftime("%H:%M") for t in parse_times(s.bank_sync_times)],
        "connections": _load(db) if configured else [],
    }


@router.post("/connections", status_code=201)
def connect(payload: ConnectIn, db: Session = Depends(get_session)):
    """Start linking a bank. Returns the bank's URL; after the SCA the user pastes
    the landing URL into `POST /bank-sync/callback`."""
    provider = _provider()
    try:
        conn, url = start_connection(
            db, provider, payload.institution, payload.country.upper(),
            get_settings().enablebanking_redirect_url,
        )
    except BankSyncError as exc:
        raise HTTPException(502, str(exc)) from exc
    return {"id": conn.id, "url": url}


@router.post("/callback")
def callback(payload: CallbackIn, db: Session = Depends(get_session)):
    provider = _provider()
    try:
        conn = complete_connection(db, provider, payload.url)
    except LinkError as exc:
        raise HTTPException(400, str(exc)) from exc
    except BankSyncError as exc:
        raise HTTPException(502, str(exc)) from exc
    accounts = {a.id: a for a in db.execute(select(Account)).scalars()}
    return _serialize(conn, accounts)


@router.put("/connections/{conn_id}/accounts/{remote_id}")
def map_account(conn_id: int, remote_id: int, payload: MapIn, db: Session = Depends(get_session)):
    """Map a bank account to an app account (many remote accounts may share one)."""
    ra = db.get(BankConnectionAccount, remote_id)
    if ra is None or ra.connection_id != conn_id:
        raise HTTPException(404, "bank account not found")
    if payload.account_id is not None and db.get(Account, payload.account_id) is None:
        raise HTTPException(404, "account not found")
    ra.account_id = payload.account_id
    ra.sync_from = payload.sync_from
    db.commit()
    return {"ok": True}


@router.post("/sync")
def sync_now(payload: SyncIn | None = None, db: Session = Depends(get_session)):
    provider = _provider()
    ids = [payload.connection_id] if payload and payload.connection_id else None
    results = run_bank_sync(db, provider, connection_ids=ids, force=True)
    return {
        "results": [r.__dict__ for r in results],
        "connections": _load(db),
    }


@router.delete("/connections/{conn_id}", status_code=204)
def disconnect(conn_id: int, db: Session = Depends(get_session)):
    conn = db.get(BankConnection, conn_id)
    if conn is None:
        raise HTTPException(404, "connection not found")
    try:
        provider = _provider()
    except HTTPException:
        db.delete(conn)  # unconfigured: just forget it
        db.commit()
        return
    remove_connection(db, provider, conn)

