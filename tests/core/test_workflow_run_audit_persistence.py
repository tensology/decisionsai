"""Regression coverage for terminal workflow audit and ticket writeback."""

from __future__ import annotations

import contextlib
import json
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from distr.core.db import Base


def _make_factory():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


@contextlib.contextmanager
def _session_ctx(factory):
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _seed_terminal_run(factory):
    from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
    from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun, AutoWorkflowStep, AutoWorkflowStepResult
    from distr.core.kanban.result_packet import create_initial_result_packet_for_run

    session = factory()
    try:
        board = KanbanBoard(name="Decisions", in_use=True)
        session.add(board)
        session.flush()

        lane = KanbanLane(board_id=board.id, name="Current", position=0)
        session.add(lane)
        session.flush()

        ticket = KanbanTicket(
            lane_id=lane.id,
            title="Update docs note",
            description="Original ticket body.",
            priority="medium",
            position=0,
        )
        session.add(ticket)
        session.flush()

        workflow = AutoWorkflow(name="Docs Workflow", description="Update a docs note.")
        session.add(workflow)
        session.flush()

        step = AutoWorkflowStep(
            workflow_id=workflow.id,
            name="Update note",
            position=0,
            action_type="agent_instruction",
            instruction="Update the docs note.",
            status="passed",
        )
        session.add(step)
        session.flush()

        run = AutoWorkflowRun(
            workflow_id=workflow.id,
            board_id=board.id,
            ticket_id=ticket.id,
            current_step_id=step.id,
            status="running",
            run_data=json.dumps(
                {
                    "risk_profile": {"level": "low", "signals": [], "risk_type": "standard"},
                    "result_packet": create_initial_result_packet_for_run(
                        ticket_id=ticket.id,
                        board_id=board.id,
                        board_name=board.name,
                        project_id=None,
                        project_name=None,
                        execution_lane="cursor",
                    ),
                }
            ),
        )
        session.add(run)
        session.flush()

        session.add(
            AutoWorkflowStepResult(
                step_id=step.id,
                run_id=run.id,
                agent_response="Updated the docs note and checked the output.",
                status="passed",
            )
        )
        ids = {
            "board_id": board.id,
            "ticket_id": ticket.id,
            "workflow_id": workflow.id,
            "step_id": step.id,
            "run_id": run.id,
        }
        session.commit()
        return ids
    finally:
        session.close()


