"""Stage 2 migrations: orchestrator, workflows, and project/kanban schema."""
import logging
import json
import re
from datetime import datetime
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


def run_stage2_migrations():
    # Hermes orchestration setup columns. These control the workflow driving
    # brain separately from generic chat and coding defaults.
    for _col, _ddl in [
        ("orchestrator_enabled", "BOOLEAN DEFAULT 1"),
        ("orchestrator_provider", "VARCHAR DEFAULT ''"),
        ("orchestrator_model", "VARCHAR DEFAULT ''"),
        ("orchestrator_validator_provider", "VARCHAR DEFAULT ''"),
        ("orchestrator_validator_model", "VARCHAR DEFAULT ''"),
        ("orchestrator_correction_provider", "VARCHAR DEFAULT ''"),
        ("orchestrator_correction_model", "VARCHAR DEFAULT ''"),
        ("orchestrator_memory_export_enabled", "BOOLEAN DEFAULT 0"),
    ]:
        try:
            with Session() as session:
                session.execute(text(f"SELECT {_col} FROM settings LIMIT 1"))
        except Exception:
            with engine.connect() as conn:
                try:
                    conn.execute(text(f"ALTER TABLE settings ADD COLUMN {_col} {_ddl}"))
                    conn.commit()
                    logger.info("Added %s column to settings table", _col)
                except Exception as e:
                    logger.warning("Could not add %s column: %s", _col, e)

    # Handle database migration for agent_current_chat_id column in settings (web chat "In agent" state)
    try:
        with Session() as session:
            session.execute(text("SELECT agent_current_chat_id FROM settings LIMIT 1"))
    except Exception:
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN agent_current_chat_id INTEGER DEFAULT NULL"))
                conn.commit()
                logger.info("Added agent_current_chat_id column to settings table")
            except Exception as e:
                logger.warning(f"Could not add agent_current_chat_id column: {e}")

    # Handle database migration for is_hidden column in chats table
    try:
        with Session() as session:
            session.execute(text("SELECT is_hidden FROM chats LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE chats ADD COLUMN is_hidden BOOLEAN DEFAULT 0"))
                conn.commit()
                logger.info("Added is_hidden column to chats table")
            except Exception as e:
                logger.warning(f"Could not add is_hidden column: {e}")

    # Handle database migration for is_instruction column in actions table
    try:
        with Session() as session:
            session.execute(text("SELECT is_instruction FROM actions LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE actions ADD COLUMN is_instruction BOOLEAN DEFAULT 0"))
                conn.commit()
                logger.info("Added is_instruction column to actions table")
            except Exception as e:
                logger.warning(f"Could not add is_instruction column: {e}")
    
    # Handle database migration for instruction_text column in actions table
    try:
        with Session() as session:
            session.execute(text("SELECT instruction_text FROM actions LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE actions ADD COLUMN instruction_text TEXT"))
                conn.commit()
                logger.info("Added instruction_text column to actions table")
            except Exception as e:
                logger.warning(f"Could not add instruction_text column: {e}")
    
    # Migrate Jira and Trello accounts from individual columns to connected_accounts JSON
    # This migration moves existing single account data to the new multi-account format
    try:
        inspector = inspect(engine)
        columns = {col["name"] for col in inspector.get_columns("settings")}
        if "id" not in columns:
            logger.debug("Skipping Jira/Trello migration: settings.id column missing")
        else:
            # Build a safe projection with only columns that actually exist.
            wanted_cols = [
                "id",
                "connected_accounts",
                "jira_server_url",
                "jira_email",
                "jira_api_token",
                "is_jira_valid",
                "trello_api_key",
                "trello_api_token",
                "is_trello_valid",
            ]
            select_cols = [c for c in wanted_cols if c in columns]
            if select_cols:
                with engine.connect() as conn:
                    row = conn.execute(
                        text(f"SELECT {', '.join(select_cols)} FROM settings LIMIT 1")
                    ).mappings().first()
                    if row:
                        connected_accounts = []
                        raw_connected = row.get("connected_accounts")
                        if raw_connected:
                            try:
                                if isinstance(raw_connected, str):
                                    connected_accounts = json.loads(raw_connected)
                                else:
                                    connected_accounts = raw_connected
                                if not isinstance(connected_accounts, list):
                                    connected_accounts = [connected_accounts] if isinstance(connected_accounts, dict) else []
                            except Exception as e:
                                logger.warning(f"Failed to parse connected_accounts: {e}")
                                connected_accounts = []

                        jira_url = (row.get("jira_server_url") or "").strip()
                        jira_email = (row.get("jira_email") or "").strip()
                        jira_token = (row.get("jira_api_token") or "").strip()
                        has_jira_data = bool(jira_url and jira_email and jira_token)

                        trello_key = (row.get("trello_api_key") or "").strip()
                        trello_token = (row.get("trello_api_token") or "").strip()
                        has_trello_data = bool(trello_key and trello_token)

                        migrated_any = False
                        if has_jira_data:
                            jira_exists = any(
                                isinstance(acc, dict) and acc.get("provider") == "jira"
                                for acc in connected_accounts
                            )
                            if not jira_exists:
                                connected_accounts.append({
                                    "provider": "jira",
                                    "name": "Default Jira Account",
                                    "server_url": jira_url,
                                    "email": jira_email,
                                    "api_token": jira_token,
                                    "is_valid": bool(row.get("is_jira_valid", False)),
                                    "created_at": datetime.utcnow().isoformat(),
                                })
                                migrated_any = True
                                logger.info("Migrated Jira account to connected_accounts")

                        if has_trello_data:
                            trello_exists = any(
                                isinstance(acc, dict) and acc.get("provider") == "trello"
                                for acc in connected_accounts
                            )
                            if not trello_exists:
                                connected_accounts.append({
                                    "provider": "trello",
                                    "name": "Default Trello Account",
                                    "api_key": trello_key,
                                    "api_token": trello_token,
                                    "is_valid": bool(row.get("is_trello_valid", False)),
                                    "created_at": datetime.utcnow().isoformat(),
                                })
                                migrated_any = True
                                logger.info("Migrated Trello account to connected_accounts")

                        if migrated_any and "connected_accounts" in columns:
                            conn.execute(
                                text("UPDATE settings SET connected_accounts = :connected_accounts WHERE id = :id"),
                                {
                                    "connected_accounts": json.dumps(connected_accounts),
                                    "id": int(row["id"]),
                                },
                            )
                            conn.commit()
                            logger.info("Migration completed: Jira/Trello accounts moved to connected_accounts")
    except Exception as e:
        logger.warning(f"Could not migrate Jira/Trello accounts: {e}")
    
    # Handle database migration for llm_provider column
    try:
        with Session() as session:
            session.execute(text("SELECT llm_provider FROM settings LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN llm_provider VARCHAR DEFAULT 'Ollama'"))
                conn.commit()
                logger.info("Added llm_provider column to settings table")
            except Exception as e:
                logger.warning(f"Could not add llm_provider column: {e}")
    
    # Handle database migration for llm_model column
    try:
        with Session() as session:
            session.execute(text("SELECT llm_model FROM settings LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN llm_model VARCHAR DEFAULT ''"))
                conn.commit()
                logger.info("Added llm_model column to settings table")
            except Exception as e:
                logger.warning(f"Could not add llm_model column: {e}")

    ensure_plan_db_links_table(engine)
    ensure_incoming_dismissal_snapshot_columns(engine)
    ensure_source_reply_claim_scope_columns(engine)
    ensure_ticket_lane_history_table(engine)
    from distr.core.workflow.thread_ready_ack import ensure_chat_ready_acknowledged_at
    ensure_chat_ready_acknowledged_at(engine)

    logger.info("Database migrations completed")


    # Handle database migration for in_use column in projects table
    try:
        with Session() as session:
            session.execute(text("SELECT in_use FROM projects LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE projects ADD COLUMN in_use BOOLEAN DEFAULT 0"))
                conn.commit()
                logger.info("Added in_use column to projects table")
            except Exception as e:
                logger.warning(f"Could not add in_use column: {e}")

    # Handle database migration for startup_instructions column in projects table
    try:
        with Session() as session:
            session.execute(text("SELECT startup_instructions FROM projects LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE projects ADD COLUMN startup_instructions TEXT"))
                conn.commit()
                logger.info("Added startup_instructions column to projects table")
            except Exception as e:
                logger.warning(f"Could not add startup_instructions column: {e}")
    
    # Handle database migration for provider column in projects table
    try:
        with Session() as session:
            session.execute(text("SELECT provider FROM projects LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE projects ADD COLUMN provider VARCHAR DEFAULT NULL"))
                conn.commit()
                logger.info("Added provider column to projects table")
            except Exception as e:
                logger.warning(f"Could not add provider column: {e}")
    
    # Handle database migration for board_id column in projects table
    try:
        with Session() as session:
            session.execute(text("SELECT board_id FROM projects LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE projects ADD COLUMN board_id VARCHAR DEFAULT NULL"))
                conn.commit()
                logger.info("Added board_id column to projects table")
            except Exception as e:
                logger.warning(f"Could not add board_id column: {e}")
    
    # Handle database migration for board_name column in projects table
    try:
        with Session() as session:
            session.execute(text("SELECT board_name FROM projects LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE projects ADD COLUMN board_name VARCHAR DEFAULT NULL"))
                conn.commit()
                logger.info("Added board_name column to projects table")
            except Exception as e:
                logger.warning(f"Could not add board_name column: {e}")

    # Handle database migration for kanban_board_id column in projects table
    try:
        with Session() as session:
            session.execute(text("SELECT kanban_board_id FROM projects LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE projects ADD COLUMN kanban_board_id INTEGER DEFAULT NULL"))
                conn.commit()
                logger.info("Added kanban_board_id column to projects table")
            except Exception as e:
                logger.warning(f"Could not add kanban_board_id column: {e}")

    # Handle database migration for coding_backend column in projects table
    try:
        with Session() as session:
            session.execute(text("SELECT coding_backend FROM projects LIMIT 1"))
    except Exception:
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE projects ADD COLUMN coding_backend VARCHAR DEFAULT 'pi'"))
                conn.execute(text("UPDATE projects SET coding_backend = 'pi' WHERE coding_backend IS NULL OR coding_backend = ''"))
                conn.commit()
                logger.info("Added coding_backend column to projects table")
            except Exception as e:
                logger.warning(f"Could not add coding_backend column: {e}")

    # Handle database migration for per-project CLI model selection
    try:
        with Session() as session:
            session.execute(text("SELECT coding_backend_model FROM projects LIMIT 1"))
    except Exception:
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE projects ADD COLUMN coding_backend_model VARCHAR DEFAULT ''"))
                conn.commit()
                logger.info("Added coding_backend_model column to projects table")
            except Exception as e:
                logger.warning(f"Could not add coding_backend_model column: {e}")

    # Handle database migration for manual Projects sidebar ordering
    try:
        with Session() as session:
            session.execute(text("SELECT position FROM projects LIMIT 1"))
    except Exception:
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE projects ADD COLUMN position INTEGER DEFAULT 0"))
                conn.commit()
                logger.info("Added position column to projects table")
            except Exception as e:
                logger.warning(f"Could not add position column: {e}")

    # Project columns required before any Project ORM queries below (board column seeding).
    try:
        with engine.connect() as conn:
            result = conn.execute(text("SELECT name FROM sqlite_master WHERE type='table' AND name='projects'"))
            if result.fetchone():
                existing = {row[1] for row in conn.execute(text("PRAGMA table_info(projects)"))}
                if "start_time_tracker" not in existing:
                    conn.execute(text("ALTER TABLE projects ADD COLUMN start_time_tracker BOOLEAN DEFAULT 1"))
                    conn.commit()
                    logger.info("Added start_time_tracker column to projects table")
                if "notes" not in existing:
                    conn.execute(text("ALTER TABLE projects ADD COLUMN notes TEXT"))
                    conn.commit()
                    logger.info("Added notes column to projects table")
                if "agent_ignored" not in existing:
                    conn.execute(text("ALTER TABLE projects ADD COLUMN agent_ignored BOOLEAN DEFAULT 0"))
                    conn.commit()
                    logger.info("Added agent_ignored column to projects table")
    except Exception as e:
        logger.warning(f"Could not add project notes/start_time_tracker columns: {e}")

    # Ensure board tables exist
    try:
        from ..projects import BoardColumn, BoardTicket  # Imported here to avoid circular imports
        inspector = inspect(engine)
        existing_tables = inspector.get_table_names()
        if 'board_columns' not in existing_tables:
            BoardColumn.__table__.create(bind=engine)
            logger.info("Created board_columns table")
        if 'board_tickets' not in existing_tables:
            BoardTicket.__table__.create(bind=engine)
            logger.info("Created board_tickets table")
        else:
            # Add time_estimate column if it doesn't exist
            try:
                with engine.connect() as conn:
                    result = conn.execute(text("PRAGMA table_info(board_tickets)"))
                    columns = [row[1] for row in result]
                    if 'time_estimate' not in columns:
                        conn.execute(text("ALTER TABLE board_tickets ADD COLUMN time_estimate VARCHAR"))
                        conn.commit()
                        logger.info("Added time_estimate column to board_tickets table")
            except Exception as e:
                logger.warning(f"Could not add time_estimate column: {e}")
    except Exception as e:
        logger.warning(f"Could not ensure board tables exist: {e}")

    # Initialize default columns for existing projects (Backlog, In Progress, QA/Assess, Done)
    try:
        from ..projects import Project, BoardColumn
        with Session() as session:
            projects = session.query(Project).all()
            default_columns = ["Backlog", "In Progress", "QA/Assess", "Done"]

            for project in projects:
                existing_count = session.query(BoardColumn).filter_by(project_id=project.id).count()
                if existing_count == 0:
                    for idx, col_name in enumerate(default_columns):
                        column = BoardColumn(
                            project_id=project.id,
                            name=col_name,
                            position=idx
                        )
                        session.add(column)
            session.commit()
            logger.info("Initialized default board columns for existing projects")
    except Exception as e:
        logger.warning(f"Could not initialize default board columns: {e}")

    # Note: Projects table migrations are handled in run_pre_create_migrations()
    # which runs before Base.metadata.create_all()

    # Add voice_provider and voice_model columns to chats table
    try:
        with Session() as session:
            session.execute(text("SELECT voice_provider FROM chats LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        logger.info("Adding voice_provider column to chats table...")
        try:
            with engine.connect() as conn:
                conn.execute(text("ALTER TABLE chats ADD COLUMN voice_provider VARCHAR"))
                conn.commit()
                logger.info("Added voice_provider column to chats table")
        except Exception as e:
            logger.warning(f"Could not add voice_provider column: {e}")
    try:
        with Session() as session:
            session.execute(text("SELECT voice_model FROM chats LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        logger.info("Adding voice_model column to chats table...")
        try:
            with engine.connect() as conn:
                conn.execute(text("ALTER TABLE chats ADD COLUMN voice_model VARCHAR"))
                conn.commit()
                logger.info("Added voice_model column to chats table")
        except Exception as e:
            logger.warning(f"Could not add voice_model column: {e}")

    # Legacy workflow scheduled sessions (add columns if table exists and columns missing)
    try:
        with engine.connect() as conn:
            result = conn.execute(text("SELECT name FROM sqlite_master WHERE type='table' AND name='step_runner_sessions'"))
            if result.fetchone():
                for col, col_def in [
                    ("session_type", "VARCHAR DEFAULT 'instruction'"),
                    ("schedule", "VARCHAR"),
                    ("next_run_at", "DATETIME"),
                    ("last_run_at", "DATETIME"),
                    ("enabled", "BOOLEAN DEFAULT 1"),
                ]:
                    try:
                        conn.execute(text(f"ALTER TABLE step_runner_sessions ADD COLUMN {col} {col_def}"))
                        conn.commit()
                        logger.info(f"Added {col} column to step_runner_sessions table")
                    except Exception as e:
                        if "duplicate column" not in str(e).lower():
                            logger.warning(f"Could not add {col} column: {e}")
    except Exception as e:
        logger.debug(f"Legacy workflow migration: {e}")

    # Legacy workflow schema: timezone, schedule_time, step_runner_runs table
    try:
        with engine.connect() as conn:
            result = conn.execute(text("SELECT name FROM sqlite_master WHERE type='table' AND name='step_runner_sessions'"))
            if result.fetchone():
                for col, col_def in [
                    ("timezone", "VARCHAR"),
                    ("schedule_time", "VARCHAR"),
                    ("schedule_days", "VARCHAR"),
                ]:
                    try:
                        conn.execute(text(f"ALTER TABLE step_runner_sessions ADD COLUMN {col} {col_def}"))
                        conn.commit()
                        logger.info(f"Added {col} column to step_runner_sessions table")
                    except Exception as e:
                        if "duplicate column" not in str(e).lower():
                            logger.warning(f"Could not add {col} column: {e}")
            # step_runner_runs table (create_all will create if model exists)
            result = conn.execute(text("SELECT name FROM sqlite_master WHERE type='table' AND name='step_runner_runs'"))
            if not result.fetchone():
                conn.execute(text("""
                    CREATE TABLE step_runner_runs (
                        id INTEGER PRIMARY KEY,
                        session_id INTEGER NOT NULL REFERENCES step_runner_sessions(id),
                        started_at DATETIME,
                        completed_at DATETIME,
                        status VARCHAR,
                        step_results TEXT
                    )
                """))
                conn.commit()
                logger.info("Created step_runner_runs table")
    except Exception as e:
        logger.debug(f"Legacy workflow migration 2: {e}")

    # Legacy workflow schema: add verification column to steps
    try:
        with engine.connect() as conn:
            result = conn.execute(text("SELECT name FROM sqlite_master WHERE type='table' AND name='step_runner_steps'"))
            if result.fetchone():
                try:
                    conn.execute(text("ALTER TABLE step_runner_steps ADD COLUMN verification TEXT"))
                    conn.commit()
                    logger.info("Added verification column to step_runner_steps table")
                except Exception as e:
                    if "duplicate column" not in str(e).lower():
                        logger.warning(f"Could not add verification column: {e}")
    except Exception as e:
        logger.debug(f"Legacy workflow migration 3: {e}")

    # Legacy workflow schema: add step_type, config, code columns to step_runner_steps
    try:
        with engine.connect() as conn:
            result = conn.execute(text("SELECT name FROM sqlite_master WHERE type='table' AND name='step_runner_steps'"))
            if result.fetchone():
                for col, col_def in [
                    ("step_type", "VARCHAR DEFAULT 'run_command'"),
                    ("config", "TEXT"),
                    ("code", "TEXT"),
                ]:
                    try:
                        conn.execute(text(f"ALTER TABLE step_runner_steps ADD COLUMN {col} {col_def}"))
                        conn.commit()
                        logger.info(f"Added {col} column to step_runner_steps table")
                    except Exception as e:
                        if "duplicate column" not in str(e).lower():
                            logger.warning(f"Could not add {col} column to step_runner_steps: {e}")
    except Exception as e:
        logger.debug(f"Legacy workflow migration 4 (step_type/config/code): {e}")

    # Legacy workflow schema: add context_rules and workflow_input columns to step_runner_sessions
    try:
        with engine.connect() as conn:
            result = conn.execute(text("SELECT name FROM sqlite_master WHERE type='table' AND name='step_runner_sessions'"))
            if result.fetchone():
                for col, col_def in [
                    ("context_rules", "TEXT"),
                    ("workflow_input", "TEXT"),
                ]:
                    try:
                        conn.execute(text(f"ALTER TABLE step_runner_sessions ADD COLUMN {col} {col_def}"))
                        conn.commit()
                        logger.info(f"Added {col} column to step_runner_sessions table")
                    except Exception as e:
                        if "duplicate column" not in str(e).lower():
                            logger.warning(f"Could not add {col} column to step_runner_sessions: {e}")
    except Exception as e:
        logger.debug(f"Legacy workflow migration 5 (context_rules/workflow_input): {e}")

    # Custom Voices: add personality column
    try:
        with engine.connect() as conn:
            result = conn.execute(text("SELECT name FROM sqlite_master WHERE type='table' AND name='custom_voices'"))
            if result.fetchone():
                try:
                    conn.execute(text("ALTER TABLE custom_voices ADD COLUMN personality TEXT DEFAULT ''"))
                    conn.commit()
                    logger.info("Added personality column to custom_voices table")
                except Exception as e:
                    if "duplicate column" not in str(e).lower():
                        logger.warning(f"Could not add personality column: {e}")
    except Exception as e:
        logger.debug(f"Custom voices personality migration: {e}")

    # Custom Voices: add gender column
    try:
        with engine.connect() as conn:
            result = conn.execute(text("SELECT name FROM sqlite_master WHERE type='table' AND name='custom_voices'"))
            if result.fetchone():
                try:
                    conn.execute(text("ALTER TABLE custom_voices ADD COLUMN gender VARCHAR DEFAULT 'female'"))
                    conn.commit()
                    logger.info("Added gender column to custom_voices table")
                except Exception as e:
                    if "duplicate column" not in str(e).lower():
                        logger.warning(f"Could not add gender column: {e}")
    except Exception as e:
        logger.debug(f"Custom voices gender migration: {e}")

    # AutoWorkflow steps: migrate from multi-action model to single-action-per-step
    try:
        with engine.connect() as conn:
            result = conn.execute(text("SELECT name FROM sqlite_master WHERE type='table' AND name='auto_workflow_steps'"))
            if result.fetchone():
                for col, col_def in [
                    ("action_type", "VARCHAR DEFAULT 'agent_instruction'"),
                    ("instruction", "TEXT"),
                    ("validation_prompt", "TEXT"),
                    ("screenshot_path", "VARCHAR"),
                    ("wait_before_next", "INTEGER DEFAULT 0"),
                ]:
                    try:
                        conn.execute(text(f"ALTER TABLE auto_workflow_steps ADD COLUMN {col} {col_def}"))
                        conn.commit()
                        logger.info(f"Added {col} column to auto_workflow_steps table")
                    except Exception as e:
                        if "duplicate column" not in str(e).lower():
                            logger.warning(f"Could not add {col} column: {e}")
            # Add current_step_id to auto_workflow_runs
            result = conn.execute(text("SELECT name FROM sqlite_master WHERE type='table' AND name='auto_workflow_runs'"))
            if result.fetchone():
                try:
                    conn.execute(text("ALTER TABLE auto_workflow_runs ADD COLUMN current_step_id INTEGER"))
                    conn.commit()
                    logger.info("Added current_step_id column to auto_workflow_runs table")
                except Exception as e:
                    if "duplicate column" not in str(e).lower():
                        logger.warning(f"Could not add current_step_id column: {e}")
                try:
                    conn.execute(text("ALTER TABLE auto_workflow_runs ADD COLUMN step_results TEXT"))
                    conn.commit()
                    logger.info("Added step_results column to auto_workflow_runs table")
                except Exception as e:
                    if "duplicate column" not in str(e).lower():
                        logger.warning(f"Could not add step_results column: {e}")
    except Exception as e:
        logger.debug(f"AutoWorkflow migration: {e}")

    # AutoWorkflowStepResult table + recording_filename column on steps
    try:
        with engine.connect() as conn:
            # Create step_results table if not exists
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS auto_workflow_step_results (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    step_id INTEGER NOT NULL REFERENCES auto_workflow_steps(id),
                    run_id INTEGER REFERENCES auto_workflow_runs(id),
                    agent_response TEXT,
                    status VARCHAR DEFAULT 'pending',
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """))
            conn.commit()
            # Add recording_filename to steps
            result = conn.execute(text("SELECT name FROM sqlite_master WHERE type='table' AND name='auto_workflow_steps'"))
            if result.fetchone():
                try:
                    conn.execute(text("ALTER TABLE auto_workflow_steps ADD COLUMN recording_filename VARCHAR"))
                    conn.commit()
                    logger.info("Added recording_filename column to auto_workflow_steps table")
                except Exception as e:
                    if "duplicate column" not in str(e).lower():
                        logger.warning(f"Could not add recording_filename column: {e}")
    except Exception as e:
        logger.debug(f"AutoWorkflowStepResult migration: {e}")

    # AutoWorkflow steps: add routing_mode and routing_prompt columns
    try:
        with engine.connect() as conn:
            result = conn.execute(text("SELECT name FROM sqlite_master WHERE type='table' AND name='auto_workflow_steps'"))
            if result.fetchone():
                for col, col_def in [
                    ("routing_mode", "VARCHAR DEFAULT 'static'"),
                    ("routing_prompt", "TEXT"),
                ]:
                    try:
                        conn.execute(text(f"ALTER TABLE auto_workflow_steps ADD COLUMN {col} {col_def}"))
                        conn.commit()
                        logger.info(f"Added {col} column to auto_workflow_steps table")
                    except Exception as e:
                        if "duplicate column" not in str(e).lower():
                            logger.warning(f"Could not add {col} column: {e}")
    except Exception as e:
        logger.debug(f"AutoWorkflow routing_mode migration: {e}")

    # Ticket boards: add default routing/link columns.
    _kanban_board_columns = [
        ("default_workflow_id", "INTEGER DEFAULT NULL"),
        ("default_project_id", "INTEGER DEFAULT NULL"),
        ("default_snippet_id", "INTEGER DEFAULT NULL"),
        ("default_action_id", "INTEGER DEFAULT NULL"),
        ("in_use", "BOOLEAN DEFAULT 0"),
    ]
    try:
        with engine.connect() as conn:
            result = conn.execute(text("SELECT name FROM sqlite_master WHERE type='table' AND name='kanban_boards'"))
            if result.fetchone():
                for col, col_def in _kanban_board_columns:
                    try:
                        conn.execute(text(f"ALTER TABLE kanban_boards ADD COLUMN {col} {col_def}"))
                        conn.commit()
                        logger.info(f"Added {col} column to kanban_boards table")
                    except Exception as e:
                        if "duplicate column" not in str(e).lower():
                            logger.warning(f"Could not add {col} column to kanban_boards: {e}")
    except Exception as e:
        logger.debug(f"Ticket Board columns migration: {e}")

    # AutoWorkflow steps: add action_id column (link step to Action entity)
    try:
        with engine.connect() as conn:
            result = conn.execute(text("SELECT name FROM sqlite_master WHERE type='table' AND name='auto_workflow_steps'"))
            if result.fetchone():
                try:
                    conn.execute(text("ALTER TABLE auto_workflow_steps ADD COLUMN action_id INTEGER REFERENCES actions(id)"))
                    conn.commit()
                    logger.info("Added action_id column to auto_workflow_steps table")
                except Exception as e:
                    if "duplicate column" not in str(e).lower():
                        logger.warning(f"Could not add action_id column: {e}")
    except Exception as e:
        logger.debug(f"AutoWorkflow action_id migration: {e}")

    # AutoWorkflow steps: add code, validation_code, linked_project_id, wait_for_continue columns
    try:
        with engine.connect() as conn:
            result = conn.execute(text("SELECT name FROM sqlite_master WHERE type='table' AND name='auto_workflow_steps'"))
            if result.fetchone():
                for col, col_def in [
                    ("code", "TEXT"),
                    ("validation_code", "TEXT"),
                    ("linked_project_id", "INTEGER"),
                    ("wait_for_continue", "BOOLEAN DEFAULT 0"),
                ]:
                    try:
                        conn.execute(text(f"ALTER TABLE auto_workflow_steps ADD COLUMN {col} {col_def}"))
                        conn.commit()
                        logger.info(f"Added {col} column to auto_workflow_steps table")
                    except Exception as e:
                        if "duplicate column" not in str(e).lower():
                            logger.warning(f"Could not add {col} column to auto_workflow_steps: {e}")
    except Exception as e:
        logger.debug(f"AutoWorkflow code/validation/wait migration: {e}")

    # Migrate retired or non-chat Ollama defaults to the current local default.
    try:
        with Session() as session:
            settings = session.query(Settings).first()
            if settings:
                changed = False
                old_conv = (
                    'qwen3:8b', 'qwen3:4b', 'qwen3:1.7b', 'qwen3:0.6b',
                    'gemma4:e2b', 'deepseek-v4-pro:cloud', 'minimax-m2.5:cloud',
                )
                if settings.conversational_llm_model in old_conv or settings.llm_model in old_conv or settings.agent_model in old_conv:
                    settings.conversational_llm_model = 'ornith:9b'
                    settings.llm_model = 'ornith:9b'
                    settings.agent_model = 'ornith:9b'
                    changed = True
                old_code_models = ('glm-5.1:cloud',)
                old_code_prefixes = ('qwen2.5-coder:', 'codegemma')
                coding_model = settings.coding_llm_model or ''
                code_model = settings.code_model or ''
                if (
                    coding_model in old_code_models
                    or code_model in old_code_models
                    or any(coding_model.startswith(p) for p in old_code_prefixes)
                    or any(code_model.startswith(p) for p in old_code_prefixes)
                ):
                    settings.coding_llm_model = 'ornith:9b'
                    settings.code_model = 'ornith:9b'
                    changed = True
                if changed:
                    session.commit()
                    logger.info("Migrated default Ollama models to ornith:9b")
    except Exception as e:
        logger.debug(f"Cloud model migration: {e}")

    # Seed empty workflows with default steps
    try:
        from distr.core.db.seed_workflows import seed_workflows
        seed_workflows()
    except Exception as e:
        logger.warning(f"Could not seed workflows: {e}")

