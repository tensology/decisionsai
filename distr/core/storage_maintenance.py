"""Conservative storage maintenance for long-running DecisionsAI installs."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from distr.core.paths import DB_DIR, TMP_DIR

logger = logging.getLogger(__name__)

MAINTENANCE_STATE_FILE = ".storage-maintenance.json"
DEFAULT_INTERVAL_SECONDS = 24 * 60 * 60
DEFAULT_COMPACT_AFTER_DAYS = 7
DEFAULT_SESSION_COMPACT_AFTER_DAYS = 14
DEFAULT_PRUNE_AFTER_DAYS = 30
DEFAULT_ORPHAN_MEDIA_AFTER_DAYS = 30
DEFAULT_TTS_CACHE_AFTER_DAYS = 7
DEFAULT_WAL_TRUNCATE_BYTES = 16 * 1024 * 1024
DEFAULT_LARGE_PAYLOAD_BYTES = 2048

_PROJECT_PROGRESS_TYPES = ("message_update", "tool_execution_update", "heartbeat")
_ORCHESTRATOR_PROGRESS_TYPES = ("worker_progress",)
_TERMINAL_STATUSES = ("completed", "failed", "cancelled", "canceled", "stopped")


def _positive_env_int(name: str, default: int) -> int:
    try:
        value = int((os.environ.get(name) or str(default)).strip())
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def storage_policy() -> dict[str, int]:
    """Return the active conservative retention policy."""
    return {
        "interval_seconds": _positive_env_int(
            "DECISIONSAI_STORAGE_MAINTENANCE_INTERVAL_SECONDS", DEFAULT_INTERVAL_SECONDS
        ),
        "compact_after_days": _positive_env_int(
            "DECISIONSAI_PROGRESS_COMPACT_AFTER_DAYS", DEFAULT_COMPACT_AFTER_DAYS
        ),
        "session_compact_after_days": _positive_env_int(
            "DECISIONSAI_SESSION_COMPACT_AFTER_DAYS", DEFAULT_SESSION_COMPACT_AFTER_DAYS
        ),
        "prune_after_days": _positive_env_int(
            "DECISIONSAI_PROGRESS_PRUNE_AFTER_DAYS", DEFAULT_PRUNE_AFTER_DAYS
        ),
        "orphan_media_after_days": _positive_env_int(
            "DECISIONSAI_ORPHAN_MEDIA_AFTER_DAYS", DEFAULT_ORPHAN_MEDIA_AFTER_DAYS
        ),
        "tts_cache_after_days": _positive_env_int(
            "DECISIONSAI_TTS_CACHE_AFTER_DAYS", DEFAULT_TTS_CACHE_AFTER_DAYS
        ),
        "wal_truncate_bytes": _positive_env_int(
            "DECISIONSAI_WAL_TRUNCATE_BYTES", DEFAULT_WAL_TRUNCATE_BYTES
        ),
        "large_payload_bytes": _positive_env_int(
            "DECISIONSAI_LARGE_PAYLOAD_COMPACT_BYTES", DEFAULT_LARGE_PAYLOAD_BYTES
        ),
    }


def _state_path(db_root: Path) -> Path:
    return db_root / MAINTENANCE_STATE_FILE


def read_storage_maintenance_state(db_root: str | Path = DB_DIR) -> dict[str, Any]:
    try:
        value = json.loads(_state_path(Path(db_root)).read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _write_state(db_root: Path, value: dict[str, Any]) -> None:
    target = _state_path(db_root)
    temporary = target.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, sort_keys=True), encoding="utf-8")
    temporary.replace(target)


def _table_exists(connection: sqlite3.Connection, name: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return bool(row)


def _placeholders(values: tuple[str, ...]) -> str:
    return ",".join("?" for _ in values)


def _table_columns(connection: sqlite3.Connection, name: str) -> set[str]:
    if not _table_exists(connection, name):
        return set()
    return {str(row[1]) for row in connection.execute(f"PRAGMA table_info({name})").fetchall()}


def _compact_event_storage(
    connection: sqlite3.Connection,
    *,
    compact_cutoff: str,
    prune_cutoff: str,
    session_compact_cutoff: str | None = None,
    large_payload_bytes: int = DEFAULT_LARGE_PAYLOAD_BYTES,
) -> dict[str, int]:
    report = {
        "project_events_compacted": 0,
        "project_events_large_payloads_compacted": 0,
        "project_events_pruned": 0,
        "orchestrator_events_compacted": 0,
        "orchestrator_events_large_payloads_compacted": 0,
        "orchestrator_events_pruned": 0,
        "execution_sessions_compacted": 0,
    }
    compact_marker = json.dumps({"compacted": True, "reason": "retention"}, separators=(",", ":"))
    session_cutoff = session_compact_cutoff or compact_cutoff

    if _table_exists(connection, "project_execution_events"):
        types = _PROJECT_PROGRESS_TYPES
        cursor = connection.execute(
            f"""
            UPDATE project_execution_events
            SET payload = ?, message = substr(coalesce(message, ''), 1, 800)
            WHERE created_at < ?
              AND event_type IN ({_placeholders(types)})
              AND (length(coalesce(payload, '')) > 80 OR length(coalesce(message, '')) > 800)
            """,
            (compact_marker, compact_cutoff, *types),
        )
        report["project_events_compacted"] = max(0, cursor.rowcount)

        if _table_exists(connection, "project_execution_sessions"):
            prune_types = ("message_update", "tool_execution_update", "heartbeat")
            cursor = connection.execute(
                f"""
                DELETE FROM project_execution_events
                WHERE created_at < ?
                  AND event_type IN ({_placeholders(prune_types)})
                  AND session_id IN (
                      SELECT id FROM project_execution_sessions
                      WHERE lower(coalesce(status, '')) IN ({_placeholders(_TERMINAL_STATUSES)})
                  )
                """,
                (prune_cutoff, *prune_types, *_TERMINAL_STATUSES),
            )
            report["project_events_pruned"] = max(0, cursor.rowcount)

            # Compact oversized payloads (> large_payload_bytes) on old terminal-session events
            # while preserving event_type, status, message, and small terminal proofs.
            cursor = connection.execute(
                f"""
                UPDATE project_execution_events
                SET payload = ?
                WHERE created_at < ?
                  AND length(coalesce(payload, '')) > ?
                  AND session_id IN (
                      SELECT id FROM project_execution_sessions
                      WHERE lower(coalesce(status, '')) IN ({_placeholders(_TERMINAL_STATUSES)})
                  )
                """,
                (compact_marker, compact_cutoff, int(large_payload_bytes), *_TERMINAL_STATUSES),
            )
            report["project_events_large_payloads_compacted"] = max(0, cursor.rowcount)

    if _table_exists(connection, "orchestrator_events"):
        types = _ORCHESTRATOR_PROGRESS_TYPES
        cursor = connection.execute(
            f"""
            UPDATE orchestrator_events
            SET payload = ?, evidence = NULL, summary = substr(coalesce(summary, ''), 1, 800)
            WHERE created_at < ?
              AND event_type IN ({_placeholders(types)})
              AND (
                  length(coalesce(payload, '')) > 80
                  OR length(coalesce(evidence, '')) > 0
                  OR length(coalesce(summary, '')) > 800
              )
            """,
            (compact_marker, compact_cutoff, *types),
        )
        report["orchestrator_events_compacted"] = max(0, cursor.rowcount)

        # Compact oversized JSON payloads on older orchestrator events while preserving
        # summary, status, ticket/project links, and small terminal evidence.
        cursor = connection.execute(
            """
            UPDATE orchestrator_events
            SET payload = ?
            WHERE created_at < ?
              AND length(coalesce(payload, '')) > ?
            """,
            (compact_marker, compact_cutoff, int(large_payload_bytes)),
        )
        report["orchestrator_events_large_payloads_compacted"] = max(0, cursor.rowcount)

        # Prune old low-value worker_progress rows beyond prune_cutoff.
        cursor = connection.execute(
            f"""
            DELETE FROM orchestrator_events
            WHERE created_at < ?
              AND event_type IN ({_placeholders(types)})
            """,
            (prune_cutoff, *types),
        )
        report["orchestrator_events_pruned"] = max(0, cursor.rowcount)

    session_cols = _table_columns(connection, "project_execution_sessions")
    if {"status", "input_packet", "output_packet"}.issubset(session_cols):
        ts_col = (
            "coalesce(completed_at, updated_at, started_at)"
            if {"completed_at", "updated_at", "started_at"}.issubset(session_cols)
            else ("completed_at" if "completed_at" in session_cols else "updated_at" if "updated_at" in session_cols else None)
        )
        if ts_col is not None:
            cursor = connection.execute(
                f"""
                UPDATE project_execution_sessions
                SET input_packet = CASE WHEN length(coalesce(input_packet, '')) > ? THEN ? ELSE input_packet END,
                    output_packet = CASE WHEN length(coalesce(output_packet, '')) > ? THEN ? ELSE output_packet END
                WHERE lower(coalesce(status, '')) IN ({_placeholders(_TERMINAL_STATUSES)})
                  AND {ts_col} IS NOT NULL
                  AND {ts_col} < ?
                  AND (
                      length(coalesce(input_packet, '')) > ?
                      OR length(coalesce(output_packet, '')) > ?
                  )
                """,
                (
                    int(large_payload_bytes),
                    compact_marker,
                    int(large_payload_bytes),
                    compact_marker,
                    *_TERMINAL_STATUSES,
                    session_cutoff,
                    int(large_payload_bytes),
                    int(large_payload_bytes),
                ),
            )
            report["execution_sessions_compacted"] = max(0, cursor.rowcount)

    return report


def storage_audit_report(
    *,
    db_root: str | Path = DB_DIR,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Strictly read-only audit of settings.db size and reclaimable telemetry bloat."""
    root = Path(db_root).expanduser().resolve()
    db_path = root / "settings.db"
    policy = storage_policy()
    current = now or datetime.now(timezone.utc)
    if not db_path.is_file():
        return {"status": "missing", "db_path": str(db_path), "policy": policy}

    compact_cutoff = (current - timedelta(days=policy["compact_after_days"])).strftime("%Y-%m-%d %H:%M:%S")
    session_cutoff = (current - timedelta(days=policy["session_compact_after_days"])).strftime("%Y-%m-%d %H:%M:%S")
    prune_cutoff = (current - timedelta(days=policy["prune_after_days"])).strftime("%Y-%m-%d %H:%M:%S")
    threshold = int(policy["large_payload_bytes"])

    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
    try:
        db_bytes = db_path.stat().st_size
        top_tables: list[dict[str, Any]] = []
        try:
            rows = connection.execute(
                "SELECT name, SUM(pgsize) AS bytes FROM dbstat GROUP BY name ORDER BY bytes DESC LIMIT 10"
            ).fetchall()
            top_tables = [
                {"table": str(name), "mb": round(float(b or 0) / 1048576.0, 2)}
                for name, b in rows
            ]
        except sqlite3.DatabaseError:
            pass

        reclaimable: dict[str, Any] = {}
        total_reclaimable_bytes = 0

        session_cols = _table_columns(connection, "project_execution_sessions")
        if {"status", "input_packet", "output_packet"}.issubset(session_cols):
            ts_col = (
                "coalesce(completed_at, updated_at, started_at)"
                if {"completed_at", "updated_at", "started_at"}.issubset(session_cols)
                else ("completed_at" if "completed_at" in session_cols else None)
            )
            if ts_col is not None:
                row = connection.execute(
                    f"""
                    SELECT COUNT(*),
                           COALESCE(SUM(
                               CASE WHEN length(coalesce(input_packet, '')) > ? THEN length(input_packet) ELSE 0 END +
                               CASE WHEN length(coalesce(output_packet, '')) > ? THEN length(output_packet) ELSE 0 END
                           ), 0)
                    FROM project_execution_sessions
                    WHERE lower(coalesce(status, '')) IN ({_placeholders(_TERMINAL_STATUSES)})
                      AND {ts_col} IS NOT NULL AND {ts_col} < ?
                      AND (length(coalesce(input_packet, '')) > ? OR length(coalesce(output_packet, '')) > ?)
                    """,
                    (threshold, threshold, *_TERMINAL_STATUSES, session_cutoff, threshold, threshold),
                ).fetchone() or (0, 0)
                reclaimable["execution_sessions"] = {"rows": int(row[0] or 0), "mb": round(float(row[1] or 0) / 1048576.0, 2)}
                total_reclaimable_bytes += int(row[1] or 0)

        if _table_exists(connection, "orchestrator_events"):
            row = connection.execute(
                """
                SELECT COUNT(*), COALESCE(SUM(length(coalesce(payload, ''))), 0)
                FROM orchestrator_events
                WHERE created_at < ? AND length(coalesce(payload, '')) > ?
                """,
                (compact_cutoff, threshold),
            ).fetchone() or (0, 0)
            reclaimable["orchestrator_events_large_payloads"] = {"rows": int(row[0] or 0), "mb": round(float(row[1] or 0) / 1048576.0, 2)}
            total_reclaimable_bytes += int(row[1] or 0)

            prune_row = connection.execute(
                f"""
                SELECT COUNT(*), COALESCE(SUM(length(coalesce(payload, '')) + length(coalesce(summary, ''))), 0)
                FROM orchestrator_events
                WHERE created_at < ? AND event_type IN ({_placeholders(_ORCHESTRATOR_PROGRESS_TYPES)})
                """,
                (prune_cutoff, *_ORCHESTRATOR_PROGRESS_TYPES),
            ).fetchone() or (0, 0)
            reclaimable["orchestrator_worker_progress_prune"] = {"rows": int(prune_row[0] or 0), "mb": round(float(prune_row[1] or 0) / 1048576.0, 2)}

        if _table_exists(connection, "project_execution_events") and _table_exists(connection, "project_execution_sessions"):
            row = connection.execute(
                f"""
                SELECT COUNT(*), COALESCE(SUM(length(coalesce(payload, ''))), 0)
                FROM project_execution_events
                WHERE created_at < ? AND length(coalesce(payload, '')) > ?
                  AND session_id IN (
                      SELECT id FROM project_execution_sessions
                      WHERE lower(coalesce(status, '')) IN ({_placeholders(_TERMINAL_STATUSES)})
                  )
                """,
                (compact_cutoff, threshold, *_TERMINAL_STATUSES),
            ).fetchone() or (0, 0)
            reclaimable["project_execution_events_large_payloads"] = {"rows": int(row[0] or 0), "mb": round(float(row[1] or 0) / 1048576.0, 2)}
            total_reclaimable_bytes += int(row[1] or 0)

        return {
            "status": "ok",
            "dry_run": True,
            "db_path": str(db_path),
            "db_mb": round(db_bytes / 1048576.0, 2),
            "estimated_reclaimable_mb": round(total_reclaimable_bytes / 1048576.0, 2),
            "reclaimable": reclaimable,
            "top_tables": top_tables,
            "policy": policy,
        }
    finally:
        connection.close()


