"""Standalone database schema migration helpers."""
import logging
import json
import re
from datetime import datetime
from sqlalchemy import text, inspect

logger = logging.getLogger(__name__)


def ensure_project_removal_schema(db_engine):
    """Add the history-preserving project tombstone to existing databases."""
    inspector = inspect(db_engine)
    if 'projects' in inspector.get_table_names():
        if 'deleted_at' not in {c['name'] for c in inspector.get_columns('projects')}:
            with db_engine.begin() as conn:
                conn.execute(text('ALTER TABLE projects ADD COLUMN deleted_at DATETIME DEFAULT NULL'))


def _migrate_legacy_hermes_schema_to_orchestrator(engine) -> None:
    """Merge legacy Hermes data into the model-agnostic orchestrator schema."""
    table_renames = [
        ("hermes_events", "orchestrator_events"),
        ("hermes_user_memories", "orchestrator_user_memories"),
        ("hermes_machine_activity", "orchestrator_machine_activity"),
        ("hermes_maintenance_state", "orchestrator_maintenance_state"),
        ("hermes_validation_records", "orchestrator_validation_records"),
        ("hermes_visual_baseline_sets", "orchestrator_visual_baseline_sets"),
        ("hermes_visual_baseline_screens", "orchestrator_visual_baseline_screens"),
        ("hermes_correction_attempts", "orchestrator_correction_attempts"),
        ("hermes_learned_rules", "orchestrator_learned_rules"),
    ]
    settings_renames = [
        ("hermes_enabled", "orchestrator_enabled"),
        ("hermes_orchestrator_provider", "orchestrator_provider"),
        ("hermes_orchestrator_model", "orchestrator_model"),
        ("hermes_validator_provider", "orchestrator_validator_provider"),
        ("hermes_validator_model", "orchestrator_validator_model"),
        ("hermes_correction_provider", "orchestrator_correction_provider"),
        ("hermes_correction_model", "orchestrator_correction_model"),
        ("hermes_memory_export_enabled", "orchestrator_memory_export_enabled"),
    ]
    reference_offsets = {
        ("hermes_events", "parent_event_id"): "hermes_events",
        ("hermes_visual_baseline_screens", "baseline_set_id"): "hermes_visual_baseline_sets",
        ("hermes_correction_attempts", "validation_record_id"): "hermes_validation_records",
    }
    try:
        with engine.begin() as conn:
            existing_tables = {
                row[0]
                for row in conn.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))
            }
            offsets = {
                old_name: int(
                    conn.execute(text(f'SELECT COALESCE(MAX(id), 0) FROM "{new_name}"')).scalar()
                    or 0
                )
                for old_name, new_name in table_renames
                if old_name in existing_tables and new_name in existing_tables
            }
            for old_name, new_name in table_renames:
                if old_name in existing_tables and new_name not in existing_tables:
                    conn.execute(text(f'ALTER TABLE "{old_name}" RENAME TO "{new_name}"'))
                    existing_tables.discard(old_name)
                    existing_tables.add(new_name)
                    logger.info("Renamed table %s -> %s", old_name, new_name)
                    continue
                if old_name not in existing_tables or new_name not in existing_tables:
                    continue

                old_columns = [row[1] for row in conn.execute(text(f'PRAGMA table_info("{old_name}")'))]
                new_columns = {row[1] for row in conn.execute(text(f'PRAGMA table_info("{new_name}")'))}
                missing_columns = set(old_columns) - new_columns
                if missing_columns:
                    raise RuntimeError(
                        f"Cannot merge {old_name}: current schema is missing "
                        f"{sorted(missing_columns)}"
                    )
                columns = [column for column in old_columns if column in new_columns]
                if columns:
                    expressions = []
                    for column in columns:
                        if column == "id":
                            expressions.append(f'"id" + {offsets.get(old_name, 0)}')
                        elif (old_name, column) in reference_offsets:
                            parent_table = reference_offsets[(old_name, column)]
                            parent_offset = offsets.get(parent_table, 0)
                            expressions.append(
                                f'CASE WHEN "{column}" IS NULL THEN NULL '
                                f'ELSE "{column}" + {parent_offset} END'
                            )
                        else:
                            expressions.append(f'"{column}"')
                    quoted_columns = ", ".join(f'"{column}"' for column in columns)
                    conn.execute(
                        text(
                            f'INSERT OR IGNORE INTO "{new_name}" ({quoted_columns}) '
                            f'SELECT {", ".join(expressions)} FROM "{old_name}"'
                        )
                    )

            # Re-link imported event trees by stable uid when a duplicate parent
            # already existed in the current table and therefore kept its old id.
            if "hermes_events" in existing_tables and "orchestrator_events" in existing_tables:
                conn.execute(text("""
                    UPDATE orchestrator_events AS child
                    SET parent_event_id = (
                        SELECT current_parent.id
                        FROM hermes_events AS legacy_child
                        JOIN hermes_events AS legacy_parent
                          ON legacy_parent.id = legacy_child.parent_event_id
                        JOIN orchestrator_events AS current_parent
                          ON current_parent.event_uid = legacy_parent.event_uid
                        WHERE legacy_child.event_uid = child.event_uid
                    )
                    WHERE child.event_uid IN (
                        SELECT event_uid FROM hermes_events WHERE parent_event_id IS NOT NULL
                    )
                """))

            # Drop children before parents after every copy has succeeded.
            for old_name, _new_name in reversed(table_renames):
                if old_name in existing_tables:
                    conn.execute(text(f'DROP TABLE "{old_name}"'))
                    logger.info("Merged and removed legacy table %s", old_name)

            settings_cols = set()
            if "settings" in existing_tables:
                settings_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(settings)"))}
                for old_col, new_col in settings_renames:
                    if old_col in settings_cols and new_col not in settings_cols:
                        try:
                            conn.execute(text(f'ALTER TABLE settings RENAME COLUMN "{old_col}" TO "{new_col}"'))
                            settings_cols.discard(old_col)
                            settings_cols.add(new_col)
                            logger.info("Renamed settings column %s -> %s", old_col, new_col)
                        except Exception as exc:
                            logger.debug("Could not rename settings.%s: %s", old_col, exc)
                    elif old_col in settings_cols and new_col in settings_cols:
                        is_boolean = old_col in {"hermes_enabled", "hermes_memory_export_enabled"}
                        empty_current = f'"{new_col}" IS NULL OR "{new_col}" = {1 if old_col == "hermes_enabled" else 0}' if is_boolean else f'"{new_col}" IS NULL OR "{new_col}" = \'\''
                        useful_legacy = f'"{old_col}" IS NOT NULL AND "{old_col}" != {1 if old_col == "hermes_enabled" else 0}' if is_boolean else f'"{old_col}" IS NOT NULL AND "{old_col}" != \'\''
                        conn.execute(text(
                            f'UPDATE settings SET "{new_col}" = "{old_col}" '
                            f'WHERE ({empty_current}) AND ({useful_legacy})'
                        ))
                        conn.execute(text(f'ALTER TABLE settings DROP COLUMN "{old_col}"'))
                        settings_cols.discard(old_col)
                        logger.info("Merged and removed settings.%s", old_col)

            if "kanban_boards" in existing_tables:
                board_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(kanban_boards)"))}
                if "hermes_policy" in board_cols and "orchestrator_policy" not in board_cols:
                    try:
                        conn.execute(text('ALTER TABLE kanban_boards RENAME COLUMN hermes_policy TO orchestrator_policy'))
                        logger.info("Renamed kanban_boards.hermes_policy -> orchestrator_policy")
                    except Exception as exc:
                        logger.debug("Could not rename kanban_boards.hermes_policy: %s", exc)
                elif "hermes_policy" in board_cols and "orchestrator_policy" in board_cols:
                    conn.execute(text("""
                        UPDATE kanban_boards
                        SET orchestrator_policy = hermes_policy
                        WHERE (orchestrator_policy IS NULL OR orchestrator_policy = '')
                          AND hermes_policy IS NOT NULL AND hermes_policy != ''
                    """))
                    conn.execute(text("ALTER TABLE kanban_boards DROP COLUMN hermes_policy"))
                    logger.info("Merged and removed kanban_boards.hermes_policy")
    except Exception as exc:
        logger.warning("Legacy Hermes schema migration failed: %s", exc, exc_info=True)

    try:
        from distr.core.automation.scheduler import ensure_automation_schema

        ensure_automation_schema()
    except Exception as exc:
        logger.warning("Automation schema migration failed: %s", exc)

    # OpenAI / ElevenLabs selectable TTS model settings (+ optional OpenAI STT hints)
    _openai_elevenlabs_tts_columns = [
        ("openai_tts_model", "VARCHAR DEFAULT 'tts-1'"),
        ("openai_tts_instructions", "VARCHAR DEFAULT ''"),
        ("elevenlabs_tts_model", "VARCHAR DEFAULT 'eleven_flash_v2_5'"),
        ("openai_stt_prompt", "VARCHAR DEFAULT ''"),
        ("openai_stt_noise_reduction", "VARCHAR DEFAULT ''"),
    ]
    try:
        with engine.connect() as conn:
            for col, col_def in _openai_elevenlabs_tts_columns:
                try:
                    conn.execute(text(f"ALTER TABLE settings ADD COLUMN {col} {col_def}"))
                    conn.commit()
                    logger.info("Added %s column to settings table", col)
                except Exception as e:
                    if "duplicate column" not in str(e).lower():
                        logger.debug("Could not add %s to settings: %s", col, e)
    except Exception as e:
        logger.debug("OpenAI/ElevenLabs TTS model settings migration: %s", e)

    # Conversation-first workflow studio task metadata.
    _chat_studio_columns = [
        ("project_id", "INTEGER DEFAULT NULL"),
        ("route_mode", "VARCHAR DEFAULT 'auto'"),
        ("execution_profile", "VARCHAR DEFAULT 'code'"),
        ("autonomy_level", "VARCHAR DEFAULT 'full'"),
    ]
    try:
        with engine.connect() as conn:
            existing = {row[1] for row in conn.execute(text("PRAGMA table_info(chats)"))}
            for col, col_def in _chat_studio_columns:
                if col in existing:
                    continue
                conn.execute(text(f"ALTER TABLE chats ADD COLUMN {col} {col_def}"))
                logger.info("Added chats.%s for workflow studio", col)
            conn.commit()
    except Exception as e:
        logger.warning("Workflow studio chat metadata migration failed: %s", e)

    # A workflow template can execute in several Development threads at once.
    # Persist the owning thread so steering cannot cross those boundaries.
    try:
        with engine.connect() as conn:
            existing = {row[1] for row in conn.execute(text("PRAGMA table_info(auto_workflow_runs)"))}
            if "chat_id" not in existing:
                conn.execute(text("ALTER TABLE auto_workflow_runs ADD COLUMN chat_id INTEGER DEFAULT NULL"))
                logger.info("Added auto_workflow_runs.chat_id for thread-scoped steering")
            conn.execute(text(
                "CREATE INDEX IF NOT EXISTS ix_auto_workflow_runs_chat_status "
                "ON auto_workflow_runs (chat_id, status)"
            ))
            conn.commit()
    except Exception as e:
        logger.warning("Workflow run chat identity migration failed: %s", e)

    # Thread-owned Development time. Tickets only project this value.
    try:
        with engine.connect() as conn:
            existing = {row[1] for row in conn.execute(text("PRAGMA table_info(development_work_items)"))}
            for col, col_def in [
                ("time_accumulated_seconds", "INTEGER NOT NULL DEFAULT 0"),
                ("time_started_at", "DATETIME DEFAULT NULL"),
                ("time_last_activity_at", "DATETIME DEFAULT NULL"),
                ("time_paused", "BOOLEAN NOT NULL DEFAULT 1"),
            ]:
                if col not in existing:
                    conn.execute(text(f"ALTER TABLE development_work_items ADD COLUMN {col} {col_def}"))
                    logger.info("Added development_work_items.%s", col)
            # Keep the oldest ticket as the durable owner if legacy data linked
            # several tickets to one thread. The other tickets remain intact and
            # can be deliberately relinked through Development.
            # A chat may own several tickets (a comment, a follow-up, a
            # reorder). The old unique index blocked that and made "create a
            # ticket" fail with a constraint error whenever the chat already
            # had one. Drop it and keep a plain index for lookups; the
            # one-ticket-per-thread rule lives in the Development work item.
            conn.execute(text("DROP INDEX IF EXISTS ux_kanban_tickets_source_chat"))
            conn.execute(text(
                "CREATE INDEX IF NOT EXISTS ix_kanban_tickets_source_chat "
                "ON kanban_tickets (source_chat_id)"
            ))
            # Remove only references whose root row definitively no longer
            # exists. Richer projection backfills run through the Development
            # integrity service after module initialization.
            conn.execute(text(
                "DELETE FROM development_work_items WHERE chat_id NOT IN ("
                "SELECT id FROM chats WHERE parent_id IS NULL)"
            ))
            conn.execute(text(
                "UPDATE kanban_tickets SET source_chat_id = NULL "
                "WHERE source_chat_id IS NOT NULL AND source_chat_id NOT IN ("
                "SELECT id FROM chats WHERE parent_id IS NULL)"
            ))
            conn.commit()
    except Exception as e:
        logger.warning("Development thread time migration failed: %s", e)

    # Preserve existing route choices while retiring the removed legacy backend.
    try:
        legacy_backend = "ki" + "ro"
        with engine.connect() as conn:
            for column in (
                "project_cli_low_backend",
                "project_cli_medium_backend",
                "project_cli_high_backend",
            ):
                conn.execute(text(
                    f"UPDATE settings SET {column} = 'kilocode' WHERE lower({column}) = :legacy"
                ), {"legacy": legacy_backend})
            conn.commit()
    except Exception as e:
        logger.warning("Legacy Development route migration failed: %s", e)

    try:
        with engine.connect() as conn:
            existing_settings_cols = {
                row[1] for row in conn.execute(text("PRAGMA table_info(settings)")).fetchall()
            }
    except Exception:
        existing_settings_cols = set()

    for col, col_def in (
        ("fishaudio_enabled", "BOOLEAN DEFAULT 0"),
        ("fishaudio_key", "VARCHAR DEFAULT ''"),
        ("fishaudio_voice", "VARCHAR DEFAULT '9a9cf47702da476aa4629e2506d4a857'"),
        ("fishaudio_tts_model", "VARCHAR DEFAULT 's2.1-pro-free'"),
        ("bargein_mode", "VARCHAR DEFAULT 'smart'"),
        ("aec_engine", "VARCHAR DEFAULT 'livekit'"),
        ("audio_backend", "VARCHAR DEFAULT 'mediadevices'"),
    ):
        if col in existing_settings_cols:
            continue
        with engine.connect() as conn:
            try:
                conn.execute(text(f"ALTER TABLE settings ADD COLUMN {col} {col_def}"))
                conn.commit()
                logger.info("Added %s column to settings table", col)
            except Exception as e:
                logger.warning("Could not add %s column: %s", col, e)




