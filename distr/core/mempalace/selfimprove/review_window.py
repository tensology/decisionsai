"""Previous SAST calendar-day window for the debug self-review.

The review looks at exactly one calendar day in Africa/Johannesburg (SAST, UTC+2):
the day *before* the run. ``day_key`` is that day as ``YYYY-MM-DD`` and is the name
of the dated Markdown / JSONL output.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

SAST = ZoneInfo("Africa/Johannesburg")

# decisions.log writes ``2026-11-28 13:25:19,430`` (local, comma milliseconds).
_LOG_FORMATS = ("%Y-%m-%d %H:%M:%S,%f", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S")


def now_sast(now: Any = None) -> datetime:
    """Return ``now`` as an aware SAST datetime (default: the wall clock)."""
    if now is None:
        return datetime.now(tz=SAST)
    if isinstance(now, (int, float)):
        return datetime.fromtimestamp(float(now), tz=SAST)
    if isinstance(now, datetime):
        if now.tzinfo is None:
            return now.replace(tzinfo=SAST)
        return now.astimezone(SAST)
    return datetime.fromisoformat(str(now)).astimezone(SAST)


def previous_day(now: Any = None) -> tuple[datetime, datetime]:
    """The previous SAST calendar day as an aware ``[start, end)`` window."""
    today = now_sast(now).replace(hour=0, minute=0, second=0, microsecond=0)
    start = today - timedelta(days=1)
    return start, today


def day_key(now: Any = None) -> str:
    """``YYYY-MM-DD`` for the reviewed (previous SAST) day."""
    return previous_day(now)[0].strftime("%Y-%m-%d")


def parse_ts(value: Any, *, assume: str = "sast") -> datetime | None:
    """Parse a timestamp into aware SAST, or ``None`` when it is not a timestamp.

    ``assume`` decides the zone for naive values: ``sast`` for local logs (the
    default) and ``utc`` for DB columns stored as naive UTC.
    """
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=SAST)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        parsed = None
        for fmt in _LOG_FORMATS:
            try:
                parsed = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
        if parsed is None:
            return None
    if parsed.tzinfo is None:
        zone = SAST if str(assume).lower() == "sast" else ZoneInfo("UTC")
        parsed = parsed.replace(tzinfo=zone)
    return parsed.astimezone(SAST)


def in_window(value: Any, window: tuple[datetime, datetime], *, assume: str = "sast") -> bool:
    ts = parse_ts(value, assume=assume)
    return ts is not None and window[0] <= ts < window[1]