_MEDIA_PATH_FIELDS = frozenset({
    "path", "file_path", "media_local_path", "client_media_local_path",
    "local_path", "stored_path", "transcript_path",
})
_MEDIA_REFERENCE_CONTAINERS = frozenset({
    "incoming_attachments", "incoming_proposal_handoff", "incoming_reply_context",
    "incoming_source_context", "proposal", "snapshot", "attachments", "files",
    "media", "metadata", "evidence", "context_evidence", "source_context",
})


def _media_reference_paths(value: Any, *, depth: int = 0):
    """Walk attachment structures, never message bodies or arbitrary source text."""
    if depth > 16:
        raise ValueError("Media reference nesting exceeds the supported layout")
    if isinstance(value, list):
        for item in value:
            yield from _media_reference_paths(item, depth=depth + 1)
    elif isinstance(value, dict):
        for key, item in value.items():
            if key in _MEDIA_PATH_FIELDS and isinstance(item, str):
                yield item
            elif key in _MEDIA_REFERENCE_CONTAINERS:
                yield from _media_reference_paths(item, depth=depth + 1)


def _referenced_whatsapp_media(connection: sqlite3.Connection, media_root: Path) -> set[Path]:
    """Collect retained source, proposal and thread files for both cleanup paths.

    Any unreadable reference query aborts the scan before deletion. A reference
    surviving after its WhatsApp row is removed still owns its original bytes.
    """
    media_root = media_root.resolve()
    referenced: set[Path] = set()

    def remember(stored):
        raw = str(stored or "").strip()
        if not raw or "://" in raw or raw.startswith("data:"):
            return
        candidate = Path(raw.replace("\\", "/")).expanduser()
        if not candidate.is_absolute():
            candidate = media_root.parent / candidate if candidate.parts and candidate.parts[0] == media_root.name else media_root / candidate.name
        resolved = candidate.resolve()
        if not resolved.is_relative_to(media_root) or resolved == media_root:
            # Older clients recorded absolute paths before moving DB_DIR.
            # Match only one basename in the managed cache, never its directory.
            candidate = media_root / candidate.name
            resolved = candidate.resolve()
        if resolved != media_root and resolved.is_relative_to(media_root):
            referenced.add(resolved)

    for table, field in (("whatsapp_messages", "media_local_path"), ("kanban_ticket_files", "file_path")):
        if _table_exists(connection, table):
            for (value,) in connection.execute(f"SELECT {field} FROM {table} WHERE {field} IS NOT NULL"):
                remember(value)

    json_queries = []
    if _table_exists(connection, "whatsapp_messages"):
        columns = {row[1] for row in connection.execute("PRAGMA table_info(whatsapp_messages)")}
        if "raw_data" in columns:
            json_queries.append("SELECT raw_data FROM whatsapp_messages WHERE raw_data IS NOT NULL AND raw_data != ''")
        if "client_media_local_path" in columns:
            for (value,) in connection.execute("SELECT client_media_local_path FROM whatsapp_messages WHERE client_media_local_path IS NOT NULL"):
                remember(value)
    for table, field in (("chats", "params"), ("incoming_proposal_snapshots", "snapshot"), ("incoming_proposal_restorations", "snapshot")):
        if _table_exists(connection, table):
            json_queries.append(f"SELECT {field} FROM {table} WHERE {field} IS NOT NULL AND {field} != ''")
    for query in json_queries:
        for (encoded,) in connection.execute(query):
            try:
                value = json.loads(encoded)
            except (ValueError, TypeError) as exc:
                raise ValueError("Stored media references contain unreadable JSON") from exc
            for stored in _media_reference_paths(value):
                remember(stored)

    # Companion transcripts and integrity/MIME records belong to the original.
    names = {path.name for path in referenced}
    sidecars = {name + suffix for name in names for suffix in (".mime", ".json", ".metadata.json", ".record.json", ".transcript.txt")}
    for candidate in media_root.iterdir():
        transcript = re.fullmatch(r"(.+)\.[a-f0-9]{16}\.transcript\.txt", candidate.name)
        if candidate.name in sidecars or (transcript and transcript[1] in names):
            referenced.add(candidate.resolve())
    return referenced


