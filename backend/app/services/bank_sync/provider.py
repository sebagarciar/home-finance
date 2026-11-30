"""Bank-sync provider interface (modelled on FxProvider / PriceProvider).

Everything provider-specific lives behind this; nothing else in the app may
import an adapter. `ParsedTxn` is the only transaction shape that leaves it.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from ..importers.base import ParsedTxn


@dataclass(frozen=True)
class LinkStart:
    url: str


@dataclass(frozen=True)
class RemoteAccount:
    remote_id: str
    name: str
    currency: str
    iban_masked: str | None = None


@dataclass(frozen=True)
class RemoteBalance:
    amount: Decimal
    currency: str
    as_of: date | None
    balance_type: str


@dataclass(frozen=True)
class LinkResult:
    provider_state: dict[str, Any]  # opaque; persisted as JSON, useless without the key
    valid_until: datetime | None
    accounts: list[RemoteAccount]


@dataclass(frozen=True)
class PsuContext:
    """End-user request context. Sending it marks a fetch as attended, which
    most banks do not count against their unattended daily limit."""

    ip: str
    user_agent: str


class BankSyncProvider(ABC):
    name: str

    @abstractmethod
    def start_link(
        self, institution: str, country: str, redirect_url: str, state: str,
        valid_until: datetime,
    ) -> LinkStart: ...

    @abstractmethod
    def complete_link(self, params: Mapping[str, str]) -> LinkResult: ...

    @abstractmethod
    def fetch_transactions(
        self, provider_state: dict[str, Any], remote_account: str,
        date_from: date, date_to: date, psu: PsuContext | None = None,
    ) -> list[ParsedTxn]: ...

    @abstractmethod
    def fetch_balance(
        self, provider_state: dict[str, Any], remote_account: str
    ) -> RemoteBalance | None: ...

    @abstractmethod
    def revoke(self, provider_state: dict[str, Any]) -> None: ...
