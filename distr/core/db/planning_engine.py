"""Structured database models for the Self-Improving Planning Engine.

Normalized relational persistence for all four axes:
  Project (tokens, capabilities, integrations, models, flows, budget)
    -> Page (route, hierarchy, altitude, auth, states, behaviour, file targets)
      -> Section (layout, props)
        -> Element (kind, label, props, states, target_route, binding)
  + Page Edges (navigation, link, data_flow, auth_gate, dependency)
  + Compiled Ticket Contracts (scope, constraints, acceptance, validation, routing)
  + Swarm Runs & Cross-Model Review Findings

Additive and idempotent: never alters existing PlanWorkspace, PlanItem, or Kanban tables.
"""
from __future__ import annotations

import logging
from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import relationship
from sqlalchemy.schema import CreateIndex, CreateTable

from . import Base
from .time import utc_now_naive

logger = logging.getLogger(__name__)


class PlanProjectSpec(Base):
    """Structured planning spec for one PlanWorkspace (1-to-1)."""

    __tablename__ = "plan_project_specs"
    __table_args__ = (
        UniqueConstraint("workspace_id", name="uq_plan_project_specs_workspace"),
    )

    id = Column(Integer, primary_key=True)
    workspace_id = Column(Integer, ForeignKey("plan_workspaces.id", ondelete="CASCADE"), nullable=False)
    name = Column(String, nullable=False, default="Untitled Plan")
    revision = Column(Integer, nullable=False, default=1)
    dsl_source = Column(Text, nullable=False, default="")
    tokens_json = Column(Text, nullable=False, default="{}")
    capabilities_json = Column(Text, nullable=False, default="[]")
    integrations_json = Column(Text, nullable=False, default="[]")
    models_json = Column(Text, nullable=False, default="[]")
    flows_json = Column(Text, nullable=False, default="[]")
    budget_json = Column(Text, nullable=False, default="{}")
    telemetry_json = Column(Text, nullable=False, default="{}")
    created_at = Column(DateTime, default=utc_now_naive, nullable=False)
    modified_at = Column(DateTime, default=utc_now_naive, onupdate=utc_now_naive, nullable=False)

    pages = relationship(
        "PlanPageNode",
        back_populates="project_spec",
        cascade="all, delete-orphan",
        order_by="PlanPageNode.sort_order",
    )
    edges = relationship(
        "PlanPageEdge",
        back_populates="project_spec",
        cascade="all, delete-orphan",
        order_by="PlanPageEdge.id",
    )


class PlanPageNode(Base):
    """One page in the project sitemap / Page Graph."""

    __tablename__ = "plan_page_nodes"
    __table_args__ = (
        UniqueConstraint("project_spec_id", "page_key", name="uq_plan_page_nodes_spec_key"),
    )

    id = Column(Integer, primary_key=True)
    project_spec_id = Column(Integer, ForeignKey("plan_project_specs.id", ondelete="CASCADE"), nullable=False)
    workspace_id = Column(Integer, ForeignKey("plan_workspaces.id", ondelete="CASCADE"), nullable=False)
    page_key = Column(String, nullable=False)
    title = Column(String, nullable=False)
    route = Column(String, nullable=False, default="/")
    parent_page_key = Column(String, nullable=True)
    altitude = Column(Integer, nullable=False, default=0)
    auth_required = Column(Boolean, nullable=False, default=False)
    layout = Column(String, nullable=False, default="stack")
    tokens_override_json = Column(Text, nullable=False, default="{}")
    behaviour_json = Column(Text, nullable=False, default="{}")
    states_json = Column(Text, nullable=False, default="{}")
    acceptance_json = Column(Text, nullable=False, default="[]")
    validation_json = Column(Text, nullable=False, default="[]")
    depends_on_json = Column(Text, nullable=False, default="[]")
    file_targets_json = Column(Text, nullable=False, default="[]")
    sort_order = Column(Integer, nullable=False, default=0)

    project_spec = relationship("PlanProjectSpec", back_populates="pages")
    sections = relationship(
        "PlanSectionNode",
        back_populates="page",
        cascade="all, delete-orphan",
        order_by="PlanSectionNode.sort_order",
    )


