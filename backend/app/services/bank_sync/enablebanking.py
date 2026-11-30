"""Enable Banking adapter (PSD2 aggregator, restricted-production personal use).

Verified against Santander ES and Revolut ES on 2026-11-27/29:
- only `BOOK` rows are imported (pending rows churn amount/date);
- amounts are unsigned, the sign comes from `credit_debit_indicator`;
- `entry_reference` is the stable row id (`transaction_id` is not);
- after the first hour of a consent the banks return only ~90 days of history.
"""
from __future__ import annotations

import re
import time
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
from jose import jwt

from ...models.transactions import TxnType
from ..importers.base import ParsedTxn
from .errors import ConsentExpired, ProviderConfigError, ProviderUnavailable, RateLimited
from .provider import (
    BankSyncProvider,
    LinkResult,
    LinkStart,
    PsuContext,
    RemoteAccount,
    RemoteBalance,
)

API = "https://api.enablebanking.com"
_JWT_TTL = 3600
_REFRESH_BEFORE = 300
_CONSENT_DEAD = {"EXPIRED_SESSION", "SESSION_EXPIRED", "REVOKED_SESSION", "CLOSED_SESSION"}
_BALANCE_PREFERENCE = ("CLBD", "ITAV", "XPCD", "OPBD")

# Which date matches the bank's own statement for that institution (spike result).
_DATE_FIELD = {"Revolut": "value_date"}


def _mask_iban(iban: str | None) -> str | None:
    return f"…{iban[-4:]}" if iban else None


def txn_type_from_description(desc: str, amount: Decimal) -> TxnType:
    """Informational only (never gates the dashboard). Banks give no usable
    ISO transaction code here, so read the description."""
    u = desc.upper()
    if u.startswith("ANUL"):
        return TxnType.refund
    if "RECIBO" in u:
        return TxnType.direct_debit
    if "TRANSFERENCIA" in u or "BIZUM" in u:
        return TxnType.transfer
    if u.startswith(("COMPRA", "PAGO MOVIL", "REINTEGRO")):
        return TxnType.card_payment
    return TxnType.deposit if amount > 0 else TxnType.other


def _description(tx: dict[str, Any], amount: Decimal) -> str:
    party = (tx.get("creditor") if amount < 0 else tx.get("debtor")) or {}
    remittance = " ".join(tx.get("remittance_information") or []).strip()
    return (party.get("name") or "").strip() or remittance or "Bank movement"


def parse_transaction(tx: dict[str, Any], institution: str, provider: str) -> ParsedTxn | None:
    """One Enable Banking transaction → ParsedTxn, or None if it must be skipped."""
    if tx.get("status") != "BOOK":
        return None
    amount = Decimal(str(tx["transaction_amount"]["amount"]))
    if amount == 0:
        return None  # zero-amount authorisations carry no money
    if tx.get("credit_debit_indicator") == "DBIT":
        amount = -amount
    raw_date = tx.get(_DATE_FIELD.get(institution, "booking_date")) or tx.get("booking_date")
    if not raw_date:
        return None
    desc = _description(tx, amount)
    if re.fullmatch(r"\s*", desc):
        desc = "Bank movement"
    ref = tx.get("entry_reference")
    return ParsedTxn(
        date=date.fromisoformat(raw_date),
        amount=amount,
        currency=tx["transaction_amount"]["currency"].upper(),
        raw_description=desc,
        txn_type=txn_type_from_description(desc, amount),
        external_id=f"{provider}:{ref}" if ref else None,
    )