def test_complete_run_persists_terminal_packet_ticket_note_and_audit_entry():
    from distr.core.db.kanban import KanbanLane, KanbanTicket, KanbanTicketAuditEntry
    from distr.core.db.workflow import AutoWorkflowRun, AutoWorkflowStep
    from distr.core.kanban.lifecycle import move_ticket_to_delivery_lane
    from distr.core.workflow.dispatcher import complete_run

    factory = _make_factory()
    ids = _seed_terminal_run(factory)

    def get_session():
        return _session_ctx(factory)

    # Starting a real workflow advances Backlog to In Progress. A successful
    # terminal result may then advance In Progress to QA, but never to Complete.
    with get_session() as session:
        move_ticket_to_delivery_lane(session, ids["ticket_id"], "In Progress")
        skipped_branch = AutoWorkflowStep(
            workflow_id=ids["workflow_id"],
            name="Correct only if review fails",
            position=1,
            action_type="agent_instruction",
            instruction="Correct review findings.",
            status="pending",
        )
        session.add(skipped_branch)
        session.flush()
        skipped_branch_id = skipped_branch.id

    with patch("distr.core.workflow.dispatcher.get_session", get_session), patch(
        "distr.core.workflow.dispatcher.increment_workflow_updated", MagicMock()
    ), patch("distr.core.workflow.dispatcher.record_workflow_chat_event", MagicMock()), patch(
        "distr.gui.web.kanban_events.increment_kanban_updated", MagicMock()
    ), patch("distr.core.workflow_engine.agent_bridge.WorkflowAgentBridge", MagicMock()):
        assert complete_run(ids["run_id"], "completed") is True

    with get_session() as session:
        run = session.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == ids["run_id"]).first()
        ticket = session.query(KanbanTicket).filter(KanbanTicket.id == ids["ticket_id"]).first()
        audit_entries = (
            session.query(KanbanTicketAuditEntry)
            .filter(KanbanTicketAuditEntry.ticket_id == ids["ticket_id"])
            .order_by(KanbanTicketAuditEntry.id.asc())
            .all()
        )

        run_data = json.loads(run.run_data or "{}")
        packet = run_data["result_packet"]

        assert run.status == "completed"
        assert (
            session.query(AutoWorkflowStep)
            .filter(AutoWorkflowStep.id == skipped_branch_id)
            .one()
            .status
            == "skipped"
        )
        assert packet["status"] == "completed"
        assert packet["summary"] == f"Workflow run {ids['run_id']} finished with status: completed."
        assert packet["audit"]["final_verdict"] == "pass"
        assert f"workflow_run:{ids['run_id']}" in packet["artifacts"]["logs"]

        assert ticket.workflow_status == "completed"
        assert session.query(KanbanLane).filter(KanbanLane.id == ticket.lane_id).one().name == "QA"
        # The ticket brief stays stable. Terminal evidence belongs to the
        # durable run receipt and audit ledger, not duplicated description text.
        assert ticket.description == "Original ticket body."

        assert audit_entries
        terminal = audit_entries[-1]
        assert terminal.run_id == ids["run_id"]
        assert terminal.status == "completed"
        assert terminal.final_verdict == "pass"


def test_explicitly_unverified_run_cannot_publish_a_completed_summary():
    from distr.core.db.kanban import KanbanLane, KanbanTicket
    from distr.core.db.workflow import AutoWorkflowRun
    from distr.core.kanban.lifecycle import move_ticket_to_delivery_lane
    from distr.core.workflow.dispatcher import complete_run

    factory = _make_factory()
    ids = _seed_terminal_run(factory)

    def get_session():
        return _session_ctx(factory)

    with get_session() as session:
        move_ticket_to_delivery_lane(session, ids["ticket_id"], "In Progress")
        run = session.get(AutoWorkflowRun, ids["run_id"])
        run_data = json.loads(run.run_data)
        packet = run_data["result_packet"]
        packet["human_summary"] = "Completed."
        packet["audit"].update(final_verdict="cannot_determine", rationale="The PostgreSQL driver failed.")
        run.run_data = json.dumps(run_data)
        session.commit()

    with patch("distr.core.workflow.dispatcher.get_session", get_session), patch(
        "distr.core.workflow.dispatcher.increment_workflow_updated"
    ), patch("distr.core.workflow.dispatcher.record_workflow_chat_event") as event, patch(
        "distr.gui.web.kanban_events.increment_kanban_updated"
    ), patch("distr.core.workflow_engine.agent_bridge.WorkflowAgentBridge"):
        assert complete_run(ids["run_id"], "completed") is True

    with get_session() as session:
        run = session.get(AutoWorkflowRun, ids["run_id"])
        packet = json.loads(run.run_data)["result_packet"]
        ticket = session.get(KanbanTicket, ids["ticket_id"])
        assert run.status == ticket.workflow_status == packet["status"] == "failed"
        assert session.get(KanbanLane, ticket.lane_id).name == "In Progress"
        assert packet["audit"]["final_verdict"] == "cannot_determine"
        assert packet["audit"]["rationale"] == "The PostgreSQL driver failed."
        assert "human_summary" not in packet
        assert event.call_args.kwargs == {"status": "failed", "summary": packet["summary"]}


@pytest.fixture(autouse=True)
def _validated_packet_for_transport_fixture(monkeypatch):
    # Spec 04 G5 now replays at the lane boundary; these tests cover post-check transport.
    monkeypatch.setattr("distr.core.kanban.validation.require_validation_lane", lambda *args, **kwargs: None)
    monkeypatch.setattr("distr.core.kanban.validation.inspect_ticket_validation",
                        lambda *args, **kwargs: {"state": "ready_for_qa", "stopped_at": "G6", "reason": ""})