_LEGACY_INITIATIVE_DEFAULTS = {"'assist'", "'assistive'", "'proactive'", '"assist"'}
_INITIATIVE_DEFAULT_RE = re.compile(
    r"""(\binitiative_level\s+VARCHAR\s+DEFAULT\s+)(?:'assist'|'assistive'|'proactive'|"assist")""", re.I)


def align_initiative_level_default(engine) -> dict:
    """Make the settings.initiative_level SQL DEFAULT 'operate' (Standard), matching the code.

    SQLite can't ALTER a column default, so the settings table is rebuilt inside one
    transaction: create a copy whose CREATE statement differs only in that DEFAULT, copy every
    row column-for-column, check the copy is identical, swap it in. Any mismatch rolls back and
    leaves the table untouched. Idempotent: does nothing once the default is not a legacy alias.
    """
    raw = engine.raw_connection()
    try:
        conn = raw.driver_connection if hasattr(raw, "driver_connection") else raw.connection
        info = conn.execute("PRAGMA table_info(settings)").fetchall()
        column = next((row for row in info if row[1] == "initiative_level"), None)
        if column is None or str(column[4] or "").strip() not in _LEGACY_INITIATIVE_DEFAULTS:
            return {"changed": False, "default": column[4] if column else None}
        row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='settings'").fetchone()
        create_sql = str(row[0] or "") if row else ""
        new_sql, hits = _INITIATIVE_DEFAULT_RE.subn(lambda m: m.group(1) + "'operate'", create_sql)
        head = re.match(r'\s*CREATE\s+TABLE\s+("settings"|settings|`settings`|\[settings\])\s*\(', new_sql, re.I)
        if hits != 1 or head is None:
            logger.warning("initiative_level default left as %s: unexpected settings schema", column[4])
            return {"changed": False, "default": column[4], "reason": "unexpected schema"}
        others = conn.execute("SELECT type, name FROM sqlite_master WHERE tbl_name='settings' AND name!='settings'").fetchall()
        temp_sql = "CREATE TABLE settings__initiative_default" + new_sql[head.end() - 1:]
        names = [r[1] for r in info]
        cols = ", ".join('"' + n.replace('"', '""') + '"' for n in names)
        fk = conn.execute("PRAGMA foreign_keys").fetchone()[0]
        previous_isolation = conn.isolation_level
        conn.isolation_level = None  # explicit transaction control below
        try:
            if fk:
                conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("BEGIN IMMEDIATE")
            try:
                before = conn.execute(f"SELECT {cols} FROM settings ORDER BY rowid").fetchall()
                conn.execute("DROP TABLE IF EXISTS settings__initiative_default")
                conn.execute(temp_sql)
                conn.execute(f"INSERT INTO settings__initiative_default ({cols}) SELECT {cols} FROM settings ORDER BY rowid")
                copied = conn.execute(f"SELECT {cols} FROM settings__initiative_default ORDER BY rowid").fetchall()
                if copied != before:
                    raise RuntimeError("settings copy differs from the original")
                for kind, name in others:
                    if kind in ("index", "trigger") and not str(name).startswith("sqlite_autoindex"):
                        raise RuntimeError(f"settings has a {kind} ({name}); not rebuilding automatically")
                conn.execute("DROP TABLE settings")
                conn.execute("ALTER TABLE settings__initiative_default RENAME TO settings")
                after_info = conn.execute("PRAGMA table_info(settings)").fetchall()
                after = conn.execute(f"SELECT {cols} FROM settings ORDER BY rowid").fetchall()
                expected_info = [tuple(r) if r[1] != "initiative_level" else (*tuple(r)[:4], "'operate'", r[5])
                                 for r in info]
                if after != before or [tuple(r) for r in after_info] != expected_info:
                    raise RuntimeError("settings changed beyond the initiative_level default")
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        finally:
            if fk:
                conn.execute("PRAGMA foreign_keys=ON")
            conn.isolation_level = previous_isolation
        logger.info("Aligned settings.initiative_level SQL default %s -> 'operate' (%d row(s) kept)", column[4], len(before))
        return {"changed": True, "from": column[4], "default": "'operate'", "rows": len(before)}
    except Exception as e:
        logger.warning("Could not align the initiative_level default (left as is): %s", e)
        return {"changed": False, "error": str(e)}
    finally:
        raw.close()


