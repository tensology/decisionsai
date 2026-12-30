"""Stall patterns: early ticket completion (run 388), protected-scope false positives (run 391),
shared-folder read-only clashes (run 379), watchdog MAX_ACTIVE_TICKETS override, and evaluator silent fallback.
"""
from __future__ import annotations

import json

from distr.core.db.kanban import KanbanTicket
from distr.core.db.workflow import AutoWorkflowRun
from distr.core.kanban import project_watchdog
from distr.core.kanban.project_execution import complete_execution_session, create_execution_session
from distr.core.workflow.coordination_plan import _complexity_evaluator_route
from distr.core.workflow.router import _protected_scope_conflicts
from tests.stalls.conftest import seed_workflow_graph


def test_step_completion_does_not_mark_ticket_complete_early(isolated_db, temp_git_repo):
    """Run 388: finishing step 1 with '100% done' when step 2 remains must NOT mark the ticket completed."""
    sf = isolated_db["session_factory"]
    with sf() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=3, ticket_count=1)
        wf_id = seeded["workflow"].id
        step1_id = seeded["steps"][0].id
        step2_id = seeded["steps"][1].id
        ticket_id = seeded["tickets"][0].id
        board_id = seeded["board"].id
        project_id = seeded["project"].id

        run = AutoWorkflowRun(
            workflow_id=wf_id,
            board_id=board_id,
            ticket_id=ticket_id,
            status="running",
            current_step_id=step1_id,
            run_data=json.dumps({}),
        )
        db.add(run)
        db.commit()
        run_id = run.id

    sess = create_execution_session(
        project_id=project_id,
        ticket_id=ticket_id,
        workflow_id=wf_id,
        run_id=run_id,
        step_id=step1_id,
        route_type="project_cli",
        route_backend="pi",
        selected_model="test-model",
        complexity="low",
        origin="workflow",
        input_packet={"read_only_expected": True, "working_dir": str(temp_git_repo)},
    )
    session_id = int(sess["id"]) if isinstance(sess, dict) else int(sess)

    complete_execution_session(
        session_id,
        success=True,
        output_packet={
            "summary": "100% done. Planning step finished.",
            "read_only_expected": True,
            "success": True,
        },
        status="completed",
    )

    with sf() as db:
        ticket = db.get(KanbanTicket, ticket_id)
        wf_status = str(getattr(ticket, "workflow_status", "") or "").lower()
        assert wf_status != "completed", (
            f"STALL/PREMATURE-COMPLETE REPRODUCED (run 388): step 1 completion marked ticket.workflow_status='completed' "
            f"while step {step2_id} still remains!"
        )


def test_protected_scope_ignores_reference_folder_and_video_prose(isolated_db):
    """Run 391: reference folder named 'Video, Media & Browser' + 'video/audio' prose must NOT trigger protected-scope block."""
    ticket_context = (
        "## Phase 16 — Polish CutRoom as a video editor\n"
        "Goal: Make CutRoom feel like a real video/audio editor with media bin, overlays, keyframes and captions.\n"
        "- References: '../references/Video, Media & Browser/ai-video-editor/' (do not modify reference repos; read-only).\n"
        "- Do not break existing audio routing."
    )
    worker_result = (
        "context_packet: Audited CutRoom video/audio editor scope. "
        "Will remove obsolete placeholder track from video/audio timeline once implementation starts. "
        "No files modified in this planning pass."
    )
    conflicts = _protected_scope_conflicts(ticket_context, worker_result)
    assert conflicts == [], (
        f"STALL REPRODUCED (run 391): false-positive protected_scope_conflicts on Video ref / video/audio prose: {conflicts}"
    )


def test_shared_folder_read_only_clash_between_parallel_runs(isolated_db, temp_git_repo):
    """Run 379: a read-only planning run on a shared folder must NOT clash with another active run."""
    sf = isolated_db["session_factory"]
    with sf() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=2, ticket_count=2)
        wf_id = seeded["workflow"].id
        step1_id = seeded["steps"][0].id
        t1_id, t2_id = seeded["tickets"][0].id, seeded["tickets"][1].id
        board_id = seeded["board"].id
        project_id = seeded["project"].id

        r1 = AutoWorkflowRun(workflow_id=wf_id, board_id=board_id, ticket_id=t1_id, status="running", current_step_id=step1_id, run_data="{}")
        r2 = AutoWorkflowRun(workflow_id=wf_id, board_id=board_id, ticket_id=t2_id, status="running", current_step_id=step1_id, run_data="{}")
        db.add_all([r1, r2])
        db.commit()
        r1_id, r2_id = r1.id, r2.id

    s1 = create_execution_session(
        project_id=project_id,
        ticket_id=t1_id,
        workflow_id=wf_id,
        run_id=r1_id,
        step_id=step1_id,
        route_type="project_cli",
        route_backend="pi",
        selected_model="test-model",
        complexity="low",
        origin="workflow",
        input_packet={"read_only_expected": False, "working_dir": str(temp_git_repo)},
        wait_for_lease_seconds=0.1,
    )
    assert s1 is not None

    s2 = create_execution_session(
        project_id=project_id,
        ticket_id=t2_id,
        workflow_id=wf_id,
        run_id=r2_id,
        step_id=step1_id,
        route_type="project_cli",
        route_backend="pi",
        selected_model="test-model",
        complexity="low",
        origin="workflow",
        input_packet={"read_only_expected": True, "working_dir": str(temp_git_repo)},
        wait_for_lease_seconds=0.1,
    )
    assert s2 is not None


def test_watchdog_does_not_override_workflow_max_parallel_tickets(isolated_db, temp_git_repo):
    """Watchdog MAX_ACTIVE_TICKETS must not cap a workflow configured for 8 parallel tickets down to 3."""
    sf = isolated_db["session_factory"]
    with sf() as db:
        seeded = seed_workflow_graph(
            db,
            project_folder=str(temp_git_repo),
            execution_mode="parallel",
            max_parallel_tickets=8,
            step_count=1,
            ticket_count=8,
        )
        board_id = seeded["board"].id

    assert project_watchdog.MAX_ACTIVE_TICKETS >= 8, (
        f"STALL/STARVATION REPRODUCED: MAX_ACTIVE_TICKETS is hard-capped at {project_watchdog.MAX_ACTIVE_TICKETS} (< 8)"
    )
    status = project_watchdog.watchdog_status(board_id)
    assert status.get("max_concurrent", 0) >= 8, (
        f"STALL/STARVATION REPRODUCED: watchdog_status returned max_concurrent={status.get('max_concurrent')} "
        f"instead of workflow's 8"
    )


def test_evaluator_no_silent_model_fallback():
    """Evaluator routing must not silently substitute hardcoded deepseek-v4.1-flash while claiming configured route."""
    settings = {
        "project_cli_high_auto": False,
        "project_cli_high_backend": "",
        "project_cli_high_model_provider": "",
        "project_cli_high_model": "",
    }
    route = _complexity_evaluator_route(
        settings,
        complexity="high",
        primary={"backend": "codex", "model_provider": "openai", "model": "gpt-5"},
    )
    fell_back_silently = (
        route.get("model") == "deepseek/deepseek-v4.1-flash-1214"
        and route.get("policy_source") == "configured_complexity_route"
    )
    assert not fell_back_silently, (
        f"STALL/SILENT-FALLBACK REPRODUCED: _complexity_evaluator_route silently substituted "
        f"{route.get('model')} while reporting policy_source={route.get('policy_source')!r}"
    )