@pytest.mark.parametrize("original_lane", ["In Progress", "QA"])
def test_independent_gate_stops_completed_workflow_publication(monkeypatch, original_lane):
    from distr.core.db.kanban import KanbanLane, KanbanTicket
    from distr.core.db.workflow import AutoWorkflowRun, AutoWorkflowStep
    from distr.core.kanban.lifecycle import move_ticket_to_delivery_lane
    from distr.core.workflow.dispatcher import complete_run
    from distr.core.workflow_engine.agent_bridge import WorkflowAgentBridge

    factory = _make_factory()
    ids = _seed_terminal_run(factory)

    def get_session():
        return _session_ctx(factory)

    with get_session() as session:
        move_ticket_to_delivery_lane(session, ids["ticket_id"], "In Progress")
        if original_lane == "QA":
            move_ticket_to_delivery_lane(session, ids["ticket_id"], "QA")
        contingency = AutoWorkflowStep(
            workflow_id=ids["workflow_id"], name="Review again", position=1,
            action_type="agent_instruction", instruction="Recheck the result.", status="pending",
        )
        session.add(contingency)
        session.flush()
        contingency_id = contingency.id
        session.commit()

    gate = MagicMock(return_value={
        "state": "failed", "stopped_at": "G2", "reason": "The independent test failed.",
    })
    monkeypatch.setattr("distr.core.kanban.validation.inspect_ticket_validation", gate)
    def reject_lane(*args, **kwargs):
        from distr.core.kanban.validation import ValidationBlocked
        raise ValidationBlocked("G2: The independent test failed.")
    monkeypatch.setattr("distr.core.kanban.validation.require_validation_lane", reject_lane)
    monkeypatch.setattr("distr.core.workflow.dispatcher.get_session", get_session)
    monkeypatch.setattr("distr.core.workflow.dispatcher.increment_workflow_updated", MagicMock())
    event = MagicMock()
    monkeypatch.setattr("distr.core.workflow.dispatcher.record_workflow_chat_event", event)
    monkeypatch.setattr("distr.gui.web.kanban_events.increment_kanban_updated", MagicMock())
    bridge = MagicMock()
    monkeypatch.setattr("distr.core.workflow_engine.agent_bridge.WorkflowAgentBridge", bridge)

    assert complete_run(ids["run_id"], "completed")

    with get_session() as session:
        run = session.get(AutoWorkflowRun, ids["run_id"])
        ticket = session.get(KanbanTicket, ids["ticket_id"])
        run_data = json.loads(run.run_data)
        packet = run_data["result_packet"]
        assert run.status == ticket.workflow_status == packet["status"] == "failed"
        assert packet["audit"]["final_verdict"] == "needs_changes"
        assert "G2: The independent test failed." in packet["summary"]
        assert event.call_args.kwargs == {"status": "failed", "summary": packet["summary"]}
        delivered = bridge.return_value.on_workflow_completed.call_args.args[1]
        assert delivered["terminal_warning"] == packet["summary"]
        assert packet["summary"] in WorkflowAgentBridge._generate_report(delivered)
        assert session.get(KanbanLane, ticket.lane_id).name == original_lane
        assert session.get(AutoWorkflowStep, contingency_id).status == "pending"
        assert "queue_handoff_pending" not in run_data


