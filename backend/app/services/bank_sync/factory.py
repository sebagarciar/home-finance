from __future__ import annotations

from ...config import get_settings
from .errors import ProviderConfigError
from .provider import BankSyncProvider


def is_configured() -> bool:
    s = get_settings()
    return bool(
        s.bank_sync_provider == "enablebanking"
        and s.enablebanking_app_id
        and s.enablebanking_key_path
    )


def get_bank_sync_provider() -> BankSyncProvider:
    """One line per provider; nothing else in the app imports an adapter."""
    s = get_settings()
    if s.bank_sync_provider == "enablebanking":
        from .enablebanking import EnableBankingProvider

        return EnableBankingProvider(s.enablebanking_app_id or "", s.enablebanking_key_path or "")
    raise ProviderConfigError("BANK_SYNC_PROVIDER is not set to a supported provider")