class EnableBankingProvider(BankSyncProvider):
    name = "enablebanking"

    def __init__(
        self, app_id: str, key_path: str | Path, client: httpx.Client | None = None,
    ) -> None:
        if not app_id or not key_path:
            raise ProviderConfigError("ENABLEBANKING_APP_ID / ENABLEBANKING_KEY_PATH not set")
        self._app_id = app_id
        self._key_path = Path(key_path).expanduser()
        self._client = client or httpx.Client(timeout=60)
        self._jwt: tuple[str, float] | None = None

    # -- auth -------------------------------------------------------------
    def _token(self) -> str:
        now = time.time()
        if self._jwt and self._jwt[1] - now > _REFRESH_BEFORE:
            return self._jwt[0]
        try:
            key = self._key_path.read_text()
        except OSError as exc:
            raise ProviderConfigError(f"cannot read private key: {exc.strerror}") from exc
        iat = int(now)
        token = jwt.encode(
            {"iss": "enablebanking.com", "aud": "api.enablebanking.com",
             "iat": iat, "exp": iat + _JWT_TTL},
            key, algorithm="RS256", headers={"kid": self._app_id},
        )
        self._jwt = (token, now + _JWT_TTL)
        return token

    # -- http -------------------------------------------------------------
    def _call(
        self, method: str, path: str, *, headers: dict[str, str] | None = None, **kw: Any
    ) -> Any:
        h = {"Authorization": f"Bearer {self._token()}", **(headers or {})}
        try:
            r = self._client.request(method, API + path, headers=h, **kw)
        except httpx.HTTPError as exc:
            raise ProviderUnavailable(f"{type(exc).__name__}: {exc}") from exc
        if r.status_code < 400:
            return r.json() if r.content else {}
        try:
            body = r.json()
        except ValueError:
            body = {}
        code = str(body.get("error") or body.get("code") or "")
        if r.status_code == 429 or code == "ASPSP_RATE_LIMIT_EXCEEDED":
            raise RateLimited(f"{path}: rate limited")
        if r.status_code in (401, 403) and (code in _CONSENT_DEAD or "SESSION" in code):
            raise ConsentExpired(f"{path}: {code}")
        if r.status_code in (401, 403):
            raise ProviderConfigError(f"{path}: {r.status_code} {code or 'unauthorized'}")
        if r.status_code == 422 and "PSU_HEADER" in code:
            raise ProviderConfigError(f"{path}: {code}")
        raise ProviderUnavailable(f"{path}: {r.status_code} {code}")

    @staticmethod
    def _psu_headers(psu: PsuContext | None) -> dict[str, str]:
        if psu is None:
            return {}
        return {"Psu-Ip-Address": psu.ip, "Psu-User-Agent": psu.user_agent}

    # -- interface --------------------------------------------------------
    def start_link(
        self, institution: str, country: str, redirect_url: str, state: str,
        valid_until: datetime,
    ) -> LinkStart:
        body = self._call("POST", "/auth", json={
            "access": {"valid_until": valid_until.isoformat()},
            "aspsp": {"name": institution, "country": country},
            "state": state, "redirect_url": redirect_url, "psu_type": "personal",
        })
        return LinkStart(url=body["url"])

    def complete_link(self, params: Mapping[str, str]) -> LinkResult:
        code = params.get("code")
        if not code:
            raise ProviderConfigError("callback has no `code`")
        sess = self._call("POST", "/sessions", json={"code": code})
        valid = (sess.get("access") or {}).get("valid_until")
        accounts = [
            RemoteAccount(
                remote_id=a["uid"],
                name=a.get("name") or a.get("details") or "Account",
                currency=(a.get("currency") or "EUR").upper(),
                iban_masked=_mask_iban((a.get("account_id") or {}).get("iban")),
            )
            for a in sess.get("accounts", [])
        ]
        institution = (sess.get("aspsp") or {}).get("name", "")
        return LinkResult(
            provider_state={"session_id": sess["session_id"], "institution": institution},
            valid_until=datetime.fromisoformat(valid.replace("Z", "+00:00")) if valid else None,
            accounts=accounts,
        )

    def fetch_transactions(
        self, provider_state: dict[str, Any], remote_account: str,
        date_from: date, date_to: date, psu: PsuContext | None = None,
    ) -> list[ParsedTxn]:
        institution = provider_state.get("institution", "")
        params: dict[str, str] = {
            "date_from": date_from.isoformat(), "date_to": date_to.isoformat(),
            "strategy": "longest",
        }
        out: list[ParsedTxn] = []
        # Empty pages can still carry a continuation key, so loop on the key alone.
        for _ in range(200):
            page = self._call(
                "GET", f"/accounts/{remote_account}/transactions",
                params=params, headers=self._psu_headers(psu),
            )
            for tx in page.get("transactions", []):
                parsed = parse_transaction(tx, institution, self.name)
                if parsed is not None:
                    out.append(parsed)
            key = page.get("continuation_key")
            if not key:
                return out
            params["continuation_key"] = key
        raise ProviderUnavailable("transactions pagination did not terminate")

    def fetch_balance(
        self, provider_state: dict[str, Any], remote_account: str
    ) -> RemoteBalance | None:
        data = self._call("GET", f"/accounts/{remote_account}/balances")
        by_type = {b.get("balance_type"): b for b in data.get("balances", [])}
        for t in _BALANCE_PREFERENCE:
            b = by_type.get(t)
            if b:
                ref = b.get("reference_date")
                return RemoteBalance(
                    amount=Decimal(str(b["balance_amount"]["amount"])),
                    currency=b["balance_amount"]["currency"].upper(),
                    as_of=date.fromisoformat(ref) if ref else None,
                    balance_type=t,
                )
        return None

    def revoke(self, provider_state: dict[str, Any]) -> None:
        sid = provider_state.get("session_id")
        if sid:
            self._call("DELETE", f"/sessions/{sid}")


def default_fetch_window(last_success: date | None, today: date) -> tuple[date, date]:
    """Banks keep ~90 days after the first hour of a consent, so never ask for more."""
    floor = today - timedelta(days=89)
    start = (last_success - timedelta(days=5)) if last_success else floor
    return max(start, floor), today