def test_terminal_ticket_lifecycle_survives_audit_telemetry_failure():
    """Audit persistence is observability, never a lifecycle dependency."""
    from distr.core.db.kanban import KanbanLane, KanbanTicket
    from distr.core.kanban.lifecycle import move_ticket_to_delivery_lane
    from distr.core.workflow.dispatcher import complete_run

    factory = _make_factory()
    ids = _seed_terminal_run(factory)

    def get_session():
        return _session_ctx(factory)

    with get_session() as session:
        move_ticket_to_delivery_lane(session, ids["ticket_id"], "In Progress")

    with patch("distr.core.workflow.dispatcher.get_session", get_session), patch(
        "distr.core.workflow.dispatcher.increment_workflow_updated", MagicMock()
    ), patch("distr.core.workflow.dispatcher.record_workflow_chat_event", MagicMock()), patch(
        "distr.gui.web.kanban_events.increment_kanban_updated", MagicMock()
    ), patch("distr.core.workflow_engine.agent_bridge.WorkflowAgentBridge", MagicMock()), patch(
        "distr.core.workflow.dispatcher.append_ticket_audit_entry",
        side_effect=RuntimeError("telemetry unavailable"),
    ):
        assert complete_run(ids["run_id"], "completed") is True

    with get_session() as session:
        ticket = session.query(KanbanTicket).filter(KanbanTicket.id == ids["ticket_id"]).one()
        lane = session.query(KanbanLane).filter(KanbanLane.id == ticket.lane_id).one()
        assert ticket.workflow_status == "completed"
        assert lane.name == "QA"


def test_failed_run_stays_in_progress_for_retry_or_human_direction():
    from distr.core.db.kanban import KanbanLane, KanbanTicket
    from distr.core.db.workflow import AutoWorkflowRun
    from distr.core.kanban.lifecycle import ensure_delivery_lanes, move_ticket_to_delivery_lane
    from distr.core.workflow.dispatcher import complete_run

    factory = _make_factory()
    ids = _seed_terminal_run(factory)

    def get_session():
        return _session_ctx(factory)

    with get_session() as session:
        ticket = session.query(KanbanTicket).filter(KanbanTicket.id == ids["ticket_id"]).one()
        current_lane = session.query(KanbanLane).filter(KanbanLane.id == ticket.lane_id).one()
        ensure_delivery_lanes(
            session,
            current_lane.board_id,
            legacy_source_names=("Current",),
        )
        move_ticket_to_delivery_lane(session, ticket.id, "In Progress")

    with patch("distr.core.workflow.dispatcher.get_session", get_session), patch(
        "distr.core.workflow.dispatcher.increment_workflow_updated", MagicMock()
    ), patch("distr.core.workflow.dispatcher.record_workflow_chat_event", MagicMock()), patch(
        "distr.gui.web.kanban_events.increment_kanban_updated", MagicMock()
    ), patch("distr.core.workflow_engine.agent_bridge.WorkflowAgentBridge", MagicMock()):
        assert complete_run(ids["run_id"], "failed") is True

    with get_session() as session:
        run = session.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == ids["run_id"]).one()
        ticket = session.query(KanbanTicket).filter(KanbanTicket.id == ids["ticket_id"]).one()
        lane = session.query(KanbanLane).filter(KanbanLane.id == ticket.lane_id).one()

        assert run.status == "failed"
        assert ticket.workflow_status == "failed"
        assert lane.name == "In Progress"


