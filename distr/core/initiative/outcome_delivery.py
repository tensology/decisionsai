"""Durable delivery receipts for owner outcomes.

An outcome that was already spoken or sent must not be delivered again after a
restart, and must not repeat on the one-minute initiative tick. Receipts live
next to the database so a new process can see what the previous one delivered.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_FILE_ENV = "DECISIONS_OUTCOME_DELIVERY_FILE"
_LOCK = threading.Lock()


def _path() -> Path:
    override = os.environ.get(_FILE_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    from distr.core.paths import DB_DIR

    return Path(DB_DIR) / "initiative_outcome_delivery.json"


def outcome_key(*parts: Any) -> str:
    raw = "|".join(str(part or "").strip() for part in parts)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _load(path: Path) -> dict[str, float]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {str(k): float(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except Exception:
        return {}


def _seed_from_audit_locked(seen: dict[str, float]) -> dict[str, float]:
    """Import already-delivered own_progress rows from the outcome audit log."""
    try:
        from distr.core.paths import DB_DIR

        audit_path = Path(DB_DIR) / "logs" / "initiative_outcome_audit.jsonl"
        if not audit_path.is_file():
            return seen
        for line in audit_path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or row.get("delivered") is not True:
                continue
            text = str(row.get("text") or "")
            if not text:
                continue
            key = outcome_key(row.get("event") or row.get("kind") or "own_progress", row.get("progress_kind") or "", row.get("subject_id") or "", text)
            seen.setdefault(key, float(row.get("ts_epoch") or 0) or 1.0)
            seen.setdefault(outcome_key("delivered_text", text), 1.0)
            notice = str(row.get("notice_key") or "")
            if notice:
                seen.setdefault(f"notice:{notice}", 1.0)
    except Exception:
        logger.debug("Could not seed outcome delivery receipts from audit", exc_info=True)
    return seen


def already_delivered(key: str) -> bool:
    """True when this outcome key was recorded as delivered."""
    if not key:
        return False
    with _LOCK:
        path = _path()
        seen = _load(path)
        if key in seen:
            return True
        if os.environ.get(_FILE_ENV, "").strip():
            return False
        seeded = _seed_from_audit_locked(dict(seen))
        if seeded != seen:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps(seeded), encoding="utf-8")
                tmp.replace(path)
            except Exception:
                logger.debug("Could not persist seeded outcome delivery receipts", exc_info=True)
        return key in seeded


def record_delivered(key: str, *, now: float | None = None) -> None:
    """Persist that this outcome was delivered."""
    if not key:
        return
    stamp = time.time() if now is None else now
    path = _path()
    with _LOCK:
        seen = _load(path)
        seen[key] = stamp
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(seen), encoding="utf-8")
            tmp.replace(path)
        except Exception:
            logger.debug("Could not persist outcome delivery receipt", exc_info=True)


def claim_delivery(key: str) -> bool:
    """Return True only for the first delivery of ``key``. Later claims are no-ops."""
    if not key:
        return True
    with _LOCK:
        path = _path()
        seen = _load(path)
        if key in seen:
            return False
        seen[key] = time.time()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(seen), encoding="utf-8")
            tmp.replace(path)
        except Exception:
            logger.debug("Could not persist outcome delivery receipt", exc_info=True)
        return True


def reset_outcome_delivery_for_tests() -> None:
    path = _path()
    with _LOCK:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