def _prune_orphan_whatsapp_media(
    connection: sqlite3.Connection,
    *,
    db_root: Path,
    cutoff_epoch: float,
) -> dict[str, Any]:
    media_root = (db_root / "whatsapp_media").resolve()
    report = {"orphan_media_pruned": 0, "orphan_media_bytes_reclaimed": 0, "orphan_media_pruned_files": []}
    if not media_root.is_dir():
        return report
    try:
        referenced = _referenced_whatsapp_media(connection, media_root)
    except (sqlite3.DatabaseError, OSError, ValueError):
        logger.warning("Skipping orphan media cleanup: retained file references could not be verified", exc_info=True)
        return {**report, "orphan_media_scan_incomplete": True}
    for candidate in media_root.iterdir():
        try:
            resolved = candidate.resolve()
            stat = candidate.stat()
        except OSError:
            continue
        if not candidate.is_file() or resolved in referenced or stat.st_mtime >= cutoff_epoch:
            continue
        try:
            candidate.unlink()
        except OSError:
            continue
        report["orphan_media_pruned"] += 1
        report["orphan_media_bytes_reclaimed"] += stat.st_size
        # Preserve enough evidence to explain future deletions without copying
        # source content or allowing an unbounded maintenance-state file.
        if len(report["orphan_media_pruned_files"]) < 1000:
            report["orphan_media_pruned_files"].append({"name": candidate.name, "bytes": stat.st_size, "reason": "unreferenced"})
    return report


