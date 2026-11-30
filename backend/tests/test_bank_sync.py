"""Sync service (stub provider), link flow, endpoints, scheduler, degradation."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.services.importers.service as svc
from app.config import get_settings
from app.db import Base, get_session
from app.main import app
from app.models import Account, AccountType, BankConnection, BankConnectionAccount, Transaction
from app.models.transactions import TxnType
from app.seeds.defaults import seed
from app.services.bank_sync import scheduler as bank_scheduler
from app.services.bank_sync.errors import ConsentExpired, ProviderUnavailable, RateLimited
from app.services.bank_sync.link import LinkError, complete_connection, start_connection
from app.services.bank_sync.provider import (
    BankSyncProvider,
    LinkResult,
    LinkStart,
    RemoteAccount,
    RemoteBalance,
)
from app.services.bank_sync.sync import run_bank_sync
from app.services.importers.base import ParsedTxn
from app.services.importers.service import commit_import, preview_import

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    monkeypatch.setattr(svc, "to_base", lambda *a, **k: Decimal("1"))
    monkeypatch.setattr(svc, "classify", lambda *a, **k: type("C", (), {"category": "Other"})())


class StubProvider(BankSyncProvider):
    name = "stub"

    def __init__(self) -> None:
        self.rows: dict[str, list[ParsedTxn]] = {}
        self.fail: dict[str, Exception] = {}
        self.balance: RemoteBalance | None = None
        self.calls: list[tuple[str, date, date]] = []
        self.revoked: list[dict[str, Any]] = []
        self.link_accounts = [RemoteAccount("r-eur", "Jane", "EUR", "…7207")]

    def start_link(self, institution, country, redirect_url, state, valid_until):
        return LinkStart(url=f"https://bank/{state}")

    def complete_link(self, params):
        return LinkResult({"session_id": "s2"}, NOW + timedelta(days=180), self.link_accounts)

    def fetch_transactions(self, provider_state, remote_account, date_from, date_to, psu=None):
        self.calls.append((remote_account, date_from, date_to))
        if remote_account in self.fail:
            raise self.fail[remote_account]
        return [r for r in self.rows.get(remote_account, []) if date_from <= r.date <= date_to]

    def fetch_balance(self, provider_state, remote_account):
        return self.balance

    def revoke(self, provider_state):
        self.revoked.append(provider_state)


def _acct(db, name="Santander ES", cur="EUR") -> Account:
    a = Account(name=name, institution=name, country="ES", type=AccountType.checking,
                native_currency=cur, current_balance=Decimal("100"))
    db.add(a)
    db.commit()
    return a


def _conn(db, acct: Account, remote="r-eur", institution="Banco Santander", **kw) -> BankConnection:
    c = BankConnection(provider="stub", institution=institution, country="ES", status="active",
                       provider_state={"session_id": "s1"}, valid_until=NOW + timedelta(days=100),
                       **kw)
    c.accounts = [BankConnectionAccount(remote_id=remote, remote_name="Jane", currency="EUR",
                                        iban_masked="…7207", account_id=acct.id)]
    db.add(c)
    db.commit()
    return c


def _row(d: date, amount: str, desc: str, ext: str | None = None) -> ParsedTxn:
    return ParsedTxn(d, Decimal(amount), "EUR", desc, TxnType.card_payment, external_id=ext)


def _live(db, source=None):
    q = select(Transaction).where(Transaction.archived.is_(False))
    if source:
        q = q.where(Transaction.source == source)
    return db.execute(q).scalars().all()


# --- idempotency / dedup ---------------------------------------------------

def test_rerun_imports_nothing_new_even_if_description_changes(db):
    seed(db)
    a = _acct(db)
    c = _conn(db, a)
    prov = StubProvider()
    prov.rows["r-eur"] = [_row(date(2026, 11, 20), "-9.99", "COMPRA CAFE X", "stub:1")]
    r1 = run_bank_sync(db, prov, now=NOW)[0]
    assert r1.ok and r1.imported == 1
    # the bank rewrites the description and date; the id is the same
    prov.rows["r-eur"] = [_row(date(2026, 11, 21), "-9.99", "COMPRA CAFE X MADRID", "stub:1")]
    r2 = run_bank_sync(db, prov, now=NOW + timedelta(hours=12))[0]
    assert r2.ok and r2.imported == 0
    assert len(_live(db, "bank_sync")) == 1
    assert c.last_success_at is not None


def test_row_imported_by_content_hash_is_not_duplicated_by_id(db):
    seed(db)
    a = _acct(db)
    _conn(db, a)
    legacy = _row(date(2026, 11, 20), "-9.99", "COMPRA CAFE X")  # no id: content hash
    commit_import(db, a.id, preview_import(db, a.id, [legacy]), source="bank_sync")
    prov = StubProvider()
    prov.rows["r-eur"] = [_row(date(2026, 11, 20), "-9.99", "COMPRA CAFE X", "stub:77")]
    assert run_bank_sync(db, prov, now=NOW)[0].imported == 0
    assert len(_live(db, "bank_sync")) == 1


def test_archived_row_is_never_reimported(db):
    seed(db)
    a = _acct(db)
    _conn(db, a)
    prov = StubProvider()
    prov.rows["r-eur"] = [_row(date(2026, 11, 20), "-9.99", "X", "stub:1")]
    run_bank_sync(db, prov, now=NOW)
    t = _live(db, "bank_sync")[0]
    t.archived = True
    db.commit()
    assert run_bank_sync(db, prov, now=NOW + timedelta(hours=12))[0].imported == 0
    assert _live(db, "bank_sync") == []


def test_same_day_repeats_without_ids_are_both_kept(db):
    seed(db)
    a = _acct(db)
    _conn(db, a)
    prov = StubProvider()
    prov.rows["r-eur"] = [_row(date(2026, 11, 20), "-10.00", "VODAFONE"),
                          _row(date(2026, 11, 20), "-10.00", "VODAFONE")]
    assert run_bank_sync(db, prov, now=NOW)[0].imported == 2


# --- watermarks / window ---------------------------------------------------

def test_statement_watermark_and_sync_from_are_respected(db):
    seed(db)
    a = _acct(db)
    c = _conn(db, a)
    c.accounts[0].sync_from = date(2026, 11, 5)
    db.add(Transaction(account_id=a.id, date=date(2026, 11, 10), amount=Decimal("-1"),
                       currency="EUR", fx_rate_to_base=Decimal("1"), txn_type=TxnType.other,
                       raw_description="stmt", normalized_description="stmt",
                       dedup_hash="h-stmt", source="statement"))
    db.commit()
    prov = StubProvider()
    prov.rows["r-eur"] = [_row(date(2026, 11, d), "-2", f"R{d}", f"stub:{d}") for d in (4, 8, 10, 12)]
    run_bank_sync(db, prov, now=NOW)
    assert [t.date.day for t in sorted(_live(db, "bank_sync"), key=lambda t: t.date)] == [12]


def test_fetch_window_overlaps_last_success_and_caps_history(db):
    seed(db)
    a = _acct(db)
    c = _conn(db, a)
    prov = StubProvider()
    run_bank_sync(db, prov, now=NOW)  # first sync: capped at 89 days
    assert prov.calls[-1][1] == NOW.date() - timedelta(days=89)
    run_bank_sync(db, prov, now=NOW + timedelta(days=2))  # then last_success - 5 days
    assert prov.calls[-1][1] == NOW.date() - timedelta(days=5)
    assert c.last_success_at is not None


# --- email overlap ---------------------------------------------------------

def test_sync_archives_superseded_email_rows_but_keeps_unmatched(db):
    seed(db)
    a = _acct(db)
    _conn(db, a)
    emails = [_row(date(2026, 11, 20), "-30.65", "Avolta MAD T4P"),   # auth amount != final
              _row(date(2026, 11, 21), "-5.00", "Corner Cafe Sol"),   # same amount as a bank row
              _row(date(2026, 11, 22), "-75.00", "Pending Shop")]     # no bank counterpart
    commit_import(db, a.id, preview_import(db, a.id, emails), source="email")
    balance_after_email = db.get(Account, a.id).current_balance
    prov = StubProvider()
    prov.rows["r-eur"] = [_row(date(2026, 11, 20), "-28.15", "COMPRA Avolta MAD T4P WT", "stub:1"),
                          _row(date(2026, 11, 21), "-5.00", "COMPRA CORNER CAFE, MADRID", "stub:2")]
    r = run_bank_sync(db, prov, now=NOW)[0]
    assert r.imported == 2 and r.archived_email == 2
    assert [t.raw_description for t in _live(db, "email")] == ["Pending Shop"]
    db.refresh(a)
    assert a.current_balance == balance_after_email  # archiving here never moves the balance


def test_email_row_identical_to_a_bank_row_stays_and_is_not_duplicated(db):
    seed(db)
    a = _acct(db)
    _conn(db, a)
    commit_import(db, a.id, preview_import(db, a.id, [_row(date(2026, 11, 21), "-5.00", "Corner Cafe")]),
                  source="email")
    prov = StubProvider()
    prov.rows["r-eur"] = [_row(date(2026, 11, 21), "-5.00", "COMPRA CORNER CAFE, MADRID", "stub:2")]
    r = run_bank_sync(db, prov, now=NOW)[0]
    assert r.imported == 0 and r.archived_email == 0
    assert len(_live(db, "email")) == 1 and _live(db, "bank_sync") == []


# --- failure isolation -----------------------------------------------------

def test_one_connection_failing_does_not_stop_the_other(db):
    seed(db)
    a, b = _acct(db), _acct(db, "Revolut ES")
    c1 = _conn(db, a, remote="bad")
    c2 = _conn(db, b, remote="good", institution="Revolut")
    prov = StubProvider()
    prov.fail["bad"] = ProviderUnavailable("boom")
    prov.rows["good"] = [_row(date(2026, 11, 20), "-1", "ok", "stub:9")]
    res = run_bank_sync(db, prov, now=NOW)
    assert [r.ok for r in res] == [False, True]
    assert c1.last_ok is False and "boom" in (c1.last_error or "") and c1.status == "active"
    assert c2.last_ok is True and len(_live(db, "bank_sync")) == 1


def test_consent_expired_marks_connection_and_stops_fetching(db):
    seed(db)
    a = _acct(db)
    c = _conn(db, a)
    prov = StubProvider()
    prov.fail["r-eur"] = ConsentExpired("EXPIRED_SESSION")
    run_bank_sync(db, prov, now=NOW)
    assert c.status == "expired"
    prov.calls.clear()
    assert run_bank_sync(db, prov, now=NOW + timedelta(hours=1)) == []  # no longer active
    assert prov.calls == []


def test_past_valid_until_expires_without_calling_the_bank(db):
    seed(db)
    a = _acct(db)
    c = _conn(db, a)
    c.valid_until = NOW - timedelta(days=1)
    db.commit()
    prov = StubProvider()
    run_bank_sync(db, prov, now=NOW)
    assert c.status == "expired" and prov.calls == []


def test_rate_limit_defers_until_retry_after(db):
    seed(db)
    a = _acct(db)
    c = _conn(db, a)
    prov = StubProvider()
    prov.fail["r-eur"] = RateLimited(retry_after=timedelta(hours=6))
    run_bank_sync(db, prov, now=NOW)
    assert c.status == "active" and c.retry_after is not None
    prov.calls.clear()
    assert run_bank_sync(db, prov, now=NOW + timedelta(hours=1)) == []  # skipped
    assert prov.calls == []
    assert len(run_bank_sync(db, prov, now=NOW + timedelta(hours=7))) == 1


def test_unmapped_remote_accounts_are_ignored(db):
    seed(db)
    a = _acct(db)
    c = _conn(db, a)
    c.accounts[0].account_id = None
    db.commit()
    prov = StubProvider()
    run_bank_sync(db, prov, now=NOW)
    assert prov.calls == []


# --- balance suggestion ----------------------------------------------------

def test_balance_is_stored_as_suggestion_and_never_written(db):
    seed(db)
    a = _acct(db)
    c = _conn(db, a)
    prov = StubProvider()
    prov.balance = RemoteBalance(Decimal("87.49"), "EUR", date(2026, 11, 27), "CLBD")
    run_bank_sync(db, prov, now=NOW)
    ra = c.accounts[0]
    assert ra.balance_amount == Decimal("87.49") and ra.balance_type == "CLBD"
    db.refresh(a)
    assert a.current_balance == Decimal("100")  # untouched


# --- link flow -------------------------------------------------------------

def test_link_completes_once_and_state_is_single_use(db):
    prov = StubProvider()
    conn, url = start_connection(db, prov, "Revolut", "ES", "https://x/cb", now=NOW)
    state = url.rsplit("/", 1)[1]
    done = complete_connection(db, prov, f"https://x/cb?state={state}&code=abc", now=NOW)
    assert done.status == "active" and [a.remote_id for a in done.accounts] == ["r-eur"]
    assert done.link_state is None
    with pytest.raises(LinkError):  # replayed
        complete_connection(db, prov, f"https://x/cb?state={state}&code=abc", now=NOW)


@pytest.mark.parametrize("url", ["https://x/cb?code=abc", "https://x/cb?state=zzz&code=abc",
                                 "https://x/cb?state=zzz"])
def test_bad_landing_urls_are_rejected(db, url):
    with pytest.raises(LinkError):
        complete_connection(db, StubProvider(), url, now=NOW)


def test_expired_state_is_rejected(db):
    prov = StubProvider()
    _, url = start_connection(db, prov, "Revolut", "ES", "https://x/cb", now=NOW)
    state = url.rsplit("/", 1)[1]
    with pytest.raises(LinkError):
        complete_connection(db, prov, f"https://x/cb?state={state}&code=c",
                            now=NOW + timedelta(minutes=16))


def test_reconnect_replaces_old_session_and_keeps_mapping(db):
    seed(db)
    a = _acct(db)
    old = _conn(db, a, institution="Revolut", last_success_at=NOW - timedelta(days=1))
    old.accounts[0].sync_from = date(2026, 5, 28)
    db.commit()
    prov = StubProvider()
    _, url = start_connection(db, prov, "Revolut", "ES", "https://x/cb", now=NOW)
    state = url.rsplit("/", 1)[1]
    new = complete_connection(db, prov, f"https://x/cb?state={state}&code=c", now=NOW)
    conns = db.execute(select(BankConnection)).scalars().all()
    assert [c.id for c in conns] == [new.id]
    assert prov.revoked == [{"session_id": "s1"}]
    assert new.accounts[0].account_id == a.id and new.accounts[0].sync_from == date(2026, 5, 28)
    assert new.last_success_at is not None  # watermark carried over


# --- endpoints / graceful degradation --------------------------------------

@pytest.fixture
def client(db):
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False},
                           poolclass=StaticPool, future=True)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)

    def _get():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_session] = _get
    yield TestClient(app), Session
    app.dependency_overrides.pop(get_session, None)


def test_unconfigured_endpoints_return_503_and_status_says_so(client, monkeypatch):
    c, _ = client
    monkeypatch.setattr(get_settings(), "bank_sync_provider", "")
    assert c.get("/bank-sync/status").json()["configured"] is False
    assert c.post("/bank-sync/sync").status_code == 503
    assert c.post("/bank-sync/connections", json={"institution": "Revolut"}).status_code == 503
    assert c.post("/bank-sync/callback", json={"url": "x"}).status_code == 503


def test_unconfigured_scheduler_is_a_noop(monkeypatch):
    monkeypatch.setattr(get_settings(), "bank_sync_provider", "")
    assert bank_scheduler.start_bank_sync() is None
    bank_scheduler._check_and_run([])  # must not raise or touch anything


def test_endpoints_end_to_end_with_stub(client, monkeypatch):
    c, Session = client
    s = get_settings()
    monkeypatch.setattr(s, "bank_sync_provider", "enablebanking")
    monkeypatch.setattr(s, "enablebanking_app_id", "app")
    monkeypatch.setattr(s, "enablebanking_key_path", "/nope")
    prov = StubProvider()
    import app.routers.bank_sync as router_mod
    monkeypatch.setattr(router_mod, "get_bank_sync_provider", lambda: prov)
    with Session() as db:
        seed(db)
        acct_id = _acct(db).id

    r = c.post("/bank-sync/connections", json={"institution": "Revolut"})
    assert r.status_code == 201
    state = r.json()["url"].rsplit("/", 1)[1]
    bad = c.post("/bank-sync/callback", json={"url": "https://x/cb?state=nope&code=1"})
    assert bad.status_code == 400
    ok = c.post("/bank-sync/callback", json={"url": f"https://x/cb?state={state}&code=1"})
    assert ok.status_code == 200
    body = ok.json()
    remote_id = body["accounts"][0]["id"]
    assert c.put(f"/bank-sync/connections/{body['id']}/accounts/{remote_id}",
                 json={"account_id": acct_id, "sync_from": "2026-05-28"}).status_code == 200
    prov.rows["r-eur"] = [_row(date.today() - timedelta(days=1), "-3.00", "CAFE", "stub:1")]
    prov.balance = RemoteBalance(Decimal("42"), "EUR", date.today(), "CLBD")
    out = c.post("/bank-sync/sync").json()
    assert out["results"][0]["imported"] == 1
    sug = out["connections"][0]["accounts"][0]["balance_suggestion"]
    assert float(sug["amount"]) == 42 and float(sug["current_balance"]) == 100
    assert c.delete(f"/bank-sync/connections/{body['id']}").status_code == 204


def test_first_of_month_rule_pins_matching_rows_and_stays_idempotent(db, monkeypatch):
    monkeypatch.setattr(get_settings(), "bank_sync_first_of_month", "pedro tomas muro")
    seed(db)
    a = _acct(db)
    _conn(db, a)
    prov = StubProvider()
    prov.rows["r-eur"] = [
        _row(date(2026, 11, 2), "-1650", "TRANSFERENCIA A FAVOR DE Pedro Tomas Muro", "stub:r"),
        _row(date(2026, 11, 3), "-8", "COMPRA CAFE", "stub:c"),
    ]
    run_bank_sync(db, prov, now=NOW)
    by = {t.raw_description: t.date for t in _live(db, "bank_sync")}
    assert by["TRANSFERENCIA A FAVOR DE Pedro Tomas Muro"] == date(2026, 11, 1)
    assert by["COMPRA CAFE"] == date(2026, 11, 3)
    assert run_bank_sync(db, prov, now=NOW + timedelta(hours=12))[0].imported == 0
