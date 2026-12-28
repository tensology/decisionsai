"""Telegram Mobile Life utilities: vCard (.vcf), Calendar (.ics), Receipt Expense Ledger, and 60s Mobile Safety Gate."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import threading
import time
from typing import Any, Optional
import uuid


def _ics_escape(text: str) -> str:
    return (
        str(text or "")
        .replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\n", "\\n")
    )


def build_vcard(
    *,
    full_name: str,
    phone: str = "",
    email: str = "",
    org: str = "",
    title: str = "",
    address: str = "",
    output_path: Optional[Path | str] = None,
) -> tuple[str, Optional[Path]]:
    """Build an RFC 3.0 vCard string and optionally write it to ``output_path``."""
    name = (full_name or "Contact").strip()
    parts = name.split(" ", 1)
    first = parts[0]
    last = parts[1] if len(parts) > 1 else ""
    lines = [
        "BEGIN:VCARD",
        "VERSION:3.0",
        f"N:{last};{first};;;",
        f"FN:{name}",
    ]
    if org.strip():
        lines.append(f"ORG:{org.strip()}")
    if title.strip():
        lines.append(f"TITLE:{title.strip()}")
    if phone.strip():
        lines.append(f"TEL;TYPE=CELL:{phone.strip()}")
    if email.strip():
        lines.append(f"EMAIL;TYPE=INTERNET:{email.strip()}")
    if address.strip():
        lines.append(f"ADR;TYPE=WORK:;;{address.strip()};;;;")
    lines.append("END:VCARD")
    content = "\r\n".join(lines) + "\r\n"

    written: Optional[Path] = None
    if output_path is not None:
        written = Path(output_path).expanduser()
        written.parent.mkdir(parents=True, exist_ok=True)
        written.write_text(content, encoding="utf-8")
    return content, written


def build_ics_invite(
    *,
    summary: str,
    start_dt: datetime,
    end_dt: datetime,
    location: str = "",
    description: str = "",
    output_path: Optional[Path | str] = None,
) -> tuple[str, Optional[Path]]:
    """Build an RFC 5545 ``.ics`` calendar invite and optionally write it to ``output_path``."""
    def _fmt(dt: datetime) -> str:
        utc = dt.astimezone(timezone.utc) if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
        return utc.strftime("%Y%m%dT%H%M%SZ")

    now_utc = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    uid = f"{uuid.uuid4().hex}@decisions.tensology.com"
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//DecisionsAI//Telegram Mobile OS//EN",
        "BEGIN:VEVENT",
        f"UID:{uid}",
        f"DTSTAMP:{now_utc}",
        f"DTSTART:{_fmt(start_dt)}",
        f"DTEND:{_fmt(end_dt)}",
        f"SUMMARY:{_ics_escape(summary)}",
    ]
    if location.strip():
        lines.append(f"LOCATION:{_ics_escape(location)}")
    if description.strip():
        lines.append(f"DESCRIPTION:{_ics_escape(description)}")
    lines.extend(["END:VEVENT", "END:VCALENDAR"])
    content = "\r\n".join(lines) + "\r\n"

    written: Optional[Path] = None
    if output_path is not None:
        written = Path(output_path).expanduser()
        written.parent.mkdir(parents=True, exist_ok=True)
        written.write_text(content, encoding="utf-8")
    return content, written


def append_receipt_to_sheet(
    xlsx_path: Path | str,
    *,
    vendor: str,
    date_str: str,
    total: float,
    vat: float = 0.0,
    category: str = "General",
    currency: str = "ZAR",
    notes: str = "",
) -> dict[str, Any]:
    """Append a parsed receipt row to an Excel expense ledger and return the running month total."""
    import openpyxl

    path = Path(xlsx_path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file():
        wb = openpyxl.load_workbook(path)
        ws = wb.active
    else:
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Expenses"
        ws.append(["Date", "Vendor", "Category", "Currency", "VAT", "Total", "Notes"])

    ws.append([
        str(date_str).strip(),
        str(vendor).strip(),
        str(category).strip() or "General",
        str(currency).strip() or "ZAR",
        round(float(vat), 2),
        round(float(total), 2),
        str(notes).strip(),
    ])
    wb.save(path)

    month_prefix = str(date_str).strip()[:7]
    month_total = 0.0
    row_count = 0
    for row in ws.iter_rows(min_row=2, values_only=True):
        if not row or len(row) < 6:
            continue
        row_count += 1
        r_date = str(row[0] or "")
        r_total = float(row[5] or 0.0)
        if not month_prefix or r_date.startswith(month_prefix):
            month_total += r_total

    return {
        "ok": True,
        "path": str(path),
        "rows": row_count,
        "month": month_prefix,
        "month_total": round(month_total, 2),
        "currency": currency,
    }


@dataclass(frozen=True)
class PendingMobileAction:
    token: str
    action_label: str
    payload: dict[str, Any]
    expires_mono: float


class MobileConfirmationStore:
    """Single-use, 60-second expiring confirmation store for sensitive Telegram inline buttons."""

    def __init__(self, *, default_ttl_s: float = 60.0, clock=time.monotonic) -> None:
        self.default_ttl_s = max(5.0, float(default_ttl_s))
        self._clock = clock
        self._lock = threading.Lock()
        self._pending: dict[str, PendingMobileAction] = {}

    def propose(self, action_label: str, payload: dict[str, Any], *, ttl_s: Optional[float] = None) -> tuple[str, dict[str, Any]]:
        tok = uuid.uuid4().hex[:12]
        exp = float(self._clock()) + (self.default_ttl_s if ttl_s is None else max(1.0, float(ttl_s)))
        with self._lock:
            self._pending[tok] = PendingMobileAction(
                token=tok,
                action_label=str(action_label),
                payload=dict(payload),
                expires_mono=exp,
            )
        markup = {
            "inline_keyboard": [
                [
                    {"text": f"Confirm: {action_label[:24]}", "callback_data": f"mobconfirm:ok:{tok}"},
                    {"text": "Cancel", "callback_data": f"mobconfirm:cancel:{tok}"},
                ]
            ]
        }
        return tok, markup

    def consume(self, token: str) -> Optional[PendingMobileAction]:
        """Atomically consume a valid, unexpired confirmation token. Returns None if expired/unknown/replayed."""
        now = float(self._clock())
        with self._lock:
            item = self._pending.pop(str(token), None)
        if item is None or now > item.expires_mono:
            return None
        return item

    def cancel(self, token: str) -> bool:
        with self._lock:
            return self._pending.pop(str(token), None) is not None


mobile_confirmation_store = MobileConfirmationStore()

__all__ = [
    "MobileConfirmationStore",
    "PendingMobileAction",
    "append_receipt_to_sheet",
    "build_ics_invite",
    "build_vcard",
    "mobile_confirmation_store",
]
