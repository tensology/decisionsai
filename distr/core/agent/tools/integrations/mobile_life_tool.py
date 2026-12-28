"""``mobile_life`` tool - Generate .vcf contact cards, .ics calendar invites, and append receipts to an expense ledger."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import time
from typing import Any, Literal, Optional

from langchain.tools import BaseTool
from pydantic import BaseModel, Field

from distr.core.integrations.telegram.life_sniffers import (
    append_receipt_to_sheet,
    build_ics_invite,
    build_vcard,
)


class MobileLifeInput(BaseModel):
    action: Literal["vcard", "ics", "receipt"] = Field(
        description="'vcard' creates a tappable .vcf contact, 'ics' creates a .ics calendar invite, 'receipt' logs an expense row to DecisionsExpenses.xlsx."
    )
    # vCard fields
    full_name: Optional[str] = Field(default=None, description="Contact full name (for action='vcard').")
    phone: str = Field(default="", description="Phone number (for action='vcard').")
    email: str = Field(default="", description="Email address (for action='vcard').")
    org: str = Field(default="", description="Company/organization (for action='vcard').")
    title: str = Field(default="", description="Job title (for action='vcard').")
    address: str = Field(default="", description="Street address (for action='vcard').")
    # ICS fields
    summary: Optional[str] = Field(default=None, description="Calendar event title (for action='ics').")
    start_iso: Optional[str] = Field(default=None, description="ISO-8601 start datetime (for action='ics').")
    end_iso: Optional[str] = Field(default=None, description="ISO-8601 end datetime (defaults to start + 1 hour).")
    location: str = Field(default="", description="Event location (for action='ics').")
    description: str = Field(default="", description="Event notes (for action='ics').")
    # Receipt fields
    vendor: Optional[str] = Field(default=None, description="Merchant/vendor name (for action='receipt').")
    date_str: Optional[str] = Field(default=None, description="YYYY-MM-DD receipt date (for action='receipt').")
    total: Optional[float] = Field(default=None, description="Total amount (for action='receipt').")
    vat: float = Field(default=0.0, description="VAT/tax amount (for action='receipt').")
    category: str = Field(default="General", description="Expense category (for action='receipt').")
    currency: str = Field(default="ZAR", description="Currency code (default ZAR).")
    ledger_path: Optional[str] = Field(default=None, description="Optional custom .xlsx expense ledger path.")
    output_path: Optional[str] = Field(default=None, description="Optional output path for .vcf or .ics.")


class MobileLifeTool(BaseTool):
    """Create tappable .vcf contacts, .ics calendar invites, or log receipts to an Excel ledger."""

    name: str = "mobile_life"
    description: str = (
        "Generate a tappable .vcf contact card (action='vcard'), an .ics calendar invite (action='ics'), "
        "or append a parsed receipt/invoice row to ~/Documents/DecisionsExpenses.xlsx (action='receipt') "
        "for instant mobile delivery over Telegram."
    )
    args_schema: type[BaseModel] = MobileLifeInput

    def _run(self, action: Literal["vcard", "ics", "receipt"], **kwargs: Any) -> str:
        out_dir = Path(tempfile.gettempdir()) / "decisions_ai_telegram"
        out_dir.mkdir(parents=True, exist_ok=True)
        stamp = int(time.time() * 1000)

        if action == "vcard":
            dest = kwargs.get("output_path") or (out_dir / f"contact_{stamp}.vcf")
            _txt, path = build_vcard(
                full_name=str(kwargs.get("full_name") or "Contact"),
                phone=str(kwargs.get("phone") or ""),
                email=str(kwargs.get("email") or ""),
                org=str(kwargs.get("org") or ""),
                title=str(kwargs.get("title") or ""),
                address=str(kwargs.get("address") or ""),
                output_path=dest,
            )
            return json.dumps({"ok": True, "action": "vcard", "path": str(path)}, ensure_ascii=False)

        if action == "ics":
            start_raw = str(kwargs.get("start_iso") or "").strip()
            start_dt = datetime.fromisoformat(start_raw) if start_raw else datetime.now(timezone.utc)
            end_raw = str(kwargs.get("end_iso") or "").strip()
            end_dt = datetime.fromisoformat(end_raw) if end_raw else (start_dt + timedelta(hours=1))
            dest = kwargs.get("output_path") or (out_dir / f"invite_{stamp}.ics")
            _txt, path = build_ics_invite(
                summary=str(kwargs.get("summary") or "Event"),
                start_dt=start_dt,
                end_dt=end_dt,
                location=str(kwargs.get("location") or ""),
                description=str(kwargs.get("description") or ""),
                output_path=dest,
            )
            return json.dumps({"ok": True, "action": "ics", "path": str(path)}, ensure_ascii=False)

        ledger = kwargs.get("ledger_path") or (Path.home() / "Documents" / "DecisionsExpenses.xlsx")
        res = append_receipt_to_sheet(
            ledger,
            vendor=str(kwargs.get("vendor") or "Unknown"),
            date_str=str(kwargs.get("date_str") or datetime.now().strftime("%Y-%m-%d")),
            total=float(kwargs.get("total") or 0.0),
            vat=float(kwargs.get("vat") or 0.0),
            category=str(kwargs.get("category") or "General"),
            currency=str(kwargs.get("currency") or "ZAR"),
        )
        return json.dumps(res, ensure_ascii=False)


__all__ = ["MobileLifeInput", "MobileLifeTool"]