def test_research_screenshots_do_not_trigger_terminal_product_ui_gate():
    from distr.core.db.kanban import KanbanLane, KanbanTicket
    from distr.core.db.workflow import AutoWorkflowRun
    from distr.core.kanban.lifecycle import move_ticket_to_delivery_lane
    from distr.core.workflow.dispatcher import complete_run

    factory = _make_factory()
    ids = _seed_terminal_run(factory)

    def get_session():
        return _session_ctx(factory)

    with get_session() as session:
        move_ticket_to_delivery_lane(session, ids["ticket_id"], "In Progress")
        run = session.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == ids["run_id"]).one()
        run_data = json.loads(run.run_data or "{}")
        run_data["ticket_execution_profile"] = {
            "kind": "research_documentation",
            "research_only": True,
            "implementation_required": False,
            "ui_evidence_required": True,
            "explicit_no_code": True,
        }
        run_data["waiting_kind"] = "provider_preflight"
        run_data["waiting_prompt"] = "Choose another model."
        run_data["waiting_result"] = "A superseded worker failed."
        run_data["waiting_passed"] = False
        run_data["result_packet"]["artifacts"]["ui_quality"] = {
            "after_screenshot": "/tmp/source-evidence.png",
        }
        run.run_data = json.dumps(run_data)

    with patch("distr.core.workflow.dispatcher.get_session", get_session), patch(
        "distr.core.workflow.dispatcher._record_packet_ui_quality_validation"
    ) as record_ui, patch(
        "distr.core.workflow.dispatcher.increment_workflow_updated", MagicMock()
    ), patch("distr.core.workflow.dispatcher.record_workflow_chat_event", MagicMock()), patch(
        "distr.gui.web.kanban_events.increment_kanban_updated", MagicMock()
    ), patch("distr.core.workflow_engine.agent_bridge.WorkflowAgentBridge", MagicMock()):
        assert complete_run(ids["run_id"], "completed") is True

    record_ui.assert_not_called()
    with get_session() as session:
        run = session.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == ids["run_id"]).one()
        ticket = session.query(KanbanTicket).filter(KanbanTicket.id == ids["ticket_id"]).one()
        lane = session.query(KanbanLane).filter(KanbanLane.id == ticket.lane_id).one()
        assert run.status == "completed"
        terminal_data = json.loads(run.run_data or "{}")
        assert "waiting_kind" not in terminal_data
        assert "waiting_prompt" not in terminal_data
        assert "waiting_result" not in terminal_data
        assert ticket.workflow_status == "completed"
        assert lane.name == "QA"


def test_complete_run_allows_ui_heavy_packet_with_taste_aware_validation():
    from distr.core.db.workflow import AutoWorkflowRun
    from distr.core.workflow.dispatcher import complete_run

    factory = _make_factory()
    ids = _seed_terminal_run(factory)

    def get_session():
        return _session_ctx(factory)

    with get_session() as session:
        run = session.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == ids["run_id"]).one()
        run_data = json.loads(run.run_data or "{}")
        run_data["risk_profile"] = {
            "level": "high",
            "signals": ["ui", "flow"],
            "risk_type": "product_conversion",
        }
        packet = run_data["result_packet"]
        packet["artifacts"] = {
            "logs": [],
            "screenshots": ["/tmp/decisions/workflow_screenshots/ui-after.png"],
            "diffs_or_patches": [],
            "links": [],
            "ui_quality": {
                "before_unavailable_reason": "Terminal run did not provide a before screenshot slot.",
                "after_screenshot": "/tmp/decisions/workflow_screenshots/ui-after.png",
                "flow_summary": "Opened settings and saved the compact form.",
                "happy_path_steps": ["Save"],
                "click_count": 1,
                "layout_hierarchy_notes": "Kept the compact form hierarchy clear and the save action primary.",
            },
        }
        packet["execution"] = {
            "action_trace": [{"action_type": "click", "description": "Save"}],
            "validation_snapshots": [
                {
                    "validation_type": "ui_quality",
                    "verdict": "pass",
                    "expected": "UI work includes screenshots and flow evidence before completion.",
                    "observed": "Flow summary: opened settings and saved the compact form.",
                    "standards_context": "[VISUAL TASTE MEMORY]\n- approved: Compact operational controls.",
                }
            ],
        }
        packet["tests_and_checks"] = {
            "tests_run": ["lint", "typecheck", "build", "tests"],
            "results": [],
        }
        run.run_data = json.dumps(run_data)

    with patch("distr.core.workflow.dispatcher.get_session", get_session), patch(
        "distr.core.workflow.dispatcher.increment_workflow_updated", MagicMock()
    ), patch("distr.core.workflow.dispatcher.record_workflow_chat_event", MagicMock()), patch(
        "distr.gui.web.kanban_events.increment_kanban_updated", MagicMock()
    ), patch("distr.core.workflow_engine.agent_bridge.WorkflowAgentBridge", MagicMock()):
        assert complete_run(ids["run_id"], "completed") is True

    with get_session() as session:
        run = session.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == ids["run_id"]).one()
        run_status = run.status
        run_data = json.loads(run.run_data or "{}")
        packet = run_data["result_packet"]

    assert run_status == "completed"
    assert packet["status"] == "completed"
    assert packet["audit"]["final_verdict"] == "pass"
    assert "workflow_run:" + str(ids["run_id"]) in packet["artifacts"]["logs"]
    assert packet["execution"]["validation_snapshots"][0]["validation_type"] == "ui_quality"


