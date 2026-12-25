"""Audit export, key fingerprint and retention metadata for Trust Receipts."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any

from .receipts import GENESIS_HASH, ledger_path, load_receipts, signing_key, verify_receipt_chain


def signing_key_fingerprint() -> str:
    return hashlib.sha256(signing_key()).hexdigest()[:16]


def receipt_retention_days() -> int:
    import os

    raw = os.environ.get("DECISIONS_TRUST_RETENTION_DAYS", "").strip()
    if raw.isdigit():
        return max(1, int(raw))
    try:
        from distr.core.settings import load_settings_from_db

        value = (load_settings_from_db() or {}).get("trust_receipt_retention_days", 365)
        return max(1, int(value))
    except Exception:
        return 365


def export_audit_bundle(*, work_item_id: str | None = None, since: str | None = None) -> dict[str, Any]:
    receipts = load_receipts(work_item_id=work_item_id)
    if since:
        try:
            cutoff = datetime.fromisoformat(str(since).replace("Z", "+00:00"))
            if cutoff.tzinfo is None:
                cutoff = cutoff.replace(tzinfo=timezone.utc)
            filtered = []
            for row in receipts:
                try:
                    ts = datetime.fromisoformat(str(row.get("created_at") or "").replace("Z", "+00:00"))
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=timezone.utc)
                    if ts >= cutoff:
                        filtered.append(row)
                except ValueError:
                    continue
            receipts = filtered
        except ValueError:
            pass
    chain = verify_receipt_chain()
    return {
        "schema": 1,
        "exported_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "ledger": str(ledger_path()),
        "signing_key_fingerprint": signing_key_fingerprint(),
        "retention_days": receipt_retention_days(),
        "chain": chain,
        "count": len(receipts),
        "receipts": receipts,
    }


def receipts_expired(*, now: datetime | None = None) -> list[dict[str, Any]]:
    """Return IDs older than retention; callers can archive before pruning."""
    moment = now or datetime.now(timezone.utc)
    cutoff = moment - timedelta(days=receipt_retention_days())
    expired = []
    for row in load_receipts():
        try:
            ts = datetime.fromisoformat(str(row.get("created_at") or "").replace("Z", "+00:00"))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if ts < cutoff:
            expired.append({"receipt_id": row.get("receipt_id"), "created_at": row.get("created_at")})
    return expired


# ------------------------------------------------------------------ mutation audit


def mutation_audit_path():
    from pathlib import Path

    from .receipts import trust_root

    return trust_root() / "audit" / "mutations.jsonl"


def log_mutation_event(event: str, payload: dict) -> dict:
    """Append one mutation-lifecycle audit line (propose/confirm/reject)."""
    import json
    from datetime import datetime, timezone
    from pathlib import Path

    path = Path(mutation_audit_path())
    record = {
        "ts": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "event": str(event or "event")[:40],
        **(payload if isinstance(payload, dict) else {"value": payload}),
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, default=str, sort_keys=True) + "\n")
        if path.stat().st_size > 1024 * 1024:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-2000:]
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError:
        pass
    return record


def load_mutation_audit(limit: int = 100) -> list[dict]:
    import json
    from pathlib import Path

    path = Path(mutation_audit_path())
    if not path.is_file():
        return []
    rows = []
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                rows.append(row)
    except OSError:
        return []
    return rows[-max(1, int(limit)):]


def verify_audit_bundle_offline(bundle: dict) -> dict:
    """Verify an exported audit bundle without touching the local ledger or key store."""
    from .receipts import verify_chain_offline

    receipts = (bundle or {}).get("receipts") if isinstance(bundle, dict) else None
    receipts = receipts if isinstance(receipts, list) else []
    chain = verify_chain_offline(receipts)
    errors = list(chain.get("errors") or [])
    declared = ((bundle or {}).get("chain") or {}) if isinstance(bundle, dict) else {}
    if declared:
        if declared.get("head") and declared.get("head") != chain.get("head"):
            errors.append("declared head does not match replayed chain head")
        if declared.get("count") is not None and int(declared["count"]) != int(chain.get("count") or 0):
            errors.append("declared count does not match replayed receipt count")
    return {"ok": not errors, "count": chain.get("count"), "head": chain.get("head"), "errors": errors}
