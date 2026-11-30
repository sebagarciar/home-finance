"""Fixed-time schedule helpers shared by the background syncs (email, bank)."""
from __future__ import annotations

from datetime import UTC, datetime, time, timedelta

# After a failed run, retry sooner than the next slot.
RETRY_AFTER = timedelta(minutes=15)


def parse_times(raw: str) -> list[time]:
    out: list[time] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        hh, _, mm = part.partition(":")
        out.append(time(int(hh), int(mm or 0)))
    return sorted(out)


def latest_slot(now: datetime, times: list[time]) -> datetime | None:
    """Most recent configured slot at or before `now` (local, tz-aware)."""
    if not times:
        return None
    for day_offset in (0, 1):
        day = (now - timedelta(days=day_offset)).date()
        past = [
            datetime.combine(day, t).astimezone()
            for t in times
            if datetime.combine(day, t).astimezone() <= now
        ]
        if past:
            return max(past)
    return None


def is_due(
    now: datetime, last_run_at: datetime | None, last_ok: bool | None, times: list[time]
) -> bool:
    slot = latest_slot(now, times)
    if slot is None:
        return False
    if last_run_at is None:
        return True
    if last_run_at.tzinfo is None:
        last_run_at = last_run_at.replace(tzinfo=UTC)
    if last_run_at < slot:
        return True
    return last_ok is False and now - last_run_at >= RETRY_AFTER