def test_complete_run_records_ui_quality_validation_from_visual_baseline_artifacts(tmp_path):
    from distr.core.db.orchestrator import OrchestratorValidationRecord, OrchestratorVisualBaselineScreen, OrchestratorVisualBaselineSet
    from distr.core.db.workflow import AutoWorkflowRun
    from distr.core.workflow.dispatcher import complete_run

    factory = _make_factory()
    ids = _seed_terminal_run(factory)
    baseline_path = tmp_path / "baseline.png"
    candidate_path = tmp_path / "candidate.png"
    Image.new("RGB", (4, 4), color=(34, 92, 160)).save(baseline_path)
    Image.new("RGB", (4, 4), color=(34, 92, 160)).save(candidate_path)

    def get_session():
        return _session_ctx(factory)

    with get_session() as session:
        baseline = OrchestratorVisualBaselineSet(
            name="Gold Admin",
            scope="board",
            scope_id=ids["board_id"],
            description="Reference dashboard.",
        )
        session.add(baseline)
        session.flush()
        session.add(
            OrchestratorVisualBaselineScreen(
                baseline_set_id=baseline.id,
                screen_name="Dashboard",
                screenshot_path=str(baseline_path),
            )
        )

        run = session.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == ids["run_id"]).one()
        run_data = json.loads(run.run_data or "{}")
        packet = run_data["result_packet"]
        packet["artifacts"]["screenshots"] = [str(candidate_path)]
        packet["artifacts"]["ui_quality"] = {
            "before_unavailable_reason": "No before screenshot was captured for this UI step.",
            "after_screenshot": str(candidate_path),
            "flow_summary": "Opened the dashboard and confirmed the dense admin overview.",
            "happy_path_steps": ["Open dashboard"],
            "click_count": 1,
            "layout_hierarchy_notes": "Kept the dense admin overview hierarchy aligned to the reference dashboard.",
            "visual_baseline_name": "Gold Admin",
            "baseline_screen_name": "Dashboard",
            "visual_diff_threshold": 0.01,
        }
        packet["execution"]["validation_snapshots"] = []
        run.run_data = json.dumps(run_data)

    with patch("distr.core.workflow.dispatcher.get_session", get_session), patch(
        "distr.core.orchestrator.get_session", get_session
    ), patch("distr.core.db.get_session", get_session), patch(
        "distr.core.workflow.dispatcher.increment_workflow_updated", MagicMock()
    ), patch("distr.core.workflow.dispatcher.record_workflow_chat_event", MagicMock()), patch(
        "distr.gui.web.kanban_events.increment_kanban_updated", MagicMock()
    ), patch("distr.core.workflow_engine.agent_bridge.WorkflowAgentBridge", MagicMock()):
        assert complete_run(ids["run_id"], "completed") is True

    with get_session() as session:
        run = session.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == ids["run_id"]).one()
        run_data = json.loads(run.run_data or "{}")
        packet = run_data["result_packet"]
        validations = session.query(OrchestratorValidationRecord).all()
        validation_types = [row.validation_type for row in validations]

    assert len(validations) == 1
    assert validation_types == ["ui_quality"]
    snapshot = packet["execution"]["validation_snapshots"][0]
    assert snapshot["validation_type"] == "ui_quality"
    assert snapshot["verdict"] == "pass"
    assert snapshot["visual_baseline"]["baseline_name"] == "Gold Admin"
    assert snapshot["visual_baseline"]["screen_results"][0]["status"] == "pass"


