"""Background bank sync at fixed local times (same pattern as the email sync).

Wakes every minute; a connection runs when a slot has passed since *its* last run,
so a slot missed while the Mac slept fires on wake. Failures retry after 15 min,
rate limits wait for the next slot. Sequential, so runs never overlap.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, time

from sqlalchemy import select

from ...config import get_settings
from ...db import SessionLocal
from ...models import BankConnection
from ..slots import is_due, parse_times
from .factory import get_bank_sync_provider, is_configured
from .sync import _aware, sync_connection

logger = logging.getLogger(__name__)

INITIAL_DELAY_SECONDS = 20
CHECK_EVERY_SECONDS = 60


def _check_and_run(times: list[time]) -> None:
    if not is_configured():
        return
    now = datetime.now().astimezone()
    with SessionLocal() as db:
        due = []
        for c in db.execute(
            select(BankConnection).where(BankConnection.status == "active")
        ).scalars():
            retry = _aware(c.retry_after)
            if retry is not None and retry > now.astimezone(UTC):
                continue
            if is_due(now, c.last_run_at, c.last_ok, times):
                due.append(c.id)
        if not due:
            return
        provider = get_bank_sync_provider()
        for cid in due:
            conn = db.get(BankConnection, cid)
            if conn is None:
                continue
            res = sync_connection(db, provider, conn)
            logger.info(
                "Scheduled bank sync %s: ok=%s imported=%d archived_email=%d %s",
                res.institution, res.ok, res.imported, res.archived_email, res.error or "",
            )


async def bank_sync_loop(times: list[time]) -> None:
    await asyncio.sleep(INITIAL_DELAY_SECONDS)
    while True:
        try:
            await asyncio.to_thread(_check_and_run, times)
        except Exception:  # noqa: BLE001 — a background job must not die
            logger.exception("Bank sync scheduler tick failed")
        await asyncio.sleep(CHECK_EVERY_SECONDS)


def start_bank_sync() -> asyncio.Task[None] | None:
    if not is_configured():
        return None
    times = parse_times(get_settings().bank_sync_times)
    if not times:
        return None
    logger.info("Bank sync scheduled daily at %s", ", ".join(t.strftime("%H:%M") for t in times))
    return asyncio.create_task(bank_sync_loop(times))