class PlanSectionNode(Base):
    """One structural section inside a PlanPageNode."""

    __tablename__ = "plan_section_nodes"
    __table_args__ = (
        UniqueConstraint("page_id", "section_key", name="uq_plan_section_nodes_page_key"),
    )

    id = Column(Integer, primary_key=True)
    page_id = Column(Integer, ForeignKey("plan_page_nodes.id", ondelete="CASCADE"), nullable=False)
    section_key = Column(String, nullable=False)
    title = Column(String, nullable=False, default="")
    layout = Column(String, nullable=False, default="stack")
    props_json = Column(Text, nullable=False, default="{}")
    sort_order = Column(Integer, nullable=False, default=0)

    page = relationship("PlanPageNode", back_populates="sections")
    elements = relationship(
        "PlanElementNode",
        back_populates="section",
        cascade="all, delete-orphan",
        order_by="PlanElementNode.sort_order",
    )


class PlanElementNode(Base):
    """One declarative UI element inside a PlanSectionNode."""

    __tablename__ = "plan_element_nodes"

    id = Column(Integer, primary_key=True)
    section_id = Column(Integer, ForeignKey("plan_section_nodes.id", ondelete="CASCADE"), nullable=False)
    element_key = Column(String, nullable=False)
    kind = Column(String, nullable=False)  # heading, text, form, field, table, cta, card, list, nav, modal, chart, metric, badge, empty_state, tabs, filter_bar
    label = Column(String, nullable=False, default="")
    props_json = Column(Text, nullable=False, default="{}")
    states_json = Column(Text, nullable=False, default="{}")
    target_route = Column(String, nullable=True)
    binding = Column(String, nullable=True)
    sort_order = Column(Integer, nullable=False, default=0)

    section = relationship("PlanSectionNode", back_populates="elements")


class PlanPageEdge(Base):
    """Directed edge between two pages in the Page Graph."""

    __tablename__ = "plan_page_edges"

    id = Column(Integer, primary_key=True)
    project_spec_id = Column(Integer, ForeignKey("plan_project_specs.id", ondelete="CASCADE"), nullable=False)
    workspace_id = Column(Integer, ForeignKey("plan_workspaces.id", ondelete="CASCADE"), nullable=False)
    source_page_key = Column(String, nullable=False)
    target_page_key = Column(String, nullable=False)
    edge_kind = Column(String, nullable=False, default="navigation")  # navigation, link, data_flow, auth_gate, dependency, parent
    label = Column(String, nullable=False, default="")
    payload_json = Column(Text, nullable=False, default="{}")

    project_spec = relationship("PlanProjectSpec", back_populates="edges")


class PlanTicketContract(Base):
    """One-shot executable ticket contract compiled from a PlanProjectSpec."""

    __tablename__ = "plan_ticket_contracts"
    __table_args__ = (
        UniqueConstraint("workspace_id", "contract_key", name="uq_plan_ticket_contracts_ws_key"),
    )

    id = Column(Integer, primary_key=True)
    workspace_id = Column(Integer, ForeignKey("plan_workspaces.id", ondelete="CASCADE"), nullable=False)
    plan_revision = Column(Integer, nullable=False, default=1)
    contract_key = Column(String, nullable=False)
    page_key = Column(String, nullable=True)
    kind = Column(String, nullable=False, default="page")  # foundation, capability, page, integration
    title = Column(String, nullable=False)
    scope_json = Column(Text, nullable=False, default="{}")
    constraints_json = Column(Text, nullable=False, default="[]")
    acceptance_criteria_json = Column(Text, nullable=False, default="[]")
    validation_steps_json = Column(Text, nullable=False, default="[]")
    file_targets_json = Column(Text, nullable=False, default="[]")
    depends_on_json = Column(Text, nullable=False, default="[]")
    wave_index = Column(Integer, nullable=False, default=0)
    complexity = Column(String, nullable=False, default="medium")  # low, medium, high
    routing_json = Column(Text, nullable=False, default="{}")
    kanban_ticket_id = Column(Integer, ForeignKey("kanban_tickets.id", ondelete="SET NULL"), nullable=True)
    development_chat_id = Column(Integer, ForeignKey("chats.id", ondelete="SET NULL"), nullable=True)
    status = Column(String, nullable=False, default="compiled")  # compiled, committed, queued, running, completed, failed, blocked
    review_status = Column(String, nullable=False, default="pending")  # pending, skipped, passed, needs_correction
    telemetry_json = Column(Text, nullable=False, default="{}")
    created_at = Column(DateTime, default=utc_now_naive, nullable=False)
    modified_at = Column(DateTime, default=utc_now_naive, onupdate=utc_now_naive, nullable=False)


