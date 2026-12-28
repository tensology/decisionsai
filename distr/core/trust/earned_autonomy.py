"""Earned Autonomy Trust Engine (Stage F5 - Depth Axis).

Computes a live trust score (0-100) per (project_key, task_class) from real
historical outcomes: verified passes, blind-verifier catches, rollbacks, and
human edits on reply drafts. High-trust routine task classes earn streamlined
execution; a single regression or rollback immediately ratchets rigor back up.
"""

from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path
from typing import Any

from .relay_learning import LearningLedger


def default_trust_db() -> Path:
    override = (os.environ.get("DECISIONS_TRUST_SCORE_DB") or "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return Path.home() / ".decisions" / "earned_autonomy.db"


class EarnedAutonomyStore(LearningLedger):
    """Rolling per-(project, task_class) trust ledger."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.path = Path(db_path).expanduser().resolve() if db_path else default_trust_db()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), timeout=30.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS trust_outcomes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_key TEXT NOT NULL,
                task_class TEXT NOT NULL,
                passed INTEGER NOT NULL,
                rolled_back INTEGER NOT NULL DEFAULT 0,
                blind_caught INTEGER NOT NULL DEFAULT 0,
                draft_edit_ratio REAL NOT NULL DEFAULT 0.0,
                created_at REAL NOT NULL
            )
            """
        )
        self.conn.commit()
        self.init_learning()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "EarnedAutonomyStore":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def record_outcome(
        self,
        project_key: str,
        task_class: str,
        *,
        passed: bool,
        rolled_back: bool = False,
        blind_caught: bool = False,
        draft_edit_ratio: float = 0.0,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO trust_outcomes(project_key, task_class, passed, rolled_back, blind_caught, draft_edit_ratio, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(project_key or "").strip().lower(),
                str(task_class or "general").strip().lower(),
                1 if passed else 0,
                1 if rolled_back else 0,
                1 if blind_caught else 0,
                max(0.0, min(1.0, float(draft_edit_ratio))),
                time.time(),
            ),
        )
        self.conn.commit()

    def trust_profile(self, project_key: str, task_class: str, *, window: int = 20) -> dict[str, Any]:
        rows = self.conn.execute(
            """
            SELECT passed, rolled_back, blind_caught, draft_edit_ratio
            FROM trust_outcomes
            WHERE project_key = ? AND task_class = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (str(project_key or "").strip().lower(), str(task_class or "general").strip().lower(), int(window)),
        ).fetchall()
        if not rows:
            return {"score": 50, "autonomy_mode": "strict", "samples": 0, "require_shadow_replay": True}

        total = len(rows)
        passes = sum(int(r["passed"]) for r in rows)
        rollbacks = sum(int(r["rolled_back"]) for r in rows)
        blind_catches = sum(int(r["blind_caught"]) for r in rows)
        avg_edit = sum(float(r["draft_edit_ratio"]) for r in rows) / total

        score = int(round((passes / total) * 100 - rollbacks * 35 - blind_catches * 15 - avg_edit * 20))
        score = max(0, min(100, score))

        # Any recent rollback or blind-verifier catch forces strict rigor
        if rollbacks > 0 or blind_catches > 0 or total < 5 or score < 85:
            mode = "strict"
            require_shadow = True
        else:
            mode = "streamlined"
            require_shadow = False

        return {
            "score": score,
            "autonomy_mode": mode,
            "samples": total,
            "rollbacks": rollbacks,
            "blind_catches": blind_catches,
            "require_shadow_replay": require_shadow,
        }
