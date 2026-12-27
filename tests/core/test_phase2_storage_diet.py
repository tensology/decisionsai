"""Phase 2 tests: storage audit dry-run, large-blob compaction, and vacuum reclamation."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from distr.core.storage_maintenance import run_storage_maintenance, storage_audit_report


def _create_full_schema_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE project_execution_sessions (
            id INTEGER PRIMARY KEY,
            status TEXT,
            input_packet TEXT,
            output_packet TEXT,
            started_at TEXT,
            updated_at TEXT,
            completed_at TEXT
        );
        CREATE TABLE project_execution_events (
            id INTEGER PRIMARY KEY,
            session_id INTEGER,
            event_type TEXT,
            status TEXT,
            message TEXT,
            payload TEXT,
            created_at TEXT
        );
        CREATE TABLE orchestrator_events (
            id INTEGER PRIMARY KEY,
            event_type TEXT,
            summary TEXT,
            payload TEXT,
            evidence TEXT,
            created_at TEXT
        );
        """
    )
    return conn


def test_dry_run_audit_reports_reclaimable_bloat_without_mutating(tmp_path: Path) -> None:
    db = tmp_path / "settings.db"
    conn = _create_full_schema_db(db)
    big_blob = "X" * 50_000
    # Old terminal session -> reclaimable
    conn.execute(
        "INSERT INTO project_execution_sessions VALUES (1, 'completed', ?, ?, '2026-01-01 00:00:00', '2026-01-01 00:00:00', '2026-01-01 00:00:00')",
        (big_blob, big_blob),
    )
    # Active running session -> must NOT be compacted
    conn.execute(
        "INSERT INTO project_execution_sessions VALUES (2, 'running', ?, ?, '2026-01-01 00:00:00', '2026-01-01 00:00:00', NULL)",
        (big_blob, big_blob),
    )
    # Old orchestrator event with large payload -> reclaimable
    conn.execute(
        "INSERT INTO orchestrator_events VALUES (1, 'worker_dispatched', 'keep summary', ?, NULL, '2026-01-01 00:00:00')",
        (big_blob,),
    )
    # Old worker_progress -> prunable (> 30d)
    conn.execute(
        "INSERT INTO orchestrator_events VALUES (2, 'worker_progress', 'tick', 'small', NULL, '2026-01-01 00:00:00')"
    )
    # Old terminal session event with large payload -> reclaimable
    conn.execute(
        "INSERT INTO project_execution_events VALUES (1, 1, 'executor_start', 'ok', 'keep msg', ?, '2026-01-01 00:00:00')",
        (big_blob,),
    )
    conn.commit()
    conn.close()

    now = datetime(2026, 7, 27, tzinfo=timezone.utc)
    audit = run_storage_maintenance(db_root=tmp_path, now=now, dry_run=True)
    assert audit["dry_run"] is True
    assert audit["reclaimable"]["execution_sessions"]["rows"] == 1
    assert audit["reclaimable"]["orchestrator_events_large_payloads"]["rows"] == 1
    assert audit["reclaimable"]["orchestrator_worker_progress_prune"]["rows"] == 1
    assert audit["reclaimable"]["project_execution_events_large_payloads"]["rows"] == 1
    assert audit["estimated_reclaimable_mb"] > 0.1
    assert not (tmp_path / ".storage-maintenance.json").exists()

    # Verify DB was NOT modified by dry_run
    check = sqlite3.connect(db)
    assert len(check.execute("SELECT input_packet FROM project_execution_sessions WHERE id=1").fetchone()[0]) == 50_000
    check.close()


def test_compaction_and_vacuum_shrink_db_and_preserve_active_sessions(tmp_path: Path) -> None:
    db = tmp_path / "settings.db"
    conn = _create_full_schema_db(db)
    big_blob = "Y" * 100_000
    for i in range(1, 6):
        conn.execute(
            "INSERT INTO project_execution_sessions VALUES (?, 'completed', ?, ?, '2026-01-01 00:00:00', '2026-01-01 00:00:00', '2026-01-01 00:00:00')",
            (i, big_blob, big_blob),
        )
    # Active session should remain untouched
    conn.execute(
        "INSERT INTO project_execution_sessions VALUES (99, 'running', ?, ?, '2026-01-01 00:00:00', '2026-01-01 00:00:00', NULL)",
        (big_blob, big_blob),
    )
    conn.execute(
        "INSERT INTO orchestrator_events VALUES (10, 'worker_dispatched', 'kept summary', ?, NULL, '2026-01-01 00:00:00')",
        (big_blob,),
    )
    conn.execute(
        "INSERT INTO orchestrator_events VALUES (11, 'worker_progress', 'old tick', 'p', NULL, '2026-01-01 00:00:00')"
    )
    conn.execute(
        "INSERT INTO project_execution_events VALUES (20, 1, 'executor_start', 'ok', 'kept msg', ?, '2026-01-01 00:00:00')",
        (big_blob,),
    )
    conn.commit()
    conn.close()

    size_before = db.stat().st_size
    result = run_storage_maintenance(
        db_root=tmp_path,
        now=datetime(2026, 7, 27, tzinfo=timezone.utc),
        force=True,
        vacuum=True,
    )
    size_after = db.stat().st_size

    assert result["status"] == "ok"
    assert result["execution_sessions_compacted"] == 5
    assert result["orchestrator_events_large_payloads_compacted"] == 1
    assert result["orchestrator_events_pruned"] == 1
    assert result["project_events_large_payloads_compacted"] == 1
    assert result["vacuumed"] is True
    assert size_after < size_before * 0.4

    check = sqlite3.connect(db)
    # Active session untouched
    assert len(check.execute("SELECT input_packet FROM project_execution_sessions WHERE id=99").fetchone()[0]) == 100_000
    # Summaries & messages preserved
    assert check.execute("SELECT summary FROM orchestrator_events WHERE id=10").fetchone()[0] == "kept summary"
    assert check.execute("SELECT message FROM project_execution_events WHERE id=20").fetchone()[0] == "kept msg"
    # Old worker_progress pruned
    assert check.execute("SELECT count(*) FROM orchestrator_events WHERE id=11").fetchone()[0] == 0
    check.close()
