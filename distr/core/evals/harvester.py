"""Harvest real agent mistakes from DecisionsAI conversation history into anonymized eval cases."""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from distr.core.evals.readability import detect_repetition_loop, grade_response


_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PATH_RE = re.compile(r"(?:/Users/[A-Za-z0-9._-]+(?:/[^\s'\",)]+)*|/var/www/[^\s'\",)]+|~/[^\s'\",)]+)")
_PHONE_RE = re.compile(r"\+?\d[\d\s\-()]{8,}\d")
_TOKEN_RE = re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|eyJ[A-Za-z0-9_-]{16,}\.[A-Za-z0-9._-]+)\b")
_AMNESIA_RESP_RE = re.compile(
    r"(?:what\s+do\s+you\s+want\s+me\s+to\s+do\s+with|anything\s+in\s+particular\s+you\s+want\s+me\s+to\s+do)",
    re.IGNORECASE,
)
_FRUSTRATION_USER_RE = re.compile(
    r"\b(?:i\s+just\s+(?:fucking\s+)?told\s+you|wrong\s+image|transcription\s+(?:fucked|messed)|doesn't\s+know\s+what)\b",
    re.IGNORECASE,
)


def anonymize_text(text: str, *, limit: int = 320) -> str:
    """Strip secrets, emails, phone numbers, and local filesystem paths before exporting fixtures."""
    raw = str(text or "").strip()
    if not raw:
        return ""
    raw = _TOKEN_RE.sub("[SECRET]", raw)
    raw = _EMAIL_RE.sub("[EMAIL]", raw)
    raw = _PATH_RE.sub("[LOCAL_PATH]", raw)
    raw = _PHONE_RE.sub("[PHONE]", raw)
    raw = " ".join(raw.split())
    return raw[:limit]


@dataclass
class HarvestedFailure:
    case_id: str
    chat_id: int
    turn_id: int
    created_at: str
    categories: list[str] = field(default_factory=list)
    source_platform: str = "desktop"
    user_input: str = ""
    assistant_response: str = ""
    event_errors: list[str] = field(default_factory=list)
    readability_violations: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _default_db_path() -> Path:
    from distr.core.paths import DB_DIR

    return Path(DB_DIR) / "settings.db"


def harvest_conversation_mistakes(
    db_path: str | Path | None = None,
    *,
    days: int = 7,
    limit: int = 50,
    only_human_chats: bool = True,
) -> list[HarvestedFailure]:
    """Scan recent DecisionsAI chats & turn events read-only for concrete agent failures."""
    target = Path(db_path) if db_path else _default_db_path()
    if not target.exists():
        return []

    cutoff = (datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=max(1, int(days)))).isoformat(sep=" ")
    conn = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.cursor()
        tables = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "chats" not in tables:
            return []

        human_root_ids: set[int] = set()
        if only_human_chats and "agent_conversations" in tables:
            human_root_ids = {
                int(r[0]) for r in cur.execute("SELECT chat_id FROM agent_conversations").fetchall() if r[0] is not None
            }

        turn_errors: dict[int, list[str]] = {}
        cancelled_turn_ids: set[int] = set()
        if "chat_turn_events" in tables:
            cancel_rows = cur.execute(
                """
                SELECT DISTINCT turn_id
                FROM chat_turn_events
                WHERE created_date >= ? AND event_type = 'turn_cancelled' AND status = 'cancelled'
                """,
                (cutoff,),
            ).fetchall()
            cancelled_turn_ids = {int(r["turn_id"]) for r in cancel_rows if r["turn_id"] is not None}
            ev_rows = cur.execute(
                """
                SELECT turn_id, event_type, status, title, summary
                FROM chat_turn_events
                WHERE created_date >= ?
                  AND (event_type IN ('turn_failed', 'tool_failed')
                       OR summary LIKE '%INCOMPLETE%'
                       OR summary LIKE '%direct user request%'
                       OR summary LIKE '%Unauthorized%'
                       OR summary LIKE '%hit my limit%')
                ORDER BY id DESC
                LIMIT 500
                """,
                (cutoff,),
            ).fetchall()
            for ev in ev_rows:
                tid = int(ev["turn_id"])
                label = f"{ev['event_type']}:{ev['title'] or ''} -> {anonymize_text(ev['summary'], limit=120)}"
                turn_errors.setdefault(tid, []).append(label)

        rows = cur.execute(
            """
            SELECT id, parent_id, input, response, params, created_date
            FROM chats
            WHERE parent_id IS NOT NULL AND created_date >= ?
            ORDER BY id DESC
            LIMIT 400
            """,
            (cutoff,),
        ).fetchall()

        results: list[HarvestedFailure] = []
        for row in rows:
            root_id = int(row["parent_id"])
            if only_human_chats and human_root_ids and root_id not in human_root_ids:
                continue
            turn_id = int(row["id"])
            user_in = str(row["input"] or "")
            resp = str(row["response"] or "")
            try:
                params = json.loads(row["params"] or "{}") if row["params"] else {}
            except (TypeError, json.JSONDecodeError):
                params = {}
            platform = str((params or {}).get("source_platform") or "desktop").lower()
            surface = "telegram" if platform == "telegram" else "tts"

            categories: list[str] = []
            errors = turn_errors.get(turn_id, [])
            if errors:
                categories.append("tool_or_turn_failure")

            if user_in.strip() and not resp.strip() and turn_id not in cancelled_turn_ids:
                categories.append("empty_response")

            report = grade_response(resp, surface=surface, user_prompt=user_in, allow_empty=not bool(user_in.strip()))
            readability_issues = [v for v in report.violations if v not in {"empty_response", "unicode_em_dash"}]
            if readability_issues:
                categories.append("readability_leak")

            if detect_repetition_loop(user_in):
                categories.append("stt_repetition_loop")

            if len(user_in.split()) >= 4 and _AMNESIA_RESP_RE.search(resp):
                categories.append("context_amnesia")

            if _FRUSTRATION_USER_RE.search(user_in):
                categories.append("user_correction_frustration")

            try:
                from distr.core.agent.services.stt.whisper import is_suspicious_stt_hallucination

                if is_suspicious_stt_hallucination(user_in, expected_lang="en"):
                    categories.append("stt_hallucination")
            except Exception:
                pass

            if not categories:
                continue

            results.append(
                HarvestedFailure(
                    case_id=f"harvest-{root_id}-{turn_id}",
                    chat_id=root_id,
                    turn_id=turn_id,
                    created_at=str(row["created_date"] or "")[:19],
                    categories=categories,
                    source_platform=platform,
                    user_input=anonymize_text(user_in, limit=240),
                    assistant_response=anonymize_text(resp, limit=260),
                    event_errors=errors[:4],
                    readability_violations=readability_issues,
                )
            )
            if len(results) >= limit:
                break
        return results
    finally:
        conn.close()
