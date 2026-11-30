"""Provider-neutral errors. The sync service and scheduler only know these."""
from __future__ import annotations

from datetime import timedelta


class BankSyncError(Exception):
    """Base for everything a provider adapter may raise."""


class ProviderConfigError(BankSyncError):
    """Missing/invalid provider configuration (keys, app id, redirect URL)."""


class ConsentExpired(BankSyncError):
    """The bank consent ended (expired, revoked, cancelled). Needs a new link."""


class RateLimited(BankSyncError):
    """The bank refused for now; try again no sooner than `retry_after`."""

    def __init__(self, message: str = "rate limited", retry_after: timedelta = timedelta(hours=6)):
        super().__init__(message)
        self.retry_after = retry_after


class ProviderUnavailable(BankSyncError):
    """Transient provider/bank failure (network, 5xx). Retry soon."""