class PlanSwarmRun(Base):
    """Execution record for a wave-gated swarm dispatch of compiled contracts."""

    __tablename__ = "plan_swarm_runs"
    __table_args__ = (
        UniqueConstraint("run_key", name="uq_plan_swarm_runs_key"),
    )

    id = Column(Integer, primary_key=True)
    workspace_id = Column(Integer, ForeignKey("plan_workspaces.id", ondelete="CASCADE"), nullable=False)
    run_key = Column(String, nullable=False)
    plan_revision = Column(Integer, nullable=False, default=1)
    status = Column(String, nullable=False, default="pending")  # pending, running, completed, partial, failed, cancelled
    dry_run = Column(Boolean, nullable=False, default=False)
    waves_json = Column(Text, nullable=False, default="[]")
    progress_json = Column(Text, nullable=False, default="{}")
    budget_json = Column(Text, nullable=False, default="{}")
    telemetry_json = Column(Text, nullable=False, default="{}")
    created_at = Column(DateTime, default=utc_now_naive, nullable=False)
    completed_at = Column(DateTime, nullable=True)


class PlanReviewFinding(Base):
    """Cross-model post-build review verdict and steered correction ticket link."""

    __tablename__ = "plan_review_findings"

    id = Column(Integer, primary_key=True)
    workspace_id = Column(Integer, ForeignKey("plan_workspaces.id", ondelete="CASCADE"), nullable=False)
    contract_key = Column(String, nullable=False)
    builder_model = Column(String, nullable=False, default="")
    reviewer_tier = Column(String, nullable=False, default="high")
    reviewer_model = Column(String, nullable=False, default="")
    verdict = Column(String, nullable=False, default="pass")  # pass, needs_correction, blocked
    divergences_json = Column(Text, nullable=False, default="[]")
    steering_notes = Column(Text, nullable=False, default="")
    correction_ticket_id = Column(Integer, ForeignKey("kanban_tickets.id", ondelete="SET NULL"), nullable=True)
    cost_microusd = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, default=utc_now_naive, nullable=False)


Index("ix_plan_page_nodes_ws", PlanPageNode.workspace_id, PlanPageNode.sort_order)
Index("ix_plan_section_nodes_page", PlanSectionNode.page_id, PlanSectionNode.sort_order)
Index("ix_plan_element_nodes_section", PlanElementNode.section_id, PlanElementNode.sort_order)
Index("ix_plan_page_edges_ws", PlanPageEdge.workspace_id)
Index("ix_plan_ticket_contracts_ws_wave", PlanTicketContract.workspace_id, PlanTicketContract.wave_index)
Index("ix_plan_swarm_runs_ws", PlanSwarmRun.workspace_id, PlanSwarmRun.created_at)
Index("ix_plan_review_findings_ws_contract", PlanReviewFinding.workspace_id, PlanReviewFinding.contract_key)

PLANNING_ENGINE_MODELS = (
    PlanProjectSpec,
    PlanPageNode,
    PlanSectionNode,
    PlanElementNode,
    PlanPageEdge,
    PlanTicketContract,
    PlanSwarmRun,
    PlanReviewFinding,
)


def ensure_planning_engine_tables(db_engine) -> None:
    """Additive, idempotent CREATE TABLE / INDEX IF NOT EXISTS for the Planning Engine."""
    try:
        with db_engine.connect() as conn:
            for model in PLANNING_ENGINE_MODELS:
                conn.execute(CreateTable(model.__table__, if_not_exists=True))
                for index in model.__table__.indexes:
                    conn.execute(CreateIndex(index, if_not_exists=True))
            conn.commit()
    except Exception as exc:
        logger.warning("Could not ensure planning engine tables: %s", exc)
