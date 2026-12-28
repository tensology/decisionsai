"""End-to-end test suite for the Self-Improving Planning Engine (Phases 1-7)."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from distr.core.db import Base
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
from distr.core.db.planning_engine import (
    PlanElementNode,
    PlanPageEdge,
    PlanPageNode,
    PlanProjectSpec,
    PlanReviewFinding,
    PlanSectionNode,
    PlanSwarmRun,
    PlanTicketContract,
    ensure_planning_engine_tables,
)
from distr.core.db.projects import Project
from distr.core.db.workflow import DevelopmentWorkItem, PlanWorkspace
from distr.core.planning.engine.compiler import compile_plan_to_contracts, persist_and_commit_contracts
from distr.core.planning.engine.dsl import (
    DEFAULT_STARTER_DSL,
    DslParseError,
    PlanValidationError,
    parse_dsl,
    serialize_dsl,
    validate_plan_spec,
)
from distr.core.planning.engine.graph import build_page_graph, drill_down_node
from distr.core.planning.engine.orchestrator import dispatch_plan_swarm, inspect_plan_context, list_swarm_runs
from distr.core.planning.engine.renderer import render_page_html, render_page_to_scene
from distr.core.planning.engine.reviewer import run_cross_model_review, select_reviewer_route
from distr.core.planning.engine.routing import build_routing_manifest, classify_ticket_complexity
from distr.core.planning.engine.store import PlanRevisionConflictError, apply_plan_patch, load_plan_spec, save_plan_dsl
from distr.core.planning.engine.telemetry import get_engine_telemetry


@pytest.fixture()
def db_session(tmp_path: Path):
    """Isolated SQLite DB with full DecisionsAI + Planning Engine schema."""
    db_file = tmp_path / "test_planning_engine.db"
    eng = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(eng)
    ensure_planning_engine_tables(eng)
    SessionLocal = sessionmaker(bind=eng)
    session = SessionLocal()

    project = Project(name="Demo App", folder_location=str(tmp_path))
    session.add(project)
    session.flush()

    board = KanbanBoard(name="Demo Board", source="database", default_project_id=project.id)
    session.add(board)
    session.flush()
    lane = KanbanLane(board_id=board.id, name="Backlog", position=0)
    session.add(lane)
    session.flush()

    ws = PlanWorkspace(
        board_key=f"decisions:{board.id}",
        board_provider="decisions",
        board_name=board.name,
        project_id=project.id,
        root_path=str(tmp_path),
    )
    session.add(ws)
    session.commit()

    yield session, ws, board, lane
    session.close()
    eng.dispose()


# ── Phase 1: Data Model + DSL + Validation + Persistence ──────────────────────

def test_phase1_dsl_parse_validate_and_roundtrip():
    spec = parse_dsl(DEFAULT_STARTER_DSL)
    assert spec.name == "DecisionsAI Product Plan"
    assert len(spec.pages) == 3
    assert len(spec.models) == 2
    assert len(spec.capabilities) == 1
    assert len(spec.integrations) == 1
    assert len(spec.flows) == 1
    assert len(spec.edges) == 2

    issues = validate_plan_spec(spec)
    errors = [i for i in issues if i.severity == "error"]
    assert errors == []

    # Lossless canonical round-trip
    reserialized = serialize_dsl(spec)
    reparsed = parse_dsl(reserialized)
    assert [p.key for p in reparsed.pages] == [p.key for p in spec.pages]
    assert [p.route for p in reparsed.pages] == [p.route for p in spec.pages]
    assert len(reparsed.pages[1].sections) == len(spec.pages[1].sections)


def test_phase1_dsl_rejects_syntax_and_semantic_errors():
    with pytest.raises(DslParseError):
        parse_dsl("unknown_keyword foo")

    # Duplicate route + dependency cycle
    bad_dsl = """
    project "Broken" { }
    page a "/dup" {
      depends b
      section s { heading "A" }
    }
    page b "/dup" {
      depends a
      section s { heading "B" }
    }
    """
    spec = parse_dsl(bad_dsl)
    issues = validate_plan_spec(spec)
    codes = {i.code for i in issues if i.severity == "error"}
    assert "duplicate_route" in codes
    assert "dependency_cycle" in codes


def test_phase1_persistence_and_optimistic_locking(db_session):
    session, ws, _, _ = db_session
    res1 = save_plan_dsl(ws.id, DEFAULT_STARTER_DSL, expected_revision=0, session=session)
    assert res1["revision"] == 1
    assert res1["valid"] is True

    # Normalized tables populated
    assert session.query(PlanProjectSpec).filter_by(workspace_id=ws.id).count() == 1
    assert session.query(PlanPageNode).filter_by(workspace_id=ws.id).count() == 3
    assert session.query(PlanSectionNode).count() >= 6
    assert session.query(PlanElementNode).count() >= 10
    assert session.query(PlanPageEdge).filter_by(workspace_id=ws.id).count() == 2

    loaded, rev, _ = load_plan_spec(ws.id, session=session)
    assert loaded is not None
    assert rev == 1
    assert loaded.pages[0].key == "home"

    # Revision conflict rejected
    with pytest.raises(PlanRevisionConflictError):
        save_plan_dsl(ws.id, DEFAULT_STARTER_DSL, expected_revision=99, session=session)

    # Structured patch goes through DSL validation and bumps revision
    patched = apply_plan_patch(
        ws.id,
        {"action": "set_tokens", "tokens": {"accent": "#22c55e"}},
        expected_revision=1,
        session=session,
    )
    assert patched["revision"] == 2
    assert patched["spec"]["tokens"]["accent"] == "#22c55e"


# ── Phase 2: Page Graph + Altitude + Drill-Down ───────────────────────────────

def test_phase2_page_graph_altitudes_waves_and_drilldown():
    spec = parse_dsl(DEFAULT_STARTER_DSL)
    graph = build_page_graph(spec)

    assert graph["has_cycle"] is False
    nodes = {n["id"]: n for n in graph["nodes"]}
    assert nodes["home"]["altitude"] == 0
    assert nodes["dashboard"]["altitude"] == 1
    assert nodes["project_detail"]["altitude"] == 2
    # Wave ordering strictly respects parent/dependency hierarchy
    assert nodes["home"]["wave_index"] < nodes["dashboard"]["wave_index"] < nodes["project_detail"]["wave_index"]
    assert graph["readiness"]["overall"] >= 90

    detail = drill_down_node(spec, "dashboard")
    assert detail["page"]["route"] == "/dashboard"
    assert len(detail["incoming_edges"]) >= 1
    assert len(detail["outgoing_edges"]) >= 1
    assert detail["resolved_tokens"]["accent"] == "#f97316"


# ── Phase 3: Plan-to-Ticket Compiler + Complexity Routing + Kanban Commit ─────

def test_phase3_compiler_routing_budget_and_kanban_commit(db_session):
    session, ws, board, _ = db_session
    save_plan_dsl(ws.id, DEFAULT_STARTER_DSL, session=session)

    compiled = persist_and_commit_contracts(ws.id, commit_to_kanban=True, session=session)
    contracts = compiled["contracts"]
    assert len(contracts) == 6  # 1 data-models + 1 capability + 1 integration + 3 pages
    assert compiled["committed"] is True
    assert len(compiled["committed_tickets"]) == 6

    # Check dependency order: foundation before pages, home before dashboard before project_detail
    by_key = {c["contract_key"]: c for c in contracts}
    assert "foundation:data-models" in by_key["page:dashboard"]["depends_on"]
    assert "capability:auth" in by_key["page:dashboard"]["depends_on"]
    assert "page:dashboard" in by_key["page:project_detail"]["depends_on"]
    assert by_key["page:home"]["wave_index"] < by_key["page:dashboard"]["wave_index"] < by_key["page:project_detail"]["wave_index"]

    # Routing manifest checks
    manifest = compiled["routing_manifest"]
    assert manifest["total_tickets"] == 6
    assert manifest["within_budget"] is True
    assert sum(manifest["tier_counts"].values()) == 6

    # Kanban tickets carry plan_contract_ref and are idempotent on re-commit
    tickets = session.query(KanbanTicket).filter_by(source_provider="plan_engine").all()
    assert len(tickets) == 6
    assert all("plan_contract_ref:" in (t.description or "") for t in tickets)

    recommit = persist_and_commit_contracts(ws.id, commit_to_kanban=True, session=session)
    assert all(ct["action"] == "updated" for ct in recommit["committed_tickets"])
    assert session.query(KanbanTicket).filter_by(source_provider="plan_engine").count() == 6


def test_phase3_complexity_classifier_and_budget_downgrade():
    low_c = {"contract_key": "p1", "title": "About", "kind": "page", "scope": {"element_count": 2, "auth": False}, "depends_on": [], "file_targets": ["a.tsx"], "wave_index": 0}
    high_c = {"contract_key": "p2", "title": "Stripe Billing Auth", "kind": "page", "scope": {"element_count": 12, "auth": True}, "depends_on": ["a", "b"], "file_targets": ["a", "b", "c", "d"], "wave_index": 1}
    assert classify_ticket_complexity(low_c)[0] == "low"
    assert classify_ticket_complexity(high_c)[0] == "high"

    manifest = build_routing_manifest([low_c, high_c], budget={"max_cost_usd": 0.10, "prefer_local": True})
    assert manifest["within_budget"] is False
    assert any("exceeds budget cap" in w for w in manifest["warnings"])


# ── Phase 4: Swarm / Thread Orchestration + Dependency Gating ─────────────────

def test_phase4_swarm_parallel_waves_gating_and_context(db_session, tmp_path: Path):
    session, ws, _, _ = db_session
    save_plan_dsl(ws.id, DEFAULT_STARTER_DSL, session=session)

    # 1. Happy path dry-run completes all waves and creates run record
    res = dispatch_plan_swarm(
        ws.id,
        dry_run=True,
        max_workers=4,
        swarm_db_path=tmp_path / "bb1.db",
        session=session,
    )
    assert res["status"] == "completed"
    assert res["progress"]["percent"] == 100
    assert len(list_swarm_runs(ws.id, session=session)) == 1

    # Sub-agent context inspection works directly
    ctx = inspect_plan_context(ws.id, "page:project_detail", session=session)
    assert ctx["contract"]["contract_key"] == "page:project_detail"
    assert any(u["contract_key"] == "page:dashboard" for u in ctx["upstream_contracts"])
    assert len(ctx["page_graph"]["nodes"]) == 3

    # 2. Failure in page:dashboard gates and blocks downstream page:project_detail
    def failing_executor(contract, _ctx):
        if contract["contract_key"] == "page:dashboard":
            return {"ok": False, "error": "Simulated dashboard test failure"}
        return {"ok": True, "summary": "done", "cost_microusd": 10_000}

    res2 = dispatch_plan_swarm(
        ws.id,
        dry_run=False,
        max_workers=2,
        create_threads=True,
        executor=failing_executor,
        swarm_db_path=tmp_path / "bb2.db",
        session=session,
    )
    assert res2["status"] == "partial"
    by_contract = res2["progress"]["by_contract"]
    assert by_contract["page:dashboard"]["status"] == "failed"
    assert by_contract["page:project_detail"]["status"] == "blocked"
    assert "page:dashboard" in by_contract["page:project_detail"]["blocked_by"]
    # Development threads were created for contracts
    assert session.query(DevelopmentWorkItem).filter_by(source_type="plan_contract").count() >= 3


# ── Phase 5: Visual Fidelity Renderer + OpenPencil Scene ──────────────────────

def test_phase5_visual_fidelity_html_states_and_scene():
    spec = parse_dsl(DEFAULT_STARTER_DSL)

    default_out = render_page_html(spec, "dashboard", state="default")
    assert "#0d1642" in default_out["html"]
    assert "#f97316" in default_out["html"]
    assert "Project List" in default_out["html"]
    assert "New Project" in default_out["html"]

    loading_out = render_page_html(spec, "dashboard", state="loading")
    assert "pe-state-loading" in loading_out["html"]
    assert "Table skeleton" in loading_out["html"]

    empty_out = render_page_html(spec, "dashboard", state="empty")
    assert "pe-state-empty" in empty_out["html"]
    assert "Clear Filters" in empty_out["html"]

    error_out = render_page_html(spec, "dashboard", state="error")
    assert 'role="alert"' in error_out["html"]

    scene = render_page_to_scene(spec, "dashboard")
    assert scene["schema"] == "openpencil.scene.v1"
    assert scene["background"] == "#0d1642"
    assert len(scene["nodes"]) == 2
    assert scene["nodes"][0]["fill"] == "#1b2140"


# ── Phase 6: Opt-In Cross-Model Review & Steering Loop ────────────────────────

def test_phase6_cross_model_review_opt_in_and_correction_ticket(db_session):
    session, ws, _, _ = db_session
    save_plan_dsl(ws.id, DEFAULT_STARTER_DSL, session=session)
    persist_and_commit_contracts(ws.id, commit_to_kanban=True, session=session)

    # Disabled by default -> skipped at zero cost
    skipped = run_cross_model_review(
        ws.id,
        "page:dashboard",
        {"rendered_html": "<div>empty</div>", "test_passed": False},
        opt_in=False,
        session=session,
    )
    assert skipped["skipped"] is True
    assert skipped["cost_microusd"] == 0

    # Distinct reviewer model selection
    rev_route = select_reviewer_route({"model_provider": "openai", "model": "gpt-5.3-codex", "assigned_tier": "high"})
    assert rev_route["reviewer_provider"] != "openai"

    # Opt-in review detects missing elements + failed tests and files a steered correction ticket
    finding = run_cross_model_review(
        ws.id,
        "page:dashboard",
        {"rendered_html": "<div>stub page without required widgets</div>", "test_passed": False},
        opt_in=True,
        file_correction_ticket=True,
        session=session,
    )
    assert finding["skipped"] is False
    assert finding["verdict"] == "needs_correction"
    assert len(finding["divergences"]) >= 2
    assert finding["correction_ticket_id"] is not None

    corr_ticket = session.get(KanbanTicket, finding["correction_ticket_id"])
    assert corr_ticket is not None
    assert "[Correction]" in corr_ticket.title
    assert "plan_correction_ref:" in (corr_ticket.description or "")


# ── Phase 7: Telemetry & Cost Controls ────────────────────────────────────────

def test_phase7_telemetry_aggregates_cost_and_health(db_session, tmp_path: Path):
    session, ws, _, _ = db_session
    save_plan_dsl(ws.id, DEFAULT_STARTER_DSL, session=session)
    persist_and_commit_contracts(ws.id, commit_to_kanban=False, session=session)
    dispatch_plan_swarm(ws.id, dry_run=True, swarm_db_path=tmp_path / "bb_tel.db", session=session)

    tel = get_engine_telemetry(ws.id, session=session)
    assert tel["initialized"] is True
    assert tel["revision"] == 1
    assert tel["contracts"]["total"] == 6
    assert tel["swarm_runs"] == 1
    assert tel["cost"]["within_budget"] is True


def test_phase7_http_routes_registered_and_non_breaking():
    """Verify Planning Engine routes mount cleanly alongside existing Development routes."""
    from fastapi import APIRouter
    from distr.gui.web.routes.development import planning_engine as pe_routes

    app = FastAPI()
    router = APIRouter()
    pe_routes.register_routes(router, templates=None)
    app.include_router(router)

    paths = {route.path for route in app.routes}
    expected = {
        "/workflows/studio/plan-workspaces/{workspace_id}/engine/state",
        "/workflows/studio/plan-workspaces/{workspace_id}/engine/dsl",
        "/workflows/studio/plan-workspaces/{workspace_id}/engine/patch",
        "/workflows/studio/plan-workspaces/{workspace_id}/engine/graph",
        "/workflows/studio/plan-workspaces/{workspace_id}/engine/graph/node/{page_key}",
        "/workflows/studio/plan-workspaces/{workspace_id}/engine/compile",
        "/workflows/studio/plan-workspaces/{workspace_id}/engine/contracts",
        "/workflows/studio/plan-workspaces/{workspace_id}/engine/contracts/{contract_key}/context",
        "/workflows/studio/plan-workspaces/{workspace_id}/engine/swarm/dispatch",
        "/workflows/studio/plan-workspaces/{workspace_id}/engine/swarm/runs",
        "/workflows/studio/plan-workspaces/{workspace_id}/engine/preview/{page_key}",
        "/workflows/studio/plan-workspaces/{workspace_id}/engine/review",
        "/workflows/studio/plan-workspaces/{workspace_id}/engine/telemetry",
    }
    assert expected.issubset(paths)
