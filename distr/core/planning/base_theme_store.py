"""Per-workspace Base Template, global widget defaults, and widget-linked sticky notes.

Persists project-level visual tokens (brand colors, font, header/footer shell,
and global input label style: above | legend-in-border | left-of-control | placeholder)
plus per-page widget-linked sticky notes in SQLite so every Pencil page inherits them
and the AI receives exact implementation context.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

DEFAULT_BASE_THEME: dict[str, Any] = {
    "primary_color": "#7c3aed",
    "secondary_color": "#2563eb",
    "bg_color": "#f8fafc",
    "surface_color": "#ffffff",
    "text_color": "#0f172a",
    "font_family": "Inter, -apple-system, BlinkMacSystemFont, sans-serif",
    "input_label_style": "above",  # above | legend-in-border | left-of-control | placeholder
    "show_header": True,
    "show_footer": True,
    "sticky_notes": [],  # [{id, page, widget_id, text}]
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ensure_table(db: Any) -> None:
    from sqlalchemy import text
    db.execute(text(
        "CREATE TABLE IF NOT EXISTS plan_base_themes ("
        "workspace_id INTEGER PRIMARY KEY, payload TEXT NOT NULL, updated_at TEXT NOT NULL)"
    ))


def get_base_theme(workspace_id: int) -> dict[str, Any]:
    from sqlalchemy import text
    from distr.core.db import get_session

    merged = dict(DEFAULT_BASE_THEME)
    with get_session() as db:
        _ensure_table(db)
        row = db.execute(
            text("SELECT payload FROM plan_base_themes WHERE workspace_id = :ws"),
            {"ws": int(workspace_id)},
        ).fetchone()
        if row and row[0]:
            try:
                saved = json.loads(row[0])
                if isinstance(saved, dict):
                    merged.update(saved)
            except Exception:
                pass
    merged["workspace_id"] = int(workspace_id)
    return merged


def save_base_theme(workspace_id: int, updates: dict[str, Any]) -> dict[str, Any]:
    from sqlalchemy import text
    from distr.core.db import get_session

    current = get_base_theme(workspace_id)
    allowed_styles = {"above", "legend-in-border", "left-of-control", "placeholder"}
    for key in (
        "primary_color", "secondary_color", "bg_color", "surface_color",
        "text_color", "font_family", "show_header", "show_footer", "sticky_notes",
    ):
        if key in (updates or {}):
            current[key] = updates[key]
    if "input_label_style" in (updates or {}) and updates["input_label_style"] in allowed_styles:
        current["input_label_style"] = updates["input_label_style"]

    with get_session() as db:
        _ensure_table(db)
        db.execute(
            text(
                "INSERT INTO plan_base_themes (workspace_id, payload, updated_at) "
                "VALUES (:ws, :payload, :updated) "
                "ON CONFLICT(workspace_id) DO UPDATE SET payload = excluded.payload, updated_at = excluded.updated_at"
            ),
            {"ws": int(workspace_id), "payload": json.dumps(current), "updated": _utc_now()},
        )
        db.commit()
    return current
