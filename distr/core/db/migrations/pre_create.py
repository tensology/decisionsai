"""Pre-create database migrations (run before Base.metadata.create_all)."""
import logging
from sqlalchemy import text
from distr.core.db import engine
from .helpers import _drop_settings_columns

logger = logging.getLogger(__name__)


def run_pre_create_migrations():
    """Run migrations that must happen BEFORE Base.metadata.create_all()"""
    logger.info("Running pre-create migrations...")
    
    # Handle migration for workflow_projects table (renamed from old 'projects' table)
    try:
        with engine.connect() as conn:
            # Check if old 'projects' table exists with 'name' column but no 'folder_location' (old workflow Project model)
            try:
                result = conn.execute(text("PRAGMA table_info(projects)"))
                columns = [row[1] for row in result]
                
                if 'name' in columns and 'folder_location' not in columns:
                    logger.info("Found old 'projects' table (workflow) - migrating to 'workflow_projects'")
                    # Rename old table to workflow_projects
                    conn.execute(text("ALTER TABLE projects RENAME TO workflow_projects"))
                    conn.commit()
                    logger.info("Renamed old projects table to workflow_projects")
            except Exception as e:
                # Table doesn't exist, that's fine
                logger.debug(f"Projects table doesn't exist or already migrated: {e}")
    except Exception as e:
        logger.warning(f"Could not run pre-create migrations: {e}")
    
    # Retired 2026-10-22: workflow steps resolve their LLM from Complexity routing
    # tiers. Startup-only (init_db), before create_all; no-op once dropped.
    _drop_settings_columns(engine, ("workflow_llm_provider", "workflow_llm_model"))

    logger.info("Pre-create migrations completed")