def _drop_settings_columns(engine, columns) -> None:
    """Idempotently drop columns from the settings table (SQLite >= 3.35 DROP COLUMN, else rebuild)."""
    import sqlite3 as _sqlite3
    try:
        with engine.connect() as conn:
            existing = [row[1] for row in conn.execute(text("PRAGMA table_info(settings)")).fetchall()]
            to_drop = [c for c in columns if c in existing]
            if not to_drop:
                return
            if _sqlite3.sqlite_version_info >= (3, 35, 0):
                for col in to_drop:
                    conn.execute(text(f'ALTER TABLE settings DROP COLUMN "{col}"'))
            else:
                # Old SQLite: rebuild from the ORM model (which no longer has the columns).
                keep = [c for c in existing if c not in to_drop]
                conn.execute(text("ALTER TABLE settings RENAME TO settings__old"))
                from distr.core.db import Settings as _SettingsModel
                _SettingsModel.__table__.create(bind=conn)
                new_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(settings)")).fetchall()}
                shared = ", ".join(f'"{c}"' for c in keep if c in new_cols)
                conn.execute(text(f"INSERT INTO settings ({shared}) SELECT {shared} FROM settings__old"))
                conn.execute(text("DROP TABLE settings__old"))
            conn.commit()
            logger.info("Dropped retired settings columns: %s", ", ".join(to_drop))
    except Exception as e:
        logger.warning("Could not drop retired settings columns %s: %s", columns, e)


