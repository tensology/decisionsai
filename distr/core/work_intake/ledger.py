"""Durable Event-Sourced Work-Item Ledger (Stage W1).

Single source of truth for every work item's lifecycle across DecisionsAI:
  INTAKE -> SCOPED -> RUNNING -> VERIFYING -> DRAFT_READY -> APPROVED -> DELIVERED
  (with NEEDS_YOU as the explicit human-exception state).

Every transition is append-only, idempotency-keyed, and crash-safe so restarts
resume in-flight items from their exact last checkpoint with zero duplicate
side effects and zero ghost QA cards.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

STATES = (
    "INTAKE",
    "SCOPED",
    "RUNNING",
    "VERIFYING",
    "DRAFT_READY",
    "APPROVED",
    "DELIVERED",
    "NEEDS_YOU",
)

IN_FLIGHT_STATES = frozenset({"SCOPED", "RUNNING", "VERIFYING"})

ALLOWED_TRANSITIONS: dict[str | None, frozenset[str]] = {
    None: frozenset({"INTAKE"}),
    "INTAKE": frozenset({"SCOPED", "NEEDS_YOU"}),
    "SCOPED": frozenset({"RUNNING", "NEEDS_YOU"}),
    "RUNNING": frozenset({"RUNNING", "VERIFYING", "NEEDS_YOU"}),
    "VERIFYING": frozenset({"VERIFYING", "DRAFT_READY", "NEEDS_YOU"}),
    "DRAFT_READY": frozenset({"APPROVED", "NEEDS_YOU"}),
    "APPROVED": frozenset({"DELIVERED", "NEEDS_YOU"}),
    "NEEDS_YOU": frozenset({"SCOPED", "RUNNING", "VERIFYING"}),
    "DELIVERED": frozenset(),
}


class IllegalStateTransition(ValueError):
    """Raised when a caller attempts a state transition forbidden by the ledger."""


def default_ledger_path() -> Path:
    override = (os.environ.get("DECISIONS_WORK_LEDGER_DB") or "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return Path.home() / ".decisions" / "work_item_ledger.db"


class WorkItemLedger:
    """Append-only SQLite work-item state ledger."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.path = Path(db_path).expanduser().resolve() if db_path else default_ledger_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), timeout=30.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS work_item_events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                work_item_id TEXT NOT NULL,
                from_state TEXT,
                to_state TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                created_at REAL NOT NULL,
                UNIQUE(work_item_id, idempotency_key)
            )
            """
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_wie_item_seq ON work_item_events(work_item_id, seq)"
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "WorkItemLedger":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def current_state(self, work_item_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            """
            SELECT seq, work_item_id, from_state, to_state, idempotency_key, payload_json, created_at
            FROM work_item_events
            WHERE work_item_id = ?
            ORDER BY seq DESC
            LIMIT 1
            """,
            (str(work_item_id),),
        ).fetchone()
        if not row:
            return None
        return {
            "seq": int(row["seq"]),
            "work_item_id": row["work_item_id"],
            "from_state": row["from_state"],
            "state": row["to_state"],
            "idempotency_key": row["idempotency_key"],
            "payload": json.loads(row["payload_json"] or "{}"),
            "created_at": float(row["created_at"]),
        }

    def history(self, work_item_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT seq, work_item_id, from_state, to_state, idempotency_key, payload_json, created_at
            FROM work_item_events
            WHERE work_item_id = ?
            ORDER BY seq ASC
            """,
            (str(work_item_id),),
        ).fetchall()
        return [
            {
                "seq": int(r["seq"]),
                "work_item_id": r["work_item_id"],
                "from_state": r["from_state"],
                "state": r["to_state"],
                "idempotency_key": r["idempotency_key"],
                "payload": json.loads(r["payload_json"] or "{}"),
                "created_at": float(r["created_at"]),
            }
            for r in rows
        ]

    def append_event(
        self,
        work_item_id: str,
        to_state: str,
        *,
        idempotency_key: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Atomically append a validated state transition. Deduplicates on idempotency_key."""
        wid = str(work_item_id).strip()
        target = str(to_state).strip().upper()
        ikey = str(idempotency_key).strip()
        if not wid or not ikey:
            raise ValueError("work_item_id and idempotency_key are required.")
        if target not in STATES:
            raise IllegalStateTransition(f"Unknown state {target!r}.")

        existing = self.conn.execute(
            """
            SELECT seq, work_item_id, from_state, to_state, idempotency_key, payload_json, created_at
            FROM work_item_events
            WHERE work_item_id = ? AND idempotency_key = ?
            """,
            (wid, ikey),
        ).fetchone()
        if existing:
            return {
                "seq": int(existing["seq"]),
                "work_item_id": existing["work_item_id"],
                "from_state": existing["from_state"],
                "state": existing["to_state"],
                "idempotency_key": existing["idempotency_key"],
                "payload": json.loads(existing["payload_json"] or "{}"),
                "created_at": float(existing["created_at"]),
                "deduplicated": True,
            }

        cur = self.current_state(wid)
        prev = cur["state"] if cur else None
        allowed = ALLOWED_TRANSITIONS.get(prev, frozenset())
        if target not in allowed:
            raise IllegalStateTransition(
                f"Cannot transition work item {wid!r} from {prev!r} to {target!r}."
            )

        now = time.time()
        pjson = json.dumps(payload or {}, sort_keys=True, default=str)
        cursor = self.conn.execute(
            """
            INSERT INTO work_item_events(work_item_id, from_state, to_state, idempotency_key, payload_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (wid, prev, target, ikey, pjson, now),
        )
        self.conn.commit()
        return {
            "seq": int(cursor.lastrowid),
            "work_item_id": wid,
            "from_state": prev,
            "state": target,
            "idempotency_key": ikey,
            "payload": payload or {},
            "created_at": now,
            "deduplicated": False,
        }

    def resume_in_flight_items(self) -> list[dict[str, Any]]:
        """Return all work items currently in SCOPED, RUNNING, or VERIFYING for crash recovery."""
        rows = self.conn.execute(
            """
            SELECT e.seq, e.work_item_id, e.from_state, e.to_state, e.idempotency_key, e.payload_json, e.created_at
            FROM work_item_events e
            INNER JOIN (
                SELECT work_item_id, MAX(seq) AS max_seq
                FROM work_item_events
                GROUP BY work_item_id
            ) latest ON e.work_item_id = latest.work_item_id AND e.seq = latest.max_seq
            WHERE e.to_state IN ('SCOPED', 'RUNNING', 'VERIFYING')
            ORDER BY e.seq ASC
            """
        ).fetchall()
        return [
            {
                "seq": int(r["seq"]),
                "work_item_id": r["work_item_id"],
                "state": r["to_state"],
                "checkpoint": json.loads(r["payload_json"] or "{}"),
                "created_at": float(r["created_at"]),
            }
            for r in rows
        ]
