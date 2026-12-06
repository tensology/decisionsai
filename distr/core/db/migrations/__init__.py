"""Database Migration Utilities.

Package split from the former monolithic migrations.py into ordered stage modules
and standalone schema helpers while preserving all public exports.
"""
import logging

from .helpers import (
    _drop_settings_columns,
    _migrate_legacy_hermes_schema_to_orchestrator,
    align_initiative_level_default,
    ensure_incoming_dismissal_snapshot_columns,
    ensure_plan_db_links_table,
    ensure_project_removal_schema,
    ensure_source_reply_claim_scope_columns,
    ensure_ticket_lane_history_table,
)
from .pre_create import run_pre_create_migrations
from .stage1_core import run_stage1_migrations
from .stage2_workflows import run_stage2_migrations
from .stage3_recent import run_stage3_migrations

logger = logging.getLogger(__name__)


def run_migrations():
    """Run all database migrations in deterministic stage order."""
    logger.info("Running database migrations...")
    run_stage1_migrations()
    run_stage2_migrations()
    run_stage3_migrations()


__all__ = [
    "run_pre_create_migrations",
    "run_migrations",
    "ensure_project_removal_schema",
    "_migrate_legacy_hermes_schema_to_orchestrator",
    "align_initiative_level_default",
    "_drop_settings_columns",
    "ensure_plan_db_links_table",
    "ensure_incoming_dismissal_snapshot_columns",
    "ensure_source_reply_claim_scope_columns",
    "ensure_ticket_lane_history_table",
]
