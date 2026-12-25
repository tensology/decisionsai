"""Living Project Invariant Graph (Stage F5 - Depth Axis).

Persists per-project domain business rules, fragile zones, and lessons learned
from past fixes, rollbacks, and human corrections in SQLite WAL so every future
Pre-Flight Acceptance Contract automatically inherits the right project invariants.
"""

from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path
from typing import Any


def default_invariants_db() -> Path:
    override = (os.environ.get("DECISIONS_INVARIANTS_DB") or "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return Path.home() / ".decisions" / "project_invariants.db"


class ProjectInvariantStore:
    """SQLite-backed living memory of per-project engineering invariants."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.path = Path(db_path).expanduser().resolve() if db_path else default_invariants_db()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), timeout=30.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS project_invariants (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_key TEXT NOT NULL,
                tag TEXT NOT NULL,
                rule TEXT NOT NULL,
                source TEXT NOT NULL,
                created_at REAL NOT NULL,
                UNIQUE(project_key, rule)
            )
            """
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "ProjectInvariantStore":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def record_invariant(self, project_key: str, rule: str, *, tag: str = "general", source: str = "verified_fix") -> None:
        clean_project = str(project_key or "").strip().lower()
        clean_rule = str(rule or "").strip()
        if not clean_project or not clean_rule:
            return
        self.conn.execute(
            """
            INSERT OR IGNORE INTO project_invariants(project_key, tag, rule, source, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (clean_project, str(tag or "general").strip().lower(), clean_rule, str(source or "verified_fix"), time.time()),
        )
        self.conn.commit()

    def relevant_invariants(self, project_key: str, *, prompt: str = "", limit: int = 5) -> list[str]:
        clean_project = str(project_key or "").strip().lower()
        rows = self.conn.execute(
            "SELECT tag, rule FROM project_invariants WHERE project_key = ? ORDER BY id DESC",
            (clean_project,),
        ).fetchall()
        prompt_l = str(prompt or "").lower()
        scored: list[tuple[int, str]] = []
        for row in rows:
            tag = str(row["tag"] or "")
            rule = str(row["rule"] or "")
            score = 2 if (tag and tag != "general" and tag in prompt_l) else 1
            scored.append((score, rule))
        scored.sort(key=lambda item: item[0], reverse=True)
        return [rule for _, rule in scored[: max(1, int(limit))]]
