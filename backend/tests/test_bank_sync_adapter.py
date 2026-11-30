"""Enable Banking adapter against synthetic payloads shaped like the real ones."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jose import jwt

from app.models.transactions import TxnType
from app.services.bank_sync.enablebanking import (
    EnableBankingProvider,
    default_fetch_window,
    parse_transaction,
)
from app.services.bank_sync.errors import (
    ConsentExpired,
    ProviderConfigError,
    ProviderUnavailable,
    RateLimited,
)
from app.services.bank_sync.provider import PsuContext


@pytest.fixture(scope="module")
def key_pair(tmp_path_factory):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    path = tmp_path_factory.mktemp("k") / "eb.key"
    path.write_bytes(pem)
    pub = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return path, pub


def _provider(key_pair, handler) -> EnableBankingProvider:
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return EnableBankingProvider("app-123", key_pair[0], client=client)


def _tx(**over):
    base = {
        "entry_reference": "ref-1", "status": "BOOK",
        "transaction_amount": {"amount": "12.50", "currency": "EUR"},
        "credit_debit_indicator": "DBIT",
        "booking_date": "2026-11-03", "value_date": "2026-11-04",
        "remittance_information": ["PAGO MOVIL EN CAFE X, MADRID ES, TARJ. :*1234"],
        "creditor": {"name": None}, "debtor": {"name": None},
    }
    base.update(over)
    return base


# --- mapping -------------------------------------------------------------

def test_debit_is_negative_and_uses_booking_date_and_external_id():
    p = parse_transaction(_tx(), "Banco Santander", "enablebanking")
    assert p is not None
    assert p.amount == Decimal("-12.50") and p.currency == "EUR"
    assert p.date == date(2026, 11, 3)
    assert p.external_id == "enablebanking:ref-1"
    assert p.raw_description.startswith("PAGO MOVIL EN CAFE X")
    assert p.txn_type == TxnType.card_payment


def test_credit_is_positive():
    p = parse_transaction(_tx(credit_debit_indicator="CRDT"), "Banco Santander", "enablebanking")
    assert p is not None and p.amount == Decimal("12.50")


def test_revolut_uses_value_date_and_counterparty_name():
    tx = _tx(creditor={"name": "Wetaca"}, remittance_information=["card payment"])
    p = parse_transaction(tx, "Revolut", "enablebanking")
    assert p is not None
    assert p.date == date(2026, 11, 4)
    assert p.raw_description == "Wetaca"


def test_credit_uses_debtor_name():
    tx = _tx(credit_debit_indicator="CRDT", debtor={"name": "ACME SL"})
    p = parse_transaction(tx, "Revolut", "enablebanking")
    assert p is not None and p.raw_description == "ACME SL"


@pytest.mark.parametrize("over", [{"status": "PDNG"}, {"status": "HOLD"},
                                  {"transaction_amount": {"amount": "0.00", "currency": "EUR"}}])
def test_pending_and_zero_rows_are_skipped(over):
    assert parse_transaction(_tx(**over), "Revolut", "enablebanking") is None


def test_missing_entry_reference_leaves_external_id_unset():
    p = parse_transaction(_tx(entry_reference=None), "Banco Santander", "enablebanking")
    assert p is not None and p.external_id is None


def test_transfer_description_keeps_recipient():
    tx = _tx(remittance_information=["TRANSFERENCIA INMEDIATA A FAVOR DE Pedro Tomas Muro"])
    p = parse_transaction(tx, "Banco Santander", "enablebanking")
    assert p is not None
    assert p.txn_type == TxnType.transfer and "Pedro Tomas Muro" in p.raw_description


def test_amount_never_goes_through_float():
    tx = _tx(transaction_amount={"amount": "0.10", "currency": "EUR"})
    p = parse_transaction(tx, "Revolut", "enablebanking")
    assert p is not None and p.amount == Decimal("-0.10")


# --- http ----------------------------------------------------------------

def test_pagination_follows_continuation_key_even_through_empty_pages(key_pair):
    pages = {
        None: {"transactions": [_tx(entry_reference="a")], "continuation_key": "k1"},
        "k1": {"transactions": [], "continuation_key": "k2"},
        "k2": {"transactions": [_tx(entry_reference="b")], "continuation_key": None},
    }

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=pages[req.url.params.get("continuation_key")])

    rows = _provider(key_pair, handler).fetch_transactions(
        {"institution": "Banco Santander"}, "acc", date(2026, 11, 1), date(2026, 11, 29)
    )
    assert [r.external_id for r in rows] == ["enablebanking:a", "enablebanking:b"]


def test_psu_headers_sent_only_when_attended(key_pair):
    seen: list[httpx.Headers] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.headers)
        return httpx.Response(200, json={"transactions": [], "continuation_key": None})

    prov = _provider(key_pair, handler)
    args = ({"institution": "x"}, "acc", date(2026, 11, 1), date(2026, 11, 2))
    prov.fetch_transactions(*args)
    prov.fetch_transactions(*args, psu=PsuContext(ip="1.2.3.4", user_agent="UA"))
    assert "psu-ip-address" not in seen[0]
    assert seen[1]["psu-ip-address"] == "1.2.3.4" and seen[1]["psu-user-agent"] == "UA"


@pytest.mark.parametrize("status,body,exc", [
    (401, {"error": "EXPIRED_SESSION"}, ConsentExpired),
    (429, {"error": "ASPSP_RATE_LIMIT_EXCEEDED"}, RateLimited),
    (401, {"error": "INVALID_JWT"}, ProviderConfigError),
    (500, {}, ProviderUnavailable),
    (503, {"error": "ASPSP_ERROR"}, ProviderUnavailable),
])
def test_http_errors_map_to_neutral_errors(key_pair, status, body, exc):
    prov = _provider(key_pair, lambda req: httpx.Response(status, json=body))
    with pytest.raises(exc):
        prov.fetch_balance({}, "acc")


def test_network_failure_is_unavailable(key_pair):
    def boom(req):
        raise httpx.ConnectError("down")

    with pytest.raises(ProviderUnavailable):
        _provider(key_pair, boom).fetch_balance({}, "acc")


def test_rate_limit_carries_retry_after(key_pair):
    prov = _provider(key_pair, lambda req: httpx.Response(429, json={}))
    with pytest.raises(RateLimited) as e:
        prov.fetch_balance({}, "acc")
    assert e.value.retry_after >= timedelta(hours=1)


def test_balance_prefers_closing_booked(key_pair):
    body = {"balances": [
        {"balance_type": "ITAV", "balance_amount": {"amount": "100.29", "currency": "EUR"},
         "reference_date": "2026-11-27"},
        {"balance_type": "CLBD", "balance_amount": {"amount": "87.49", "currency": "EUR"},
         "reference_date": "2026-11-27"},
    ]}
    b = _provider(key_pair, lambda req: httpx.Response(200, json=body)).fetch_balance({}, "acc")
    assert b is not None and b.amount == Decimal("87.49") and b.balance_type == "CLBD"


def test_balance_falls_back_to_available(key_pair):
    body = {"balances": [{"balance_type": "ITAV",
                          "balance_amount": {"amount": "0.75", "currency": "EUR"},
                          "reference_date": "2026-11-26"}]}
    b = _provider(key_pair, lambda req: httpx.Response(200, json=body)).fetch_balance({}, "acc")
    assert b is not None and b.amount == Decimal("0.75") and b.balance_type == "ITAV"


def test_complete_link_returns_accounts_and_opaque_state(key_pair):
    body = {
        "session_id": "sess-1", "aspsp": {"name": "Revolut", "country": "ES"},
        "access": {"valid_until": "2027-05-26T12:21:41.032268Z"},
        "accounts": [
            {"uid": "u-eur", "currency": "EUR", "name": "Jane Doe",
             "account_id": {"iban": "ES1715830001179050737207"}},
            {"uid": "u-usd", "currency": "USD", "name": "Jane Doe",
             "account_id": {"iban": "ES1715830001179050737207"}},
        ],
    }
    res = _provider(key_pair, lambda req: httpx.Response(200, json=body)).complete_link(
        {"code": "c", "state": "s"}
    )
    assert res.provider_state == {"session_id": "sess-1", "institution": "Revolut"}
    assert [a.remote_id for a in res.accounts] == ["u-eur", "u-usd"]
    assert res.accounts[0].iban_masked == "…7207"
    assert res.valid_until == datetime(2027, 5, 26, 12, 21, 41, 32268, tzinfo=UTC)


def test_complete_link_without_code_is_rejected(key_pair):
    with pytest.raises(ProviderConfigError):
        _provider(key_pair, lambda r: httpx.Response(200, json={})).complete_link({"state": "s"})


# --- jwt -----------------------------------------------------------------

def test_jwt_claims_kid_and_expiry(key_pair):
    path, pub = key_pair
    captured: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        captured.append(req.headers["authorization"].removeprefix("Bearer "))
        return httpx.Response(200, json={"balances": []})

    prov = _provider(key_pair, handler)
    prov.fetch_balance({}, "a")
    prov.fetch_balance({}, "a")
    assert captured[0] == captured[1]  # cached until close to expiry
    token = captured[0]
    assert jwt.get_unverified_header(token) == {"alg": "RS256", "typ": "JWT", "kid": "app-123"}
    claims = jwt.decode(token, pub, algorithms=["RS256"], audience="api.enablebanking.com")
    assert claims["iss"] == "enablebanking.com"
    assert 0 < claims["exp"] - claims["iat"] <= 24 * 3600


def test_missing_key_file_is_a_config_error(tmp_path):
    prov = EnableBankingProvider("app", tmp_path / "nope.key")
    with pytest.raises(ProviderConfigError):
        prov.fetch_balance({}, "a")


def test_fetch_window_never_exceeds_ninety_days():
    today = date(2026, 11, 29)
    assert default_fetch_window(None, today) == (today - timedelta(days=89), today)
    assert default_fetch_window(date(2026, 11, 27), today)[0] == date(2026, 11, 22)
    assert default_fetch_window(date(2025, 1, 1), today)[0] == today - timedelta(days=89)
