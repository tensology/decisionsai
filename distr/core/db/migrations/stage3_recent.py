"""Stage 3 migrations: execution settings, complexity routing, planning, and recent schema."""
import logging
from sqlalchemy import text, inspect
from distr.core.db import engine, Session, Base, Settings
from distr.core.hotkeys import DEFAULTS as HOTKEY_DEFAULTS
from .helpers import (
    _migrate_legacy_hermes_schema_to_orchestrator,
    align_initiative_level_default,
    _drop_settings_columns,
    ensure_plan_db_links_table,
    ensure_incoming_dismissal_snapshot_columns,
    ensure_source_reply_claim_scope_columns,
    ensure_ticket_lane_history_table,
)

logger = logging.getLogger(__name__)


def run_stage3_migrations():
    # Ticket Board/project execution settings columns on settings table
    _kanban_settings_columns = [
        ("kanban_cli_tool", "VARCHAR DEFAULT ''"),
        ("kanban_cli_auth", "VARCHAR DEFAULT ''"),
        ("project_cli_auto_refresh_enabled", "BOOLEAN DEFAULT 1"),
        ("project_cli_low_backend", "VARCHAR DEFAULT 'cursor'"),
        ("project_cli_low_model", "VARCHAR DEFAULT 'auto'"),
        ("project_cli_low_model_provider", "VARCHAR DEFAULT ''"),
        ("project_cli_medium_backend", "VARCHAR DEFAULT 'codex'"),
        ("project_cli_medium_model", "VARCHAR DEFAULT 'auto'"),
        ("project_cli_medium_model_provider", "VARCHAR DEFAULT ''"),
        ("project_cli_high_backend", "VARCHAR DEFAULT 'codex'"),
        ("project_cli_high_model", "VARCHAR DEFAULT 'gpt-5.3-codex'"),
        ("project_cli_high_model_provider", "VARCHAR DEFAULT ''"),
        ("project_cli_low_codex_intelligence", "VARCHAR DEFAULT ''"),
        ("project_cli_low_codex_speed", "VARCHAR DEFAULT ''"),
        ("project_cli_medium_codex_intelligence", "VARCHAR DEFAULT ''"),
        ("project_cli_medium_codex_speed", "VARCHAR DEFAULT ''"),
        ("project_cli_high_codex_intelligence", "VARCHAR DEFAULT ''"),
        ("project_cli_high_codex_speed", "VARCHAR DEFAULT ''"),
        ("development_hot_corner_pinned_project_ids", "TEXT DEFAULT '[]'"),
        ("development_pinned_board_keys", "TEXT"),
        ("dev_routine_auto_approve_projects", "VARCHAR DEFAULT '[]'"),
        ("_kanban_migration_done", "BOOLEAN DEFAULT 0"),
    ]
    try:
        with engine.connect() as conn:
            for col, col_def in _kanban_settings_columns:
                try:
                    conn.execute(text(f"ALTER TABLE settings ADD COLUMN {col} {col_def}"))
                    conn.commit()
                    logger.info(f"Added {col} column to settings table")
                except Exception as e:
                    if "duplicate column" not in str(e).lower():
                        logger.debug(f"Could not add {col} to settings: {e}")
    except Exception as e:
        logger.debug(f"Ticket Board settings migration: {e}")

    _cli_fallback_columns = [
        ("project_cli_low_fallback_backend", "VARCHAR DEFAULT ''"),
        ("project_cli_low_fallback_model", "VARCHAR DEFAULT ''"),
        ("project_cli_medium_fallback_backend", "VARCHAR DEFAULT ''"),
        ("project_cli_medium_fallback_model", "VARCHAR DEFAULT ''"),
        ("project_cli_high_fallback_backend", "VARCHAR DEFAULT ''"),
        ("project_cli_high_fallback_model", "VARCHAR DEFAULT ''"),
        ("project_cli_low_fallback_model_provider", "VARCHAR DEFAULT ''"),
        ("project_cli_medium_fallback_model_provider", "VARCHAR DEFAULT ''"),
        ("project_cli_high_fallback_model_provider", "VARCHAR DEFAULT ''"),
    ]
    try:
        with engine.connect() as conn:
            for col, col_def in _cli_fallback_columns:
                try:
                    conn.execute(text(f"ALTER TABLE settings ADD COLUMN {col} {col_def}"))
                    conn.commit()
                    logger.info(f"Added {col} column to settings table")
                except Exception as e:
                    if "duplicate column" not in str(e).lower():
                        logger.debug(f"Could not add {col} to settings: {e}")
    except Exception as e:
        logger.debug(f"CLI fallback settings migration: {e}")

    # autocol 2026-10-22: per-tier Auto flags for Complexity routing (additive, idempotent)
    try:
        with engine.connect() as conn:
            for col in ("project_cli_low_auto", "project_cli_medium_auto", "project_cli_high_auto"):
                try:
                    conn.execute(text(f"ALTER TABLE settings ADD COLUMN {col} BOOLEAN DEFAULT 0"))
                    conn.commit()
                    logger.info(f"Added {col} column to settings table")
                except Exception as e:
                    if "duplicate column" not in str(e).lower():
                        logger.debug(f"Could not add {col} to settings: {e}")
    except Exception as e:
        logger.debug(f"Complexity tier Auto migration: {e}")

    # automodel 2026-10-22: global automation CLI route (additive, nullable, idempotent)
    _automation_cli_columns = [
        ("automation_cli_backend", "VARCHAR DEFAULT ''"),
        ("automation_cli_model_provider", "VARCHAR DEFAULT ''"),
        ("automation_cli_model", "VARCHAR DEFAULT ''"),
    ]
    try:
        with engine.connect() as conn:
            for col, col_def in _automation_cli_columns:
                try:
                    conn.execute(text(f"ALTER TABLE settings ADD COLUMN {col} {col_def}"))
                    conn.commit()
                    logger.info(f"Added {col} column to settings table")
                except Exception as e:
                    if "duplicate column" not in str(e).lower():
                        logger.debug(f"Could not add {col} to settings: {e}")
    except Exception as e:
        logger.debug(f"Automation CLI route settings migration: {e}")

    # mcpcols 2026-10-22: MCP server mode settings (additive, idempotent)
    _mcp_server_columns = [
        ("mcp_server_enabled", "BOOLEAN DEFAULT 0"),
        ("mcp_server_relay_vendors", "VARCHAR DEFAULT ''"),
    ]
    try:
        with engine.connect() as conn:
            for col, col_def in _mcp_server_columns:
                try:
                    conn.execute(text(f"ALTER TABLE settings ADD COLUMN {col} {col_def}"))
                    conn.commit()
                    logger.info(f"Added {col} column to settings table")
                except Exception as e:
                    if "duplicate column" not in str(e).lower():
                        logger.debug(f"Could not add {col} to settings: {e}")
    except Exception as e:
        logger.debug(f"MCP server mode settings migration: {e}")

    # Add color column to kanban_boards table
    try:
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE kanban_boards ADD COLUMN color VARCHAR"))
                conn.commit()
                logger.info("Added color column to kanban_boards table")
            except Exception as e:
                if "duplicate column" not in str(e).lower():
                    logger.debug(f"Could not add color to kanban_boards: {e}")
    except Exception as e:
        logger.debug(f"Ticket Board color migration: {e}")

    # Add position column to kanban_boards table
    try:
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE kanban_boards ADD COLUMN position INTEGER DEFAULT 0"))
                conn.commit()
                logger.info("Added position column to kanban_boards table")
            except Exception as e:
                if "duplicate column" not in str(e).lower():
                    logger.debug(f"Could not add position to kanban_boards: {e}")
    except Exception as e:
        logger.debug(f"Ticket Board position migration: {e}")

    # Initiative settings columns
    initiative_columns = [
        ("initiative_level", "VARCHAR DEFAULT 'operate'"),
        ("initiative_allow_telegram", "BOOLEAN DEFAULT 0"),
        ("initiative_allow_routine_tasks", "BOOLEAN DEFAULT 0"),
        ("initiative_scan_boards", "BOOLEAN DEFAULT 1"),
        ("initiative_scan_external_boards", "BOOLEAN DEFAULT 0"),
        ("initiative_scan_email", "BOOLEAN DEFAULT 0"),
        ("initiative_scan_whatsapp", "BOOLEAN DEFAULT 1"),
        ("initiative_scan_telegram", "BOOLEAN DEFAULT 1"),
        ("initiative_suggest_backlog_promotion", "BOOLEAN DEFAULT 1"),
        ("initiative_allow_ticket_lane_moves", "BOOLEAN DEFAULT 0"),
        ("initiative_allow_workflow_start", "BOOLEAN DEFAULT 0"),
        ("initiative_allow_project_cli", "BOOLEAN DEFAULT 0"),
        ("initiative_ask_external_comms", "BOOLEAN DEFAULT 1"),
        ("initiative_ask_file_changes", "BOOLEAN DEFAULT 1"),
        ("initiative_ask_sensitive", "BOOLEAN DEFAULT 1"),
        ("initiative_telegram_notify_suggestions", "BOOLEAN DEFAULT 0"),
        ("initiative_recommendations", "BOOLEAN DEFAULT 0"),
        ("initiative_own_channel", "VARCHAR DEFAULT ''"),
        ("initiative_owner_whatsapp", "VARCHAR DEFAULT ''"),
        ("initiative_awareness_depth", "VARCHAR DEFAULT 'tier_ab'"),
        ("initiative_awareness_screens", "VARCHAR DEFAULT 'all'"),
        ("initiative_suggestion_budget_per_day", "INTEGER DEFAULT 6"),
        ("initiative_interrupt_threshold", "FLOAT DEFAULT 0.85"),
        ("initiative_visual_capture_seconds", "INTEGER DEFAULT 900"),
        ("initiative_monitored_urls", "VARCHAR DEFAULT ''"),
        ("initiative_quiet_hours_start", "INTEGER DEFAULT 22"),
        ("initiative_quiet_hours_end", "INTEGER DEFAULT 7"),
        ("incoming_proposals_auto_accept_projects", "VARCHAR DEFAULT '[]'"),
        ("whatsapp_intake_approval_enabled", "BOOLEAN DEFAULT 1"),
        ("workflow_routine_skip_checkpoints", "BOOLEAN DEFAULT 1"),
        ("work_contract_v2_enabled", "BOOLEAN DEFAULT 1"),
        ("turn_arbiter_enabled", "BOOLEAN DEFAULT 1"),
        ("work_readiness_gate_enabled", "BOOLEAN DEFAULT 1"),
        ("trust_kernel_mode", "VARCHAR DEFAULT 'off'"),
        ("trust_verifier_enabled", "BOOLEAN DEFAULT 1"),
        ("trust_sandbox_backend", "VARCHAR DEFAULT 'auto'"),
        ("outcome_routing_enabled", "BOOLEAN DEFAULT 1"),
        ("work_auto_repair_enabled", "BOOLEAN DEFAULT 1"),
        ("work_auto_repair_max_attempts", "INTEGER DEFAULT 2"),
        ("trust_receipt_retention_days", "INTEGER DEFAULT 365"),
        ("recon_scout_enabled", "BOOLEAN DEFAULT 1"),
        ("adversarial_review_enabled", "BOOLEAN DEFAULT 1"),
        ("speculative_candidates_enabled", "BOOLEAN DEFAULT 0"),
        ("speculative_candidate_count", "INTEGER DEFAULT 2"),
        ("speculative_cost_cap_usd", "FLOAT DEFAULT 2.0"),
        ("orchestrator_debug_enabled", "BOOLEAN DEFAULT 0"),
        ("planning_dev_server_url", "VARCHAR DEFAULT ''"),
    ]
    for col_name, col_type in initiative_columns:
        try:
            with Session() as session:
                session.execute(text(f"SELECT {col_name} FROM settings LIMIT 1"))
        except Exception:
            with engine.connect() as conn:
                try:
                    conn.execute(text(f"ALTER TABLE settings ADD COLUMN {col_name} {col_type}"))
                    conn.commit()
                    logger.info(f"Added {col_name} column to settings table")
                except Exception as e:
                    if "duplicate column" not in str(e).lower():
                        logger.warning(f"Could not add {col_name} column: {e}")

    # Older installs created initiative_level with SQL DEFAULT 'assist' (Assist was folded into
    # Standard on 11 Nov 2026). SQLite can't change a column default without rebuilding the
    # settings table, so store the canonical value instead: legacy aliases and blanks become
    # 'operate' (Standard), exactly what migrate_initiative_level() already reads them as.
    # observe/operate/own are never touched.
    try:
        with engine.connect() as conn:
            result = conn.execute(text(
                "UPDATE settings SET initiative_level='operate' "
                "WHERE initiative_level IS NULL OR TRIM(initiative_level)='' "
                "OR LOWER(TRIM(initiative_level)) IN ('assist','assistive','proactive')"))
            conn.commit()
            if getattr(result, "rowcount", 0):
                logger.info("Normalized legacy initiative_level to 'operate' (Standard) on %s row(s)", result.rowcount)
    except Exception as e:
        logger.debug(f"Initiative level normalization skipped: {e}")

    # The value is canonical now; align the SQL column DEFAULT too (12 Nov 2026), so a fresh
    # row can never be created as 'assist'. Rebuilds only the settings table, keeps every row.
    align_initiative_level_default(engine)

    # Migrate always_confirm_file_operations value to initiative_ask_file_changes
    try:
        with Session() as session:
            settings = session.query(Settings).first()
            if settings and hasattr(settings, 'always_confirm_file_operations') and hasattr(settings, 'initiative_ask_file_changes'):
                if settings.initiative_ask_file_changes is None:
                    settings.initiative_ask_file_changes = settings.always_confirm_file_operations
                    session.commit()
                    logger.info("Migrated always_confirm_file_operations -> initiative_ask_file_changes")
    except Exception as e:
        logger.debug(f"Initiative migration: {e}")

    # Add send_to_cli column to kanban_boards
    try:
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE kanban_boards ADD COLUMN send_to_cli BOOLEAN DEFAULT 0"))
                conn.commit()
                logger.info("Added send_to_cli column to kanban_boards table")
            except Exception as e:
                if "duplicate column" not in str(e).lower():
                    logger.debug(f"Could not add send_to_cli to kanban_boards: {e}")
    except Exception as e:
        logger.debug(f"Ticket Board send_to_cli migration: {e}")

    # Add archived column to kanban_boards
    try:
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE kanban_boards ADD COLUMN archived BOOLEAN DEFAULT 0"))
                conn.commit()
                logger.info("Added archived column to kanban_boards table")
            except Exception as e:
                if "duplicate column" not in str(e).lower():
                    logger.debug(f"Could not add archived to kanban_boards: {e}")
    except Exception as e:
        logger.debug(f"Ticket Board archived migration: {e}")

    # ── Ticket send_to_cli ──
    try:
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE kanban_tickets ADD COLUMN send_to_cli BOOLEAN DEFAULT 0"))
                conn.commit()
                logger.info("Added send_to_cli column to kanban_tickets table")
            except Exception as e:
                if "duplicate column" not in str(e).lower():
                    logger.debug(f"Could not add send_to_cli to kanban_tickets: {e}")
    except Exception as e:
        logger.debug(f"Ticket Board send_to_cli migration: {e}")

    # ── Ticket Board time tracking fields on local tickets ──
    for _tcol, _ttype, _tdef in [
        ("time_estimate", "VARCHAR", "NULL"),
        ("time_spent", "VARCHAR", "NULL"),
        ("workflow_queue_position", "INTEGER", "0"),
        ("context_notes", "TEXT", "NULL"),
    ]:
        try:
            with Session() as s:
                s.execute(text(f"SELECT {_tcol} FROM kanban_tickets LIMIT 1"))
        except Exception:
            try:
                with engine.connect() as conn:
                    conn.execute(text(f"ALTER TABLE kanban_tickets ADD COLUMN {_tcol} {_ttype} DEFAULT {_tdef}"))
                    conn.commit()
                    logger.info(f"Added {_tcol} column to kanban_tickets table")
            except Exception as e:
                if "duplicate column" not in str(e).lower():
                    logger.warning(f"Could not add {_tcol} to kanban_tickets: {e}")

    # ── skin_sizes table ──
    try:
        with engine.connect() as conn:
            conn.execute(text(
                "CREATE TABLE IF NOT EXISTS skin_sizes ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "skin_slug VARCHAR NOT NULL UNIQUE, "
                "size_px INTEGER NOT NULL DEFAULT 180"
                ")"
            ))
            conn.commit()
            logger.info("Ensured skin_sizes table exists")
    except Exception as e:
        logger.debug(f"skin_sizes table migration: {e}")

    # ── Workflow–StepRunner Unification: add new columns to auto_workflow* tables ──
    # These columns were added to the SQLAlchemy models but existing databases
    # need ALTER TABLE to pick them up.

    # auto_workflows: workflow_type, chat_id, context_rules, workflow_input
    try:
        with engine.connect() as conn:
            result = conn.execute(text("SELECT name FROM sqlite_master WHERE type='table' AND name='auto_workflows'"))
            if result.fetchone():
                for col, col_def in [
                    ("workflow_type", "VARCHAR DEFAULT 'manual'"),
                    ("chat_id", "INTEGER"),
                    ("context_rules", "TEXT"),
                    ("workflow_input", "TEXT"),
                    ("run_settings", "TEXT"),
                ]:
                    try:
                        conn.execute(text(f"ALTER TABLE auto_workflows ADD COLUMN {col} {col_def}"))
                        conn.commit()
                        logger.info(f"Added {col} column to auto_workflows table")
                    except Exception as e:
                        if "duplicate column" not in str(e).lower():
                            logger.warning(f"Could not add {col} column to auto_workflows: {e}")
    except Exception as e:
        logger.debug(f"Workflow unification migration (auto_workflows): {e}")

    # auto_workflows: safety_mode, safety_frozen_scope, pre_chain, post_chain, verification_template
    try:
        with engine.connect() as conn:
            result = conn.execute(text("SELECT name FROM sqlite_master WHERE type='table' AND name='auto_workflows'"))
            if result.fetchone():
                for col, col_def in [
                    ("safety_mode", "VARCHAR"),
                    ("safety_frozen_scope", "VARCHAR"),
                    ("pre_chain", "TEXT"),
                    ("post_chain", "TEXT"),
                    ("verification_template", "VARCHAR"),
                ]:
                    try:
                        conn.execute(text(f"ALTER TABLE auto_workflows ADD COLUMN {col} {col_def}"))
                        conn.commit()
                        logger.info(f"Added {col} column to auto_workflows table")
                    except Exception as e:
                        if "duplicate column" not in str(e).lower():
                            logger.warning(f"Could not add {col} column to auto_workflows: {e}")
    except Exception as e:
        logger.debug(f"Safety and skill-chaining migration (auto_workflows): {e}")

    # auto_workflow_steps: verification, step_type, config, tool_used, routing_path
    try:
        with engine.connect() as conn:
            result = conn.execute(text("SELECT name FROM sqlite_master WHERE type='table' AND name='auto_workflow_steps'"))
            if result.fetchone():
                for col, col_def in [
                    ("verification", "TEXT"),
                    ("step_type", "VARCHAR DEFAULT 'agent_instruction'"),
                    ("config", "TEXT"),
                    ("tool_used", "VARCHAR"),
                    ("routing_path", "TEXT"),
                ]:
                    try:
                        conn.execute(text(f"ALTER TABLE auto_workflow_steps ADD COLUMN {col} {col_def}"))
                        conn.commit()
                        logger.info(f"Added {col} column to auto_workflow_steps table")
                    except Exception as e:
                        if "duplicate column" not in str(e).lower():
                            logger.warning(f"Could not add {col} column to auto_workflow_steps: {e}")
    except Exception as e:
        logger.debug(f"Workflow unification migration (auto_workflow_steps): {e}")

    # Handle database migration for load_on_startup column in settings table
    try:
        with Session() as session:
            session.execute(text("SELECT load_on_startup FROM settings LIMIT 1"))
    except Exception:
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN load_on_startup BOOLEAN DEFAULT 1"))
                conn.commit()
                logger.info("Added load_on_startup column to settings table")
            except Exception as e:
                logger.warning(f"Could not add load_on_startup column: {e}")

    # Dictation hotkey settings
    for _col_name, _col_type in [
        ("dictation_hotkey_enabled", f"BOOLEAN DEFAULT {int(HOTKEY_DEFAULTS['dictation_hotkey_enabled'])}"),
        ("dictation_hotkey_modifier", f"VARCHAR DEFAULT '{HOTKEY_DEFAULTS['dictation_hotkey_modifier']}'"),
        ("dictation_hotkey_key", f"VARCHAR DEFAULT '{HOTKEY_DEFAULTS['dictation_hotkey_key']}'"),
        ("ticket_dictation_hotkey_enabled", f"BOOLEAN DEFAULT {int(HOTKEY_DEFAULTS['ticket_dictation_hotkey_enabled'])}"),
        ("ticket_dictation_hotkey_modifier", f"VARCHAR DEFAULT '{HOTKEY_DEFAULTS['ticket_dictation_hotkey_modifier']}'"),
        ("ticket_dictation_hotkey_key", f"VARCHAR DEFAULT '{HOTKEY_DEFAULTS['ticket_dictation_hotkey_key']}'"),
        ("instant_dictation", "BOOLEAN DEFAULT 1"),
        ("dictation_ticket_use_llm", "BOOLEAN DEFAULT 1"),
        ("dictation_ticket_model", "VARCHAR DEFAULT 'qwen2.5:0.5b'"),
        ("dictation_ticket_timeout", "VARCHAR DEFAULT '1.2'"),
        ("dictation_ticket_prompt", "TEXT DEFAULT ''"),
    ]:
        try:
            with Session() as session:
                session.execute(text(f"SELECT {_col_name} FROM settings LIMIT 1"))
        except Exception:
            with engine.connect() as conn:
                try:
                    conn.execute(text(f"ALTER TABLE settings ADD COLUMN {_col_name} {_col_type}"))
                    conn.commit()
                    logger.info("Added %s column to settings table", _col_name)
                except Exception as e:
                    logger.warning("Could not add %s column: %s", _col_name, e)

    try:
        with engine.connect() as conn:
            conn.execute(text(
                "UPDATE settings "
                "SET dictation_hotkey_modifier = :plain_mod "
                "WHERE dictation_hotkey_modifier = :ticket_mod "
                "AND COALESCE(dictation_hotkey_key, '') = '' "
                "AND ticket_dictation_hotkey_modifier = :ticket_mod "
                "AND COALESCE(ticket_dictation_hotkey_key, '') = ''"
            ), {
                "plain_mod": HOTKEY_DEFAULTS["dictation_hotkey_modifier"],
                "ticket_mod": HOTKEY_DEFAULTS["ticket_dictation_hotkey_modifier"],
            })
            conn.commit()
    except Exception as e:
        logger.debug("Could not separate dictation and ticket dictation defaults: %s", e)

    # Recording shortcut settings
    for _col_name, _col_type in [
        ("recording_hotkey_enabled", "BOOLEAN DEFAULT 1"),
        ("recording_hotkey_modifier", f"VARCHAR DEFAULT '{HOTKEY_DEFAULTS['recording_hotkey_modifier']}'"),
        ("recording_hotkey_key", f"VARCHAR DEFAULT '{HOTKEY_DEFAULTS['recording_hotkey_key']}'"),
        ("skin_nav_hotkey_previous_modifier", f"VARCHAR DEFAULT '{HOTKEY_DEFAULTS['skin_nav_hotkey_previous_modifier']}'"),
        ("skin_nav_hotkey_previous_key", f"VARCHAR DEFAULT '{HOTKEY_DEFAULTS['skin_nav_hotkey_previous_key']}'"),
        ("skin_nav_hotkey_next_modifier", f"VARCHAR DEFAULT '{HOTKEY_DEFAULTS['skin_nav_hotkey_next_modifier']}'"),
        ("skin_nav_hotkey_next_key", f"VARCHAR DEFAULT '{HOTKEY_DEFAULTS['skin_nav_hotkey_next_key']}'"),
        ("skin_select_hotkey_modifier", f"VARCHAR DEFAULT '{HOTKEY_DEFAULTS['skin_select_hotkey_modifier']}'"),
        ("web_hotkey_chat_modifier", f"VARCHAR DEFAULT '{HOTKEY_DEFAULTS['web_hotkey_chat_modifier']}'"),
        ("web_hotkey_chat_key", f"VARCHAR DEFAULT '{HOTKEY_DEFAULTS['web_hotkey_chat_key']}'"),
        ("web_hotkey_projects_modifier", f"VARCHAR DEFAULT '{HOTKEY_DEFAULTS['web_hotkey_projects_modifier']}'"),
        ("web_hotkey_projects_key", f"VARCHAR DEFAULT '{HOTKEY_DEFAULTS['web_hotkey_projects_key']}'"),
        ("web_hotkey_actions_modifier", f"VARCHAR DEFAULT '{HOTKEY_DEFAULTS['web_hotkey_actions_modifier']}'"),
        ("web_hotkey_actions_key", f"VARCHAR DEFAULT '{HOTKEY_DEFAULTS['web_hotkey_actions_key']}'"),
        ("web_hotkey_snippets_modifier", f"VARCHAR DEFAULT '{HOTKEY_DEFAULTS['web_hotkey_snippets_modifier']}'"),
        ("web_hotkey_snippets_key", f"VARCHAR DEFAULT '{HOTKEY_DEFAULTS['web_hotkey_snippets_key']}'"),
        ("web_hotkey_workflows_modifier", f"VARCHAR DEFAULT '{HOTKEY_DEFAULTS['web_hotkey_workflows_modifier']}'"),
        ("web_hotkey_workflows_key", f"VARCHAR DEFAULT '{HOTKEY_DEFAULTS['web_hotkey_workflows_key']}'"),
        ("web_hotkey_automations_modifier", f"VARCHAR DEFAULT '{HOTKEY_DEFAULTS['web_hotkey_automations_modifier']}'"),
        ("web_hotkey_automations_key", f"VARCHAR DEFAULT '{HOTKEY_DEFAULTS['web_hotkey_automations_key']}'"),
        ("web_hotkey_ticket_board_modifier", f"VARCHAR DEFAULT '{HOTKEY_DEFAULTS['web_hotkey_ticket_board_modifier']}'"),
        ("web_hotkey_ticket_board_key", f"VARCHAR DEFAULT '{HOTKEY_DEFAULTS['web_hotkey_ticket_board_key']}'"),
        ("web_hotkey_preferences_modifier", f"VARCHAR DEFAULT '{HOTKEY_DEFAULTS['web_hotkey_preferences_modifier']}'"),
        ("web_hotkey_preferences_key", f"VARCHAR DEFAULT '{HOTKEY_DEFAULTS['web_hotkey_preferences_key']}'"),
    ]:
        try:
            with Session() as session:
                session.execute(text(f"SELECT {_col_name} FROM settings LIMIT 1"))
        except Exception:
            with engine.connect() as conn:
                try:
                    conn.execute(text(f"ALTER TABLE settings ADD COLUMN {_col_name} {_col_type}"))
                    conn.commit()
                    logger.info("Added %s column to settings table", _col_name)
                except Exception as e:
                    logger.warning("Could not add %s column: %s", _col_name, e)

    # Update existing settings rows to new default skin/size hotkeys:
    # - skin navigation: Control+Command + Left/Right
    # - size controls: Control+Command + Down/Up
    try:
        with engine.connect() as conn:
            conn.execute(text(
                "UPDATE settings "
                "SET skin_nav_hotkey_previous_modifier = :mod, skin_nav_hotkey_previous_key = :prev_key "
                "WHERE skin_nav_hotkey_previous_modifier = 'option_command' AND skin_nav_hotkey_previous_key = 'left_arrow'"
            ), {"mod": HOTKEY_DEFAULTS["skin_nav_hotkey_previous_modifier"], "prev_key": HOTKEY_DEFAULTS["skin_nav_hotkey_previous_key"]})
            conn.execute(text(
                "UPDATE settings "
                "SET skin_nav_hotkey_next_modifier = :mod, skin_nav_hotkey_next_key = :next_key "
                "WHERE skin_nav_hotkey_next_modifier = 'option_command' AND skin_nav_hotkey_next_key = 'right_arrow'"
            ), {"mod": HOTKEY_DEFAULTS["skin_nav_hotkey_next_modifier"], "next_key": HOTKEY_DEFAULTS["skin_nav_hotkey_next_key"]})
            conn.execute(text(
                "UPDATE settings "
                "SET oracle_size_hotkey_decrease_modifier = :mod, oracle_size_hotkey_decrease_key = :down_key "
                "WHERE oracle_size_hotkey_decrease_modifier = 'option_command' AND oracle_size_hotkey_decrease_key = 'left_bracket'"
            ), {"mod": HOTKEY_DEFAULTS["oracle_size_hotkey_decrease_modifier"], "down_key": HOTKEY_DEFAULTS["oracle_size_hotkey_decrease_key"]})
            conn.execute(text(
                "UPDATE settings "
                "SET oracle_size_hotkey_increase_modifier = :mod, oracle_size_hotkey_increase_key = :up_key "
                "WHERE oracle_size_hotkey_increase_modifier = 'option_command' AND oracle_size_hotkey_increase_key = 'right_bracket'"
            ), {"mod": HOTKEY_DEFAULTS["oracle_size_hotkey_increase_modifier"], "up_key": HOTKEY_DEFAULTS["oracle_size_hotkey_increase_key"]})
            conn.commit()
            logger.info("Updated existing shortcut rows to new Control+Command arrow defaults")
    except Exception as e:
        logger.warning("Could not update existing shortcut rows to new defaults: %s", e)

    # Handle database migration for whatsapp_messages table
    try:
        with Session() as session:
            session.execute(text("SELECT id FROM whatsapp_messages LIMIT 1"))
    except Exception:
        # Table doesn't exist, create it
        try:
            with engine.connect() as conn:
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS whatsapp_messages (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        message_id VARCHAR NOT NULL UNIQUE,
                        jid VARCHAR NOT NULL,
                        jid_phone VARCHAR,
                        chat_type VARCHAR,
                        sender_jid VARCHAR,
                        sender_phone VARCHAR,
                        sender_push_name VARCHAR,
                        text TEXT,
                        caption TEXT,
                        media_type VARCHAR,
                        media_mime_type VARCHAR,
                        media_filename VARCHAR,
                        media_local_path VARCHAR,
                        media_file_length INTEGER,
                        media_duration INTEGER,
                        whatsapp_timestamp INTEGER,
                        from_me BOOLEAN DEFAULT 0,
                        raw_data TEXT,
                        processed BOOLEAN DEFAULT 0,
                        processed_date DATETIME,
                        snapshot_group VARCHAR,
                        agent_chat_id INTEGER,
                        created_date DATETIME DEFAULT CURRENT_TIMESTAMP,
                        modified_date DATETIME DEFAULT CURRENT_TIMESTAMP
                    )
                """))
                conn.commit()
                logger.info("Created whatsapp_messages table")
        except Exception as e:
            logger.warning(f"Could not create whatsapp_messages table: {e}")

    # ── WhatsApp phone links table ──────────────────────────────────────────
    try:
        with engine.connect() as conn:
            result = conn.execute(text("SELECT name FROM sqlite_master WHERE type='table' AND name='whatsapp_phone_links'"))
            if not result.fetchone():
                conn.execute(text("""
                    CREATE TABLE whatsapp_phone_links (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        board_id INTEGER NOT NULL REFERENCES kanban_boards(id),
                        phone_jid VARCHAR NOT NULL,
                        phone_number VARCHAR,
                        contact_name VARCHAR,
                        auto_snapshot BOOLEAN DEFAULT 0,
                        created_date DATETIME DEFAULT CURRENT_TIMESTAMP
                    )
                """))
                conn.commit()
                logger.info("Created whatsapp_phone_links table")
    except Exception as e:
        logger.warning(f"Could not create whatsapp_phone_links table: {e}")

    # A conversation can be linked to multiple projects without moving older links.
    try:
        from ..whatsapp_links_schema import ensure_whatsapp_board_link_schema
        ensure_whatsapp_board_link_schema(engine)
    except Exception as e:
        logger.warning(f"Could not ensure board-scoped WhatsApp conversation links: {e}")

    # ── WhatsApp compose drafts (unsent reply text per chat) ─────────────────
    try:
        with engine.connect() as conn:
            result = conn.execute(text("SELECT name FROM sqlite_master WHERE type='table' AND name='whatsapp_compose_drafts'"))
            if not result.fetchone():
                conn.execute(text("""
                    CREATE TABLE whatsapp_compose_drafts (
                        jid_phone VARCHAR PRIMARY KEY,
                        jid VARCHAR,
                        chat_type VARCHAR DEFAULT 'private',
                        contact_name VARCHAR,
                        draft_text TEXT NOT NULL DEFAULT '',
                        source VARCHAR DEFAULT 'user',
                        board_id INTEGER,
                        updated_date DATETIME DEFAULT CURRENT_TIMESTAMP
                    )
                """))
                conn.commit()
                logger.info("Created whatsapp_compose_drafts table")
    except Exception as e:
        logger.warning(f"Could not create whatsapp_compose_drafts table: {e}")

    # ── Add whatsapp_message_id / whatsapp_message_wa_id to kanban_tickets ──
    for _wcol, _wtype, _wdef in [
        ("whatsapp_message_id", "INTEGER", "NULL"),
        ("whatsapp_message_wa_id", "VARCHAR", "NULL"),
    ]:
        try:
            with Session() as s:
                s.execute(text(f"SELECT {_wcol} FROM kanban_tickets LIMIT 1"))
        except Exception:
            try:
                with engine.connect() as conn:
                    conn.execute(text(f"ALTER TABLE kanban_tickets ADD COLUMN {_wcol} {_wtype} DEFAULT {_wdef}"))
                    conn.commit()
                    logger.info(f"Added {_wcol} column to kanban_tickets table")
            except Exception as e:
                if "duplicate column" not in str(e).lower():
                    logger.warning(f"Could not add {_wcol} to kanban_tickets: {e}")

    # ── WhatsApp messages: add missing columns to existing tables ──
    for _wcol, _wtype, _wdef in [
        ("snapshot_group", "VARCHAR", "NULL"),
        ("agent_chat_id", "INTEGER", "NULL"),
        ("media_duration", "INTEGER", "NULL"),
    ]:
        try:
            with Session() as s:
                s.execute(text(f"SELECT {_wcol} FROM whatsapp_messages LIMIT 1"))
        except Exception:
            try:
                with engine.connect() as conn:
                    conn.execute(text(f"ALTER TABLE whatsapp_messages ADD COLUMN {_wcol} {_wtype} DEFAULT {_wdef}"))
                    conn.commit()
                    logger.info(f"Added {_wcol} column to whatsapp_messages table")
            except Exception as e:
                if "duplicate column" not in str(e).lower():
                    logger.warning(f"Could not add {_wcol} to whatsapp_messages: {e}")

    # ── Masko (AI skin generation) provider columns ──
    for _wcol, _wtype, _wdef in [
        ("masko_enabled", "BOOLEAN", "0"),
        ("masko_key", "VARCHAR", "''"),
        ("jev_enabled", "BOOLEAN", "0"),
        ("jev_key", "VARCHAR", "''"),
        ("tensology_enabled", "BOOLEAN", "0"),
        ("tensology_url", "VARCHAR", "'https://www.tensology.com'"),
        ("tensology_key", "VARCHAR", "''"),
        ("tensology_push_paused", "BOOLEAN", "0"),
    ]:
        try:
            with Session() as s:
                s.execute(text(f"SELECT {_wcol} FROM settings LIMIT 1"))
        except Exception:
            try:
                with engine.connect() as conn:
                    conn.execute(text(f"ALTER TABLE settings ADD COLUMN {_wcol} {_wtype} DEFAULT {_wdef}"))
                    conn.commit()
                    logger.info(f"Added {_wcol} column to settings table")
            except Exception as e:
                if "duplicate column" not in str(e).lower():
                    logger.warning(f"Could not add {_wcol} column to settings: {e}")

    # ── Audit fixes: new columns ────────────────────────────────────────────────
    # KanbanTicket: workflow_status mirrors latest run status; parent_ticket_id for subagent hierarchy
    for _wcol, _wtype, _wdef in [
        ("workflow_status", "VARCHAR", "NULL"),
        ("parent_ticket_id", "INTEGER", "NULL"),
        ("source_chat_id", "INTEGER", "NULL"),
        ("complexity", "VARCHAR", "'medium'"),
        ("source_provider", "VARCHAR", "NULL"),
        ("source_external_id", "VARCHAR", "NULL"),
        ("source_thread_id", "VARCHAR", "NULL"),
        ("source_contact", "VARCHAR", "NULL"),
        ("source_url", "VARCHAR", "NULL"),
        ("source_label", "VARCHAR", "NULL"),
        ("merged_into_ticket_id", "INTEGER", "NULL"),
    ]:
        try:
            with Session() as s:
                s.execute(text(f"SELECT {_wcol} FROM kanban_tickets LIMIT 1"))
        except Exception:
            try:
                with engine.connect() as conn:
                    conn.execute(text(f"ALTER TABLE kanban_tickets ADD COLUMN {_wcol} {_wtype} DEFAULT {_wdef}"))
                    conn.commit()
                    logger.info(f"Added {_wcol} column to kanban_tickets table")
            except Exception as e:
                if "duplicate column" not in str(e).lower():
                    logger.warning(f"Could not add {_wcol} to kanban_tickets: {e}")

    # AutoWorkflowRun: parent_run_id for subagent run hierarchy
    try:
        with Session() as s:
            s.execute(text("SELECT parent_run_id FROM auto_workflow_runs LIMIT 1"))
    except Exception:
        try:
            with engine.connect() as conn:
                conn.execute(text("ALTER TABLE auto_workflow_runs ADD COLUMN parent_run_id INTEGER DEFAULT NULL"))
                conn.commit()
                logger.info("Added parent_run_id column to auto_workflow_runs table")
        except Exception as e:
            if "duplicate column" not in str(e).lower():
                logger.warning(f"Could not add parent_run_id to auto_workflow_runs: {e}")

    # ── Indexes for high-frequency query patterns ───────────────────────────────
    _index_ddl = [
        "CREATE INDEX IF NOT EXISTS ix_kanban_tickets_lane_id ON kanban_tickets (lane_id)",
        "CREATE INDEX IF NOT EXISTS ix_kanban_tickets_position ON kanban_tickets (position)",
        "CREATE INDEX IF NOT EXISTS ix_kanban_tickets_merged_into_ticket_id ON kanban_tickets (merged_into_ticket_id)",
        "CREATE INDEX IF NOT EXISTS ix_kanban_lanes_board_id ON kanban_lanes (board_id)",
        "CREATE INDEX IF NOT EXISTS ix_autoworkflowrun_workflow_id ON auto_workflow_runs (workflow_id)",
        "CREATE INDEX IF NOT EXISTS ix_autoworkflowrun_ticket_id ON auto_workflow_runs (ticket_id)",
        "CREATE INDEX IF NOT EXISTS ix_autoworkflowrun_board_id ON auto_workflow_runs (board_id)",
        "CREATE INDEX IF NOT EXISTS ix_autoworkflowrun_status ON auto_workflow_runs (status)",
    ]
    try:
        with engine.connect() as conn:
            for _ddl in _index_ddl:
                try:
                    conn.execute(text(_ddl))
                    conn.commit()
                except Exception as _ie:
                    logger.debug("Index migration skipped: %s", _ie)
    except Exception as _idx_err:
        logger.warning("Index migration block failed: %s", _idx_err)

    # ── Ticket audit entries table (normalized per-ticket audit rows) ──
    try:
        with engine.connect() as conn:
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS kanban_ticket_audit_entries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ticket_id INTEGER NOT NULL REFERENCES kanban_tickets(id),
                    run_id INTEGER REFERENCES auto_workflow_runs(id),
                    step_id INTEGER REFERENCES auto_workflow_steps(id),
                    step_result_id INTEGER REFERENCES auto_workflow_step_results(id),
                    execution_lane VARCHAR NOT NULL DEFAULT 'cursor',
                    status VARCHAR NOT NULL DEFAULT 'pending',
                    final_verdict VARCHAR,
                    summary TEXT,
                    details TEXT,
                    created_date DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """))
            conn.execute(text(
                "CREATE INDEX IF NOT EXISTS ix_ticket_audit_ticket_created "
                "ON kanban_ticket_audit_entries (ticket_id, created_date)"
            ))
            conn.execute(text(
                "CREATE INDEX IF NOT EXISTS ix_ticket_audit_run_step "
                "ON kanban_ticket_audit_entries (run_id, step_id)"
            ))
            conn.commit()
            logger.info("Ensured kanban_ticket_audit_entries table exists")
    except Exception as e:
        logger.warning("Could not create kanban_ticket_audit_entries table: %s", e)

    # ── BUG-4: Add board_id and ticket_id to AutoWorkflowRun for concurrency ──
    for _wcol, _wtype, _wdef in [
        ("board_id", "INTEGER", "NULL"),
        ("ticket_id", "INTEGER", "NULL"),
    ]:
        try:
            with Session() as s:
                s.execute(text(f"SELECT {_wcol} FROM auto_workflow_runs LIMIT 1"))
        except Exception:
            try:
                with engine.connect() as conn:
                    conn.execute(text(f"ALTER TABLE auto_workflow_runs ADD COLUMN {_wcol} {_wtype} DEFAULT {_wdef}"))
                    conn.commit()
                    logger.info(f"Added {_wcol} column to auto_workflow_runs table")
            except Exception as e:
                if "duplicate column" not in str(e).lower():
                    logger.warning(f"Could not add {_wcol} to auto_workflow_runs: {e}")

    # ── Drop legacy template/job-card Workflow tables (superseded by auto_workflows) ──
    try:
        with engine.connect() as conn:
            inspector = inspect(engine)
            if inspector.has_table("trello_tickets"):
                cols = [c["name"] for c in inspector.get_columns("trello_tickets")]
                if "workflow_id" in cols:
                    dropped = False
                    for pragmas in (
                        (),
                        ("PRAGMA legacy_alter_table=ON",),
                    ):
                        try:
                            for p in pragmas:
                                conn.execute(text(p))
                            conn.execute(text("ALTER TABLE trello_tickets DROP COLUMN workflow_id"))
                            conn.commit()
                            dropped = True
                            logger.info("Dropped legacy trello_tickets.workflow_id column")
                            break
                        except Exception:
                            conn.rollback()
                            continue
                    if not dropped:
                        # SQLite FK metadata can block DROP COLUMN; rebuild without workflow_id
                        try:
                            conn.execute(text("PRAGMA foreign_keys=OFF"))
                            conn.execute(text("""
                                CREATE TABLE trello_tickets__wf_drop (
                                    id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
                                    trello_card_id VARCHAR NOT NULL UNIQUE,
                                    title VARCHAR,
                                    description TEXT,
                                    chat_id INTEGER REFERENCES chats(id),
                                    members TEXT,
                                    attachments TEXT,
                                    status VARCHAR,
                                    created_date DATETIME,
                                    modified_date DATETIME
                                )
                            """))
                            conn.execute(text("""
                                INSERT INTO trello_tickets__wf_drop (
                                    id, trello_card_id, title, description, chat_id,
                                    members, attachments, status, created_date, modified_date
                                )
                                SELECT id, trello_card_id, title, description, chat_id,
                                       members, attachments, status, created_date, modified_date
                                FROM trello_tickets
                            """))
                            conn.execute(text("DROP TABLE trello_tickets"))
                            conn.execute(text(
                                "ALTER TABLE trello_tickets__wf_drop RENAME TO trello_tickets"
                            ))
                            conn.commit()
                            conn.execute(text("PRAGMA foreign_keys=ON"))
                            logger.info(
                                "Rebuilt trello_tickets without workflow_id (SQLite fallback)"
                            )
                        except Exception as e2:
                            try:
                                conn.execute(text("PRAGMA foreign_keys=ON"))
                            except Exception:
                                pass
                            logger.warning(
                                "Could not remove trello_tickets.workflow_id: %s",
                                e2,
                            )
            conn.execute(text("DROP TABLE IF EXISTS workflows"))
            conn.commit()
            conn.execute(text("DROP TABLE IF EXISTS workflow_projects"))
            conn.commit()
            logger.info("Dropped legacy workflows / workflow_projects tables if present")
    except Exception as e:
        logger.warning("Legacy Workflow table cleanup failed: %s", e)

    # Snippets are owned by the DecisionsAI app. Remote control clients should
    # read/write hotkey metadata through the app API rather than browser storage.
    try:
        with engine.connect() as conn:
            inspector = inspect(engine)
            if inspector.has_table("snippets"):
                cols = [c["name"] for c in inspector.get_columns("snippets")]
                if "remote_hotkey" not in cols:
                    conn.execute(text("ALTER TABLE snippets ADD COLUMN remote_hotkey VARCHAR DEFAULT ''"))
                    conn.commit()
                    logger.info("Added remote_hotkey column to snippets table")
    except Exception as e:
        logger.warning("Could not add snippets.remote_hotkey column: %s", e)

    # Board type (website | application | video_production)
    try:
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE kanban_boards ADD COLUMN board_type VARCHAR DEFAULT 'website'"))
                conn.commit()
                logger.info("Added board_type column to kanban_boards table")
            except Exception as e:
                if "duplicate column" not in str(e).lower():
                    logger.debug(f"Could not add board_type to kanban_boards: {e}")
            # Backfill video_production from existing plan-setup.json where board_type is still default
            try:
                import json as _json
                from pathlib import Path as _Path

                rows = conn.execute(
                    text("SELECT board_key, root_path FROM plan_workspaces WHERE root_path IS NOT NULL")
                ).fetchall()
                for board_key, root_path in rows:
                    if not board_key or not str(board_key).startswith("decisions:"):
                        continue
                    setup_file = _Path(str(root_path)) / "plan-setup.json"
                    if not setup_file.is_file():
                        continue
                    data = _json.loads(setup_file.read_text(encoding="utf-8") or "{}")
                    if isinstance(data, dict) and str(data.get("plan_type") or "").strip().lower() == "video":
                        bid = int(str(board_key).split(":", 1)[1])
                        conn.execute(
                            text(
                                "UPDATE kanban_boards SET board_type = 'video_production' "
                                "WHERE id = :bid AND (board_type IS NULL OR board_type = '' OR board_type = 'website')"
                            ),
                            {"bid": bid},
                        )
                conn.commit()
            except Exception as e:
                logger.debug(f"Could not backfill kanban_boards.board_type: {e}")
    except Exception as e:
        logger.debug(f"Ticket Board board_type migration: {e}")

    # Board Hermes policy overrides
    try:
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE kanban_boards ADD COLUMN orchestrator_policy TEXT"))
                conn.commit()
                logger.info("Added orchestrator_policy column to kanban_boards table")
            except Exception as e:
                if "duplicate column" not in str(e).lower():
                    logger.debug(f"Could not add orchestrator_policy to kanban_boards: {e}")
    except Exception as e:
        logger.debug(f"Ticket Board orchestrator_policy migration: {e}")

    # Hermes learned rules table
    try:
        from distr.core.orchestrator import ensure_orchestrator_tables

        ensure_orchestrator_tables()
        logger.info("Ensured orchestrator learned rules tables exist")
    except Exception as e:
        logger.debug(f"Orchestrator learned rules migration: {e}")

    _migrate_legacy_hermes_schema_to_orchestrator(engine)

    try:
        from distr.core.db import schedule_blocks as _schedule_blocks  # noqa: F401

        Base.metadata.create_all(engine)
        logger.info("Ensured schedule_blocks table exists")
    except Exception as e:
        logger.debug(f"schedule_blocks migration: {e}")

    try:
        from distr.core.db.planning_engine import ensure_planning_engine_tables

        ensure_planning_engine_tables(engine)
        logger.info("Ensured planning_engine tables exist")
    except Exception as e:
        logger.debug(f"planning_engine migration: {e}")