def test_complete_run_queues_correction_for_failed_visual_baseline_validation(tmp_path):
    from distr.core.db.orchestrator import (
        OrchestratorCorrectionAttempt,
        OrchestratorValidationRecord,
        OrchestratorVisualBaselineScreen,
        OrchestratorVisualBaselineSet,
    )
    from distr.core.db.workflow import AutoWorkflowRun
    from distr.core.workflow.dispatcher import complete_run

    factory = _make_factory()
    ids = _seed_terminal_run(factory)
    baseline_path = tmp_path / "baseline.png"
    candidate_path = tmp_path / "candidate.png"
    Image.new("RGB", (4, 4), color=(34, 92, 160)).save(baseline_path)
    Image.new("RGB", (4, 4), color=(210, 64, 64)).save(candidate_path)

    def get_session():
        return _session_ctx(factory)

    with get_session() as session:
        baseline = OrchestratorVisualBaselineSet(
            name="Gold Admin",
            scope="board",
            scope_id=ids["board_id"],
            description="Reference dashboard.",
        )
        session.add(baseline)
        session.flush()
        session.add(
            OrchestratorVisualBaselineScreen(
                baseline_set_id=baseline.id,
                screen_name="Dashboard",
                screenshot_path=str(baseline_path),
            )
        )

        run = session.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == ids["run_id"]).one()
        run_data = json.loads(run.run_data or "{}")
        packet = run_data["result_packet"]
        packet["artifacts"]["screenshots"] = [str(candidate_path)]
        packet["artifacts"]["ui_quality"] = {
            "before_unavailable_reason": "No before screenshot was captured for this UI step.",
            "after_screenshot": str(candidate_path),
            "flow_summary": "Opened the dashboard and confirmed the overview.",
            "happy_path_steps": ["Open dashboard"],
            "click_count": 1,
            "visual_baseline_name": "Gold Admin",
            "baseline_screen_name": "Dashboard",
            "visual_diff_threshold": 0.01,
        }
        packet["execution"]["validation_snapshots"] = []
        run.run_data = json.dumps(run_data)

    with patch("distr.core.workflow.dispatcher.get_session", get_session), patch(
        "distr.core.orchestrator.get_session", get_session
    ), patch("distr.core.db.get_session", get_session), patch(
        "distr.core.workflow.dispatcher.increment_workflow_updated", MagicMock()
    ), patch("distr.core.workflow.dispatcher.record_workflow_chat_event", MagicMock()), patch(
        "distr.gui.web.kanban_events.increment_kanban_updated", MagicMock()
    ), patch("distr.core.workflow_engine.agent_bridge.WorkflowAgentBridge", MagicMock()):
        assert complete_run(ids["run_id"], "completed") is True

    with get_session() as session:
        run = session.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == ids["run_id"]).one()
        run_status = run.status
        run_data = json.loads(run.run_data or "{}")
        packet = run_data["result_packet"]
        validations = session.query(OrchestratorValidationRecord).all()
        attempts = session.query(OrchestratorCorrectionAttempt).all()
        attempt_ids = [row.id for row in attempts]
        attempt_statuses = [row.status for row in attempts]
        correction_packets = [json.loads(row.correction_packet or "{}") for row in attempts]

    assert run_status == "failed"
    assert packet["audit"]["final_verdict"] == "needs_changes"
    snapshot = packet["execution"]["validation_snapshots"][0]
    assert snapshot["validation_type"] == "ui_quality"
    assert snapshot["verdict"] == "fail"
    assert snapshot["visual_baseline"]["baseline_name"] == "Gold Admin"
    assert snapshot["visual_baseline"]["screen_results"][0]["status"] == "fail"
    assert len(validations) == 1
    assert len(attempts) == 1
    assert attempt_statuses == ["queued"]
    assert snapshot["correction_attempt_id"] == attempt_ids[0]
    assert correction_packets[0]["failed_validation"]["validation_type"] == "ui_quality"
    assert "visual baseline" in correction_packets[0]["failed_validation"]["correction_hint"].lower()