def ensure_plan_db_links_table(engine) -> None:
    """Additive, idempotent: CREATE TABLE / INDEX IF NOT EXISTS for plan_db_links (no password column)."""
    from sqlalchemy.schema import CreateIndex, CreateTable
    from distr.core.db.workflow import PlanDbLink
    try:
        with engine.connect() as conn:
            conn.execute(CreateTable(PlanDbLink.__table__, if_not_exists=True))
            for index in PlanDbLink.__table__.indexes:
                conn.execute(CreateIndex(index, if_not_exists=True))
            conn.commit()
    except Exception as e:
        logger.warning("Could not ensure plan_db_links table: %s", e)


def ensure_incoming_dismissal_snapshot_columns(engine) -> None:
    """Additive receipt text/snapshots and a durable local history-visibility flag."""
    try:
        with engine.connect() as conn:
            rows = conn.execute(text("PRAGMA table_info(incoming_proposal_dismissals)")).fetchall()
            if not rows:
                return  # table not created yet; create_all builds it with the columns
            have = {row[1] for row in rows}
            for column in ("title", "summary", "snapshot"):
                if column not in have:
                    conn.execute(text(f"ALTER TABLE incoming_proposal_dismissals ADD COLUMN {column} TEXT"))
                    logger.info("Added %s column to incoming_proposal_dismissals", column)
            if 'history_hidden' not in have:
                conn.execute(text('ALTER TABLE incoming_proposal_dismissals ADD COLUMN history_hidden INTEGER NOT NULL DEFAULT 0'))
            conn.commit()
    except Exception as e:
        logger.warning("Could not ensure incoming_proposal_dismissals snapshot columns: %s", e)

