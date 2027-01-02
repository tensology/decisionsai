"""Durable resume journal for work interrupted by quit, crash, or kill.

Every resumable unit writes a checkpoint: owner, last completed step, inputs
needed to continue, attempt count, and pending external side effects with
idempotency keys. Startup recovery reads this journal. The stale-owner
reconciler only finalizes units that recovery declined.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_LOCK = threading.Lock()

KINDS = (
    "workflow_run",
    "development_execution",
    "swarm",
    "lane",
    "subagent",
    "job",
    "automation_run",
)


def _db_path() -> Path:
    from distr.core.paths import DB_DIR

    return Path(DB_DIR) / "settings.db"


def _connect() -> sqlite3.Connection:
    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS resume_ledger (
            kind TEXT NOT NULL,
            unit_id TEXT NOT NULL,
            owner TEXT NOT NULL DEFAULT '',
            checkpoint TEXT NOT NULL DEFAULT '',
            inputs_json TEXT NOT NULL DEFAULT '{}',
            attempts INTEGER NOT NULL DEFAULT 0,
            side_effects_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'checkpoint',
            reason TEXT NOT NULL DEFAULT '',
            interrupted_at TEXT,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (kind, unit_id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS resume_side_effects (
            idempotency_key TEXT PRIMARY KEY,
            channel TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL,
            receipt TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS resume_control (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )
    return conn


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def checkpoint(
    kind: str,
    unit_id: str | int,
    *,
    owner: str = "",
    checkpoint: str = "",
    inputs: dict[str, Any] | None = None,
    attempts: int = 0,
    side_effects: list[dict[str, Any]] | None = None,
    status: str = "checkpoint",
    reason: str = "",
    interrupted_at: str | None = None,
) -> dict[str, Any]:
    """Write or replace one resume checkpoint. Safe to call repeatedly."""
    if kind not in KINDS:
        raise ValueError(f"Unknown resume kind: {kind}")
    row = {
        "kind": kind,
        "unit_id": str(unit_id),
        "owner": str(owner or ""),
        "checkpoint": str(checkpoint or ""),
        "inputs": dict(inputs or {}),
        "attempts": max(0, int(attempts or 0)),
        "side_effects": list(side_effects or []),
        "status": str(status or "checkpoint"),
        "reason": str(reason or ""),
        "interrupted_at": interrupted_at,
        "updated_at": _now_iso(),
    }
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                """
                INSERT INTO resume_ledger (
                    kind, unit_id, owner, checkpoint, inputs_json, attempts,
                    side_effects_json, status, reason, interrupted_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(kind, unit_id) DO UPDATE SET
                    owner=excluded.owner,
                    checkpoint=excluded.checkpoint,
                    inputs_json=excluded.inputs_json,
                    attempts=excluded.attempts,
                    side_effects_json=excluded.side_effects_json,
                    status=excluded.status,
                    reason=excluded.reason,
                    interrupted_at=excluded.interrupted_at,
                    updated_at=excluded.updated_at
                """,
                (
                    row["kind"], row["unit_id"], row["owner"], row["checkpoint"],
                    json.dumps(row["inputs"], default=str), row["attempts"],
                    json.dumps(row["side_effects"], default=str), row["status"],
                    row["reason"], row["interrupted_at"], row["updated_at"],
                ),
            )
            conn.commit()
        finally:
            conn.close()
    return row


def get_entry(kind: str, unit_id: str | int) -> dict[str, Any] | None:
    with _LOCK:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT * FROM resume_ledger WHERE kind = ? AND unit_id = ?",
                (kind, str(unit_id)),
            ).fetchone()
        finally:
            conn.close()
    return _row_to_entry(row) if row else None


def list_entries(*, status: str | None = None) -> list[dict[str, Any]]:
    with _LOCK:
        conn = _connect()
        try:
            if status:
                rows = conn.execute(
                    "SELECT * FROM resume_ledger WHERE status = ? ORDER BY updated_at",
                    (status,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM resume_ledger ORDER BY updated_at").fetchall()
        finally:
            conn.close()
    return [_row_to_entry(row) for row in rows]


def mark_status(kind: str, unit_id: str | int, status: str, *, reason: str = "") -> None:
    entry = get_entry(kind, unit_id) or {
        "owner": "",
        "checkpoint": "",
        "inputs": {},
        "attempts": 0,
        "side_effects": [],
        "interrupted_at": _now_iso(),
    }
    checkpoint(
        kind,
        unit_id,
        owner=entry.get("owner") or "",
        checkpoint=entry.get("checkpoint") or "",
        inputs=entry.get("inputs") or {},
        attempts=int(entry.get("attempts") or 0),
        side_effects=entry.get("side_effects") or [],
        status=status,
        reason=reason,
        interrupted_at=entry.get("interrupted_at") or _now_iso(),
    )


def claim_side_effect(idempotency_key: str, *, channel: str = "") -> str:
    """Return send, already_sent, or unknown for one external effect.

    A completed receipt means the send already happened. A claimed key with no
    receipt is unknown, so the caller must ask the user instead of sending again.
    """
    key = str(idempotency_key or "").strip()
    if not key:
        return "unknown"
    now = _now_iso()
    with _LOCK:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT status, receipt FROM resume_side_effects WHERE idempotency_key = ?",
                (key,),
            ).fetchone()
            if row is None:
                conn.execute(
                    """
                    INSERT INTO resume_side_effects (idempotency_key, channel, status, receipt, updated_at)
                    VALUES (?, ?, 'claimed', '', ?)
                    """,
                    (key, channel, now),
                )
                conn.commit()
                return "send"
            status = str(row["status"] or "")
            receipt = str(row["receipt"] or "")
            if status == "completed" and receipt:
                return "already_sent"
            return "unknown"
        finally:
            conn.close()


def complete_side_effect(idempotency_key: str, receipt: str) -> None:
    key = str(idempotency_key or "").strip()
    if not key:
        return
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                """
                INSERT INTO resume_side_effects (idempotency_key, channel, status, receipt, updated_at)
                VALUES (?, '', 'completed', ?, ?)
                ON CONFLICT(idempotency_key) DO UPDATE SET
                    status='completed', receipt=excluded.receipt, updated_at=excluded.updated_at
                """,
                (key, str(receipt or "sent"), _now_iso()),
            )
            conn.commit()
        finally:
            conn.close()


def side_effect_receipt(idempotency_key: str) -> dict[str, Any] | None:
    with _LOCK:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT * FROM resume_side_effects WHERE idempotency_key = ?",
                (str(idempotency_key or ""),),
            ).fetchone()
        finally:
            conn.close()
    if row is None:
        return None
    return {key: row[key] for key in row.keys()}


def control_get(key: str, default: str = "") -> str:
    with _LOCK:
        conn = _connect()
        try:
            row = conn.execute("SELECT value FROM resume_control WHERE key = ?", (key,)).fetchone()
        finally:
            conn.close()
    return str(row["value"]) if row else default


def control_set(key: str, value: str) -> None:
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                """
                INSERT INTO resume_control (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value
                """,
                (key, str(value)),
            )
            conn.commit()
        finally:
            conn.close()


def _row_to_entry(row: sqlite3.Row) -> dict[str, Any]:
    try:
        inputs = json.loads(row["inputs_json"] or "{}")
    except (TypeError, ValueError):
        inputs = {}
    try:
        effects = json.loads(row["side_effects_json"] or "[]")
    except (TypeError, ValueError):
        effects = []
    return {
        "kind": row["kind"],
        "unit_id": row["unit_id"],
        "owner": row["owner"],
        "checkpoint": row["checkpoint"],
        "inputs": inputs if isinstance(inputs, dict) else {},
        "attempts": int(row["attempts"] or 0),
        "side_effects": effects if isinstance(effects, list) else [],
        "status": row["status"],
        "reason": row["reason"],
        "interrupted_at": row["interrupted_at"],
        "updated_at": row["updated_at"],
    }