def _prune_stale_tts_cache(*, tmp_root: Path, cutoff_epoch: float) -> dict[str, int]:
    """Delete aged temporary TTS audio files (tts_*.wav / tts_*.mp3) from tmp_root."""
    report = {"tts_cache_pruned": 0, "tts_cache_bytes_reclaimed": 0}
    if not tmp_root.is_dir():
        return report
    for candidate in tmp_root.iterdir():
        name = candidate.name
        if not name.startswith("tts_") or not name.endswith((".wav", ".mp3")):
            continue
        try:
            if candidate.is_symlink() or not candidate.is_file():
                continue
            stat = candidate.stat()
        except OSError:
            continue
        if stat.st_mtime >= cutoff_epoch:
            continue
        try:
            candidate.unlink()
        except OSError:
            continue
        report["tts_cache_pruned"] += 1
        report["tts_cache_bytes_reclaimed"] += stat.st_size
    return report


def _dir_size_bytes(path: Path) -> int:
    total = 0
    if not path.exists():
        return 0
    if path.is_file():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    for root, _, files in os.walk(path):
        for fname in files:
            try:
                total += (Path(root) / fname).stat().st_size
            except OSError:
                continue
    return total


def storage_breakdown(
    *,
    db_root: str | Path = DB_DIR,
    tmp_root: str | Path = TMP_DIR,
) -> dict[str, Any]:
    """Return human-friendly storage breakdown for Settings -> Storage & Health."""
    root = Path(db_root).expanduser().resolve()
    tmp_path = Path(tmp_root).expanduser().resolve()
    proj_backups = root / "projection_store_backups" / "images"
    backup_dirs = sorted(
        (p for p in proj_backups.iterdir() if p.is_dir()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    ) if proj_backups.is_dir() else []

    tts_cache_bytes = 0
    tts_cache_files = 0
    if tmp_path.is_dir():
        for entry in tmp_path.iterdir():
            if entry.name.startswith("tts_") and entry.name.endswith((".wav", ".mp3")) and entry.is_file():
                try:
                    tts_cache_bytes += entry.stat().st_size
                    tts_cache_files += 1
                except OSError:
                    continue

    items = [
        {"key": "settings_db", "label": "Database (settings.db)", "bytes": _dir_size_bytes(root / "settings.db")},
        {"key": "settings_wal", "label": "Database WAL log", "bytes": _dir_size_bytes(root / "settings.db-wal")},
        {
            "key": "projection_store_backups",
            "label": f"Projection backups ({len(backup_dirs)} snapshots)",
            "bytes": _dir_size_bytes(root / "projection_store_backups"),
            "snapshot_count": len(backup_dirs),
        },
        {"key": "whatsapp_media", "label": "WhatsApp media cache", "bytes": _dir_size_bytes(root / "whatsapp_media")},
        {"key": "codegraph", "label": "Codegraph index", "bytes": _dir_size_bytes(root / "codegraph")},
        {"key": "logs", "label": "Application logs", "bytes": _dir_size_bytes(root / "logs")},
        {
            "key": "tmp_tts",
            "label": f"Temp TTS audio ({tts_cache_files} files)",
            "bytes": tts_cache_bytes,
            "file_count": tts_cache_files,
        },
    ]
    total_bytes = sum(int(item["bytes"]) for item in items)
    return {
        "db_root": str(root),
        "tmp_root": str(tmp_path),
        "total_bytes": total_bytes,
        "items": items,
        "last_maintenance": read_storage_maintenance_state(root),
    }


def _prune_old_projection_backups(db_root: Path, *, keep_last: int = 2) -> dict[str, int]:
    """Keep the newest ``keep_last`` projection backup snapshot folders and delete older ones."""
    report = {"projection_backups_pruned": 0, "projection_backups_bytes_reclaimed": 0}
    images_dir = db_root / "projection_store_backups" / "images"
    if not images_dir.is_dir():
        return report
    snapshots = sorted(
        (p for p in images_dir.iterdir() if p.is_dir() and not p.is_symlink()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for old_dir in snapshots[max(0, int(keep_last)) :]:
        size = _dir_size_bytes(old_dir)
        try:
            shutil.rmtree(old_dir)
        except OSError:
            continue
        report["projection_backups_pruned"] += 1
        report["projection_backups_bytes_reclaimed"] += size
    return report


def checkpoint_database(db_path: str | Path, *, truncate: bool = False) -> dict[str, int]:
    """Checkpoint SQLite WAL without treating a busy reader as an error."""
    path = Path(db_path)
    if not path.is_file():
        return {"busy": 0, "wal_frames": 0, "checkpointed_frames": 0}
    connection = sqlite3.connect(str(path), timeout=2.0)
    try:
        mode = "TRUNCATE" if truncate else "PASSIVE"
        row = connection.execute(f"PRAGMA wal_checkpoint({mode})").fetchone() or (0, 0, 0)
        return {
            "busy": int(row[0] or 0),
            "wal_frames": int(row[1] or 0),
            "checkpointed_frames": int(row[2] or 0),
        }
    finally:
        connection.close()


def run_storage_maintenance(
    *,
    db_root: str | Path = DB_DIR,
    tmp_root: str | Path | None = None,
    now: datetime | None = None,
    force: bool = False,
    dry_run: bool = False,
    vacuum: bool = False,
    prune_projection_backups: bool = False,
    keep_projection_backups: int = 2,
) -> dict[str, Any]:
    """Run bounded maintenance once per configured interval (or read-only dry_run audit)."""
    if dry_run:
        return storage_audit_report(db_root=db_root, now=now)

    root = Path(db_root).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    policy = storage_policy()
    current = now or datetime.now(timezone.utc)
    previous = read_storage_maintenance_state(root)
    last_epoch = float(previous.get("completed_at_epoch") or 0)
    if not force and current.timestamp() - last_epoch < policy["interval_seconds"]:
        return {"status": "skipped", "reason": "interval", "policy": policy, "last": previous}

    db_path = root / "settings.db"
    report: dict[str, Any] = {"status": "ok", "policy": policy}
    if not db_path.is_file():
        report.update({"status": "skipped", "reason": "database_missing"})
        return report

    compact_cutoff = (current - timedelta(days=policy["compact_after_days"])).strftime("%Y-%m-%d %H:%M:%S")
    session_compact_cutoff = (current - timedelta(days=policy["session_compact_after_days"])).strftime("%Y-%m-%d %H:%M:%S")
    prune_cutoff = (current - timedelta(days=policy["prune_after_days"])).strftime("%Y-%m-%d %H:%M:%S")
    media_cutoff = current.timestamp() - (policy["orphan_media_after_days"] * 86400)
    connection = sqlite3.connect(str(db_path), timeout=5.0)
    try:
        connection.execute("PRAGMA busy_timeout=5000")
        connection.execute("BEGIN IMMEDIATE")
        report.update(
            _compact_event_storage(
                connection,
                compact_cutoff=compact_cutoff,
                prune_cutoff=prune_cutoff,
                session_compact_cutoff=session_compact_cutoff,
                large_payload_bytes=policy["large_payload_bytes"],
            )
        )
        report.update(
            _prune_orphan_whatsapp_media(
                connection,
                db_root=root,
                cutoff_epoch=media_cutoff,
            )
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()

    total_compacted = sum(
        int(report.get(k) or 0)
        for k in (
            "project_events_compacted",
            "project_events_large_payloads_compacted",
            "project_events_pruned",
            "orchestrator_events_compacted",
            "orchestrator_events_large_payloads_compacted",
            "orchestrator_events_pruned",
            "execution_sessions_compacted",
        )
    )
    resolved_tmp_root: Path | None = None
    if tmp_root is not None:
        resolved_tmp_root = Path(tmp_root).expanduser().resolve()
    elif root == Path(DB_DIR).expanduser().resolve():
        resolved_tmp_root = Path(TMP_DIR).expanduser().resolve()

    if resolved_tmp_root is not None:
        tts_cutoff = current.timestamp() - (policy["tts_cache_after_days"] * 86400)
        report.update(_prune_stale_tts_cache(tmp_root=resolved_tmp_root, cutoff_epoch=tts_cutoff))

    if prune_projection_backups:
        report.update(_prune_old_projection_backups(root, keep_last=keep_projection_backups))

    wal_path = db_path.with_name(db_path.name + "-wal")
    try:
        wal_bytes = wal_path.stat().st_size if wal_path.is_file() else 0
    except OSError:
        wal_bytes = 0

    report["checkpoint"] = checkpoint_database(
        db_path,
        truncate=(total_compacted > 0 or vacuum or wal_bytes >= policy["wal_truncate_bytes"]),
    )
    if vacuum:
        vconn = sqlite3.connect(str(db_path), timeout=10.0)
        try:
            vconn.execute("PRAGMA busy_timeout=10000")
            vconn.execute("VACUUM")
            report["vacuumed"] = True
        finally:
            vconn.close()
    report["completed_at"] = current.isoformat()
    report["completed_at_epoch"] = current.timestamp()
    _write_state(root, report)
    logger.info("Storage maintenance completed: %s", report)
    return report