def ensure_source_reply_claim_scope_columns(engine) -> None:
    """Keep the identity of outbound claims readable independently of their payload."""
    with engine.begin() as conn:
        columns = {row[1] for row in conn.execute(text("PRAGMA table_info(source_reply_drafts)"))}
        if not columns:
            return  # Fresh databases get both columns from the model.
        if "claimed_response_id" not in columns:
            conn.execute(text("ALTER TABLE source_reply_drafts ADD COLUMN claimed_response_id INTEGER"))
        if "claimed_source_key" not in columns:
            conn.execute(text("ALTER TABLE source_reply_drafts ADD COLUMN claimed_source_key VARCHAR"))


def ensure_ticket_lane_history_table(engine) -> None:
    """Additive, idempotent: CREATE TABLE / INDEX IF NOT EXISTS for kanban_ticket_lane_history.

    created_at is naive UTC (see distr.core.db.time.utc_now_naive).
    """
    from sqlalchemy.schema import CreateIndex, CreateTable
    from distr.core.db.kanban import KanbanTicketLaneHistory
    try:
        with engine.connect() as conn:
            conn.execute(CreateTable(KanbanTicketLaneHistory.__table__, if_not_exists=True))
            for index in KanbanTicketLaneHistory.__table__.indexes:
                conn.execute(CreateIndex(index, if_not_exists=True))
            conn.commit()
    except Exception as e:
        logger.warning("Could not ensure kanban_ticket_lane_history table: %s", e)