def test_complete_run_does_not_auto_dispatch_failed_visual_baseline_correction(tmp_path):
    from distr.core.db.orchestrator import (
        OrchestratorCorrectionAttempt,
        OrchestratorVisualBaselineScreen,
        OrchestratorVisualBaselineSet,
    )
    from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun
    from distr.core.workflow.dispatcher import complete_run

    factory = _make_factory()
    ids = _seed_terminal_run(factory)
    baseline_path = tmp_path / "baseline.png"
    candidate_path = tmp_path / "candidate.png"
    Image.new("RGB", (4, 4), color=(34, 92, 160)).save(baseline_path)
    Image.new("RGB", (4, 4), color=(210, 64, 64)).save(candidate_path)

    def get_session():
        return _session_ctx(factory)

    with get_session() as session:
        workflow = session.query(AutoWorkflow).filter(AutoWorkflow.id == ids["workflow_id"]).one()
        workflow.run_settings = json.dumps({
            "auto_dispatch_corrections": True,
            "max_correction_attempts": 2,
        })
        baseline = OrchestratorVisualBaselineSet(
            name="Gold Admin",
            scope="board",
            scope_id=ids["board_id"],
            description="Reference dashboard.",
        )
        session.add(baseline)
        session.flush()
        session.add(
            OrchestratorVisualBaselineScreen(
                baseline_set_id=baseline.id,
                screen_name="Dashboard",
                screenshot_path=str(baseline_path),
            )
        )

        run = session.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == ids["run_id"]).one()
        run_data = json.loads(run.run_data or "{}")
        packet = run_data["result_packet"]
        packet["artifacts"]["screenshots"] = [str(candidate_path)]
        packet["artifacts"]["ui_quality"] = {
            "before_unavailable_reason": "No before screenshot was captured for this UI step.",
            "after_screenshot": str(candidate_path),
            "flow_summary": "Opened the dashboard and confirmed the overview.",
            "happy_path_steps": ["Open dashboard"],
            "click_count": 1,
            "visual_baseline_name": "Gold Admin",
            "baseline_screen_name": "Dashboard",
            "visual_diff_threshold": 0.01,
        }
        packet["execution"]["validation_snapshots"] = []
        run.run_data = json.dumps(run_data)

    with patch("distr.core.workflow.dispatcher.get_session", get_session), patch(
        "distr.core.orchestrator.get_session", get_session
    ), patch("distr.core.db.get_session", get_session), patch(
        "distr.core.workflow.dispatcher.increment_workflow_updated", MagicMock()
    ), patch("distr.core.workflow.dispatcher.record_workflow_chat_event", MagicMock()), patch(
        "distr.gui.web.kanban_events.increment_kanban_updated", MagicMock()
    ), patch("distr.core.workflow_engine.agent_bridge.WorkflowAgentBridge", MagicMock()), patch(
        "distr.core.workflow.dispatcher.StepDispatcher.run_in_workflow",
        return_value={"success": True},
    ) as dispatch:
        assert complete_run(ids["run_id"], "completed") is True

    with get_session() as session:
        run = session.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == ids["run_id"]).one()
        run_status = run.status
        completed_at = run.completed_at
        run_data = json.loads(run.run_data or "{}")
        attempts = session.query(OrchestratorCorrectionAttempt).all()
        attempt_ids = [row.id for row in attempts]
        attempt_statuses = [row.status for row in attempts]
        dispatch_results = [json.loads(row.dispatch_result or "{}") for row in attempts]

    assert run_status == "failed"
    assert completed_at is not None
    assert "pending_correction" not in run_data
    assert attempt_statuses == ["queued"]
    dispatch.assert_not_called()
