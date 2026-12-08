"""Video production Kanban: which production stage each storyboard shot is in.

The production board (video / storyboard plans) shows storyboard shots as cards. The shots themselves live in the
plan's storyboard boards; only the stage of each card is stored here, in the settings database, keyed by plan
workspace, shot board item and shot key. Website Kanban tickets are untouched and never read or written here.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

STAGES: tuple[str, ...] = ("concept", "script", "storyboard", "generate", "review", "approved")
_SHOT_KEY = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ensure_table(db: Any) -> None:
    from sqlalchemy import text

    db.execute(text(
        "CREATE TABLE IF NOT EXISTS kanban_production_stages ("
        "workspace_id INTEGER NOT NULL, board_item_id INTEGER NOT NULL, shot_key TEXT NOT NULL, "
        "stage TEXT NOT NULL, generate_at TEXT, updated_at TEXT NOT NULL, "
        "PRIMARY KEY (workspace_id, board_item_id, shot_key))"
    ))


def list_stages(workspace_id: int) -> dict[str, dict[str, Any]]:
    """`"<board item id>:<shot key>"` -> {stage, generate_at, updated_at} for one plan workspace."""
    from sqlalchemy import text
    from distr.core.db import get_session

    with get_session() as db:
        _ensure_table(db)
        rows = db.execute(
            text("SELECT board_item_id, shot_key, stage, generate_at, updated_at FROM kanban_production_stages "
                 "WHERE workspace_id = :ws"),
            {"ws": int(workspace_id)},
        ).fetchall()
        return {f"{int(r[0])}:{r[1]}": {"stage": r[2], "generate_at": r[3] or "", "updated_at": r[4] or ""}
                for r in rows if r[2] in STAGES}


def set_stage(workspace_id: int, board_item_id: Any, shot_key: Any, stage: Any) -> dict[str, Any]:
    """Store one card's stage. Moving into Generate records when, so a later take can move it on to Review."""
    from sqlalchemy import text
    from distr.core.db import get_session

    if isinstance(board_item_id, bool) or not isinstance(board_item_id, int) or board_item_id <= 0:
        raise ValueError("board_id must be a positive whole number.")
    if not isinstance(shot_key, str) or not _SHOT_KEY.match(shot_key):
        raise ValueError("shot_key is not a valid shot id.")
    if stage not in STAGES:
        raise ValueError(f"stage must be one of: {', '.join(STAGES)}.")
    now = _utc_now()
    with get_session() as db:
        _ensure_table(db)
        prior = db.execute(
            text("SELECT stage, generate_at FROM kanban_production_stages "
                 "WHERE workspace_id = :ws AND board_item_id = :b AND shot_key = :k"),
            {"ws": int(workspace_id), "b": board_item_id, "k": shot_key},
        ).fetchone()
        generate_at = now if stage == "generate" and (not prior or prior[0] != "generate") else (prior[1] if prior else None)
        db.execute(
            text("INSERT INTO kanban_production_stages (workspace_id, board_item_id, shot_key, stage, generate_at, updated_at) "
                 "VALUES (:ws, :b, :k, :s, :g, :u) "
                 "ON CONFLICT(workspace_id, board_item_id, shot_key) DO UPDATE SET "
                 "stage = excluded.stage, generate_at = excluded.generate_at, updated_at = excluded.updated_at"),
            {"ws": int(workspace_id), "b": board_item_id, "k": shot_key, "s": stage, "g": generate_at, "u": now},
        )
        db.commit()
    return {"board_id": board_item_id, "shot_key": shot_key, "stage": stage, "generate_at": generate_at or "", "updated_at": now}
