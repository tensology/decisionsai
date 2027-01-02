"""Remember user-supplied parameters across turns.

On 1 Jan the assistant repeatedly asked for a start date (4 January) that the
owner had already given. This module extracts dates and similar slots from
recent user messages and pins them into the current turn so the model does not
re-ask.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any, Iterable

PARAMETER_BLOCK_HEADER = "[USER PARAMETERS]"

_ISO_DATE_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
_DAY_MONTH_RE = re.compile(
    r"\b(?:the\s+)?(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?"
    r"(january|february|march|april|may|june|july|august|september|october|november|december)\b",
    re.IGNORECASE,
)
_MONTH_DAY_RE = re.compile(
    r"\b(january|february|march|april|may|june|july|august|september|october|november|december)"
    r"\s+(\d{1,2})(?:st|nd|rd|th)?\b",
    re.IGNORECASE,
)
_START_ON_DAY_RE = re.compile(
    r"\bstart(?:ing)?\s+on\s+(?:the\s+)?(\d{1,2})(?:st|nd|rd|th)?\b",
    re.IGNORECASE,
)
_MONTHS = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
}


def _infer_year(month: int, day: int, *, today: date | None = None) -> int:
    today = today or date.today()
    year = today.year
    try:
        candidate = date(year, month, day)
    except ValueError:
        return year
    if (today - candidate).days > 180:
        return year + 1
    return year


def extract_user_parameters(text: str, *, today: date | None = None) -> dict[str, str]:
    """Extract durable slots such as ``start_date`` from one user utterance."""
    raw = str(text or "")
    found: dict[str, str] = {}
    iso = _ISO_DATE_RE.search(raw)
    if iso:
        found["start_date"] = iso.group(1)
        return found
    day_month = _DAY_MONTH_RE.search(raw)
    if day_month:
        day = int(day_month.group(1))
        month = _MONTHS[day_month.group(2).lower()]
        year = _infer_year(month, day, today=today)
        try:
            found["start_date"] = date(year, month, day).isoformat()
            return found
        except ValueError:
            pass
    month_day = _MONTH_DAY_RE.search(raw)
    if month_day:
        month = _MONTHS[month_day.group(1).lower()]
        day = int(month_day.group(2))
        year = _infer_year(month, day, today=today)
        try:
            found["start_date"] = date(year, month, day).isoformat()
            return found
        except ValueError:
            pass
    start_day = _START_ON_DAY_RE.search(raw)
    if start_day:
        found["start_day"] = str(int(start_day.group(1)))
    return found


def merge_user_parameters(existing: dict[str, str] | None, incoming: dict[str, str] | None) -> dict[str, str]:
    """Later explicit values replace earlier ones; empty values never erase."""
    merged = dict(existing or {})
    for key, value in (incoming or {}).items():
        cleaned = str(value or "").strip()
        if cleaned:
            merged[str(key)] = cleaned
    # A full start_date supersedes a bare start_day.
    if merged.get("start_date") and "start_day" in merged:
        merged.pop("start_day", None)
    return merged


def collect_parameters_from_messages(
    messages: Iterable[dict[str, Any]] | None,
    *,
    today: date | None = None,
) -> dict[str, str]:
    """Walk user messages oldest-to-newest and keep the latest explicit slots."""
    remembered: dict[str, str] = {}
    for message in messages or []:
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if not isinstance(content, str):
            continue
        remembered = merge_user_parameters(
            remembered, extract_user_parameters(content, today=today)
        )
    return remembered


def format_user_parameters_block(params: dict[str, str] | None) -> str:
    if not params:
        return ""
    parts = [f"{key}={value}" for key, value in params.items() if str(value).strip()]
    if not parts:
        return ""
    return (
        f"{PARAMETER_BLOCK_HEADER} "
        + "; ".join(parts)
        + ". Use these values. Do not re-ask for parameters the user already gave."
    )


def inject_remembered_parameters(
    owner: Any,
    user_text: str,
    user_content: str,
    *,
    today: date | None = None,
) -> str:
    """Update owner memory from this utterance and pin the block onto the turn."""
    content = str(user_content or "")
    if PARAMETER_BLOCK_HEADER in content:
        return content
    remembered = dict(getattr(owner, "_remembered_user_parameters", {}) or {})
    remembered = merge_user_parameters(
        remembered, collect_parameters_from_messages(getattr(owner, "_messages", None), today=today)
    )
    remembered = merge_user_parameters(remembered, extract_user_parameters(user_text, today=today))
    setattr(owner, "_remembered_user_parameters", remembered)
    block = format_user_parameters_block(remembered)
    if not block:
        return content
    return f"{content.rstrip()}\n\n{block}"
