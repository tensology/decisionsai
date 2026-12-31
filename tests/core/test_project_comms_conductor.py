"""Tests for the attention-aware Project Communication Conductor."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine

from distr.core.project_comms_conductor import (
    classify_workflow_event,
    compose_project_brief,
    flush_project_digest,
    get_project_comms_mode,
    parse_comms_preference_command,
    record_project_outcome,
    set_project_comms_mode,
    strip_workflow_jargon,
)


@pytest.fixture()
def isolated_engine(tmp_path: Path):
    db_file = tmp_path / "comms_test.db"
    eng = create_engine(f"sqlite:///{db_file}")
    try:
        yield eng
    finally:
        eng.dispose()


def test_internal_step_events_are_always_silent_in_default_mode():
    for kind in ("step_start", "route_selection", "step_done", "failover", "internal_bounce"):
        assert classify_workflow_event(event_kind=kind, mode="wave_digest") == "silent_log"
        assert classify_workflow_event(event_kind=kind, mode="decisions_only") == "silent_log"


def test_decisions_and_failures_always_interrupt_immediately():
    assert classify_workflow_event(event_kind="step_start", requires_response=True, mode="decisions_only") == "immediate_interrupt"
    assert classify_workflow_event(event_kind="run_done", status="failed", mode="decisions_only") == "immediate_interrupt"
    assert classify_workflow_event(event_kind="run_done", status="failed", mode="wave_digest") == "immediate_interrupt"


def test_wave_boundary_coalesces_parallel_completions_into_one_brief(isolated_engine):
    # Runs 1 and 2 finish while run 3 is still active -> queued silently
    a1 = record_project_outcome(
        project_id=9,
        run_id=420,
        ticket_id=525,
        ticket_title="Plan 30 · Phase 6 — Turn the flow map into real sitemap edges",
        project_name="DecisionsAI",
        outcome="completed",
        active_runs_override=2,
        now=1000.0,
        engine=isolated_engine,
    )
    assert a1.action == "queued_for_wave"
    assert a1.brief_text == ""

    a2 = record_project_outcome(
        project_id=9,
        run_id=422,
        ticket_id=536,
        ticket_title="Plan 30 · Phase 17 — Polish the Lepton board, including smooth wires",
        project_name="DecisionsAI",
        outcome="completed",
        active_runs_override=1,
        now=1030.0,
        engine=isolated_engine,
    )
    assert a2.action == "queued_for_wave"

    # Run 3 finishes and no other runs remain -> one combined plain-English brief
    a3 = record_project_outcome(
        project_id=9,
        run_id=425,
        ticket_id=526,
        ticket_title="Plan 30 · Phase 7 — Add persistent sticky notes to the sitemap",
        project_name="DecisionsAI",
        outcome="completed",
        active_runs_override=0,
        now=1060.0,
        engine=isolated_engine,
    )
    assert a3.action == "deliver_now"
    assert a3.item_count == 3
    assert "DecisionsAI update: 3 items finished and moved to QA" in a3.brief_text
    assert "Nothing needed from you." in a3.brief_text

    # Idempotent: subsequent flush has nothing left to say
    again = flush_project_digest(9, project_name="DecisionsAI", engine=isolated_engine)
    assert again.action == "silent"
    assert again.brief_text == ""


def test_coalesce_window_flushes_when_sibling_runs_long(isolated_engine):
    set_project_comms_mode(9, "wave_digest", coalesce_seconds=60, engine=isolated_engine)
    a1 = record_project_outcome(
        project_id=9,
        run_id=501,
        ticket_id=527,
        ticket_title="Show real Pencil thumbnails on sitemap pages",
        project_name="DecisionsAI",
        outcome="completed",
        active_runs_override=1,
        now=2000.0,
        engine=isolated_engine,
    )
    assert a1.action == "queued_for_wave"

    # 70s later (> 60s coalesce window), next completion flushes both even though 1 run is still active
    a2 = record_project_outcome(
        project_id=9,
        run_id=502,
        ticket_id=528,
        ticket_title="Fix Compare finishes",
        project_name="DecisionsAI",
        outcome="completed",
        active_runs_override=1,
        now=2070.0,
        engine=isolated_engine,
    )
    assert a2.action == "deliver_now"
    assert a2.item_count == 2


def test_decisions_only_mode_suppresses_completed_digests_until_asked(isolated_engine):
    set_project_comms_mode(9, "decisions_only", engine=isolated_engine)
    mode, _ = get_project_comms_mode(9, engine=isolated_engine)
    assert mode == "decisions_only"

    a1 = record_project_outcome(
        project_id=9,
        run_id=601,
        ticket_id=527,
        ticket_title="Show real Pencil thumbnails on sitemap pages",
        project_name="DecisionsAI",
        outcome="completed",
        active_runs_override=0,
        now=3000.0,
        engine=isolated_engine,
    )
    assert a1.action == "silent"

    # On-demand flush (force=True) still delivers the concise summary when Paul asks
    summary = flush_project_digest(9, project_name="DecisionsAI", force=True, engine=isolated_engine)
    assert summary.action == "deliver_now"
    assert "Show real Pencil thumbnails on sitemap pages finished and passed checks." in summary.brief_text


def test_brief_strips_step_ids_run_ids_paths_and_model_jargon():
    dirty = (
        "Run #427 step 2193 in /Users/paul/development/DecisionsAI/distr/core/foo.py "
        "using openrouter/deepseek/deepseek-v4.1-flash-1214 finished"
    )
    clean = strip_workflow_jargon(dirty)
    assert "427" not in clean
    assert "2193" not in clean
    assert "/Users/paul" not in clean
    assert "deepseek" not in clean.lower()
    assert "openrouter" not in clean.lower()

    brief = compose_project_brief(
        "DecisionsAI",
        [{"ticket_title": "Plan 30 · Phase 8 — Show real Pencil thumbnails", "outcome": "completed"}],
    )
    assert "Plan 30" not in brief
    assert "Phase 8" not in brief
    assert "Show real Pencil thumbnails finished and passed checks." in brief


def test_natural_language_comms_preference_commands():
    assert parse_comms_preference_command("Only tell me when you need me") == {
        "action": "set_mode",
        "mode": "decisions_only",
    }
    assert parse_comms_preference_command("Too much detail, stop narrating") == {
        "action": "set_mode",
        "mode": "decisions_only",
    }
    assert parse_comms_preference_command("Switch to wave summaries") == {
        "action": "set_mode",
        "mode": "wave_digest",
    }
    assert parse_comms_preference_command("Give me a summary of DecisionsAI") == {
        "action": "flush_summary",
    }


def test_step_start_never_speaks_via_engagement_layer():
    from distr.core.kanban.ticket_workflow_engagement import notify_ticket_workflow_progress

    with (
        patch("distr.core.kanban.ticket_workflow_engagement._run_context", return_value={"run_data": {"project_id": 9}}),
        patch("distr.core.kanban.ticket_workflow_engagement.HumanEngagementService") as eng_cls,
        patch("distr.core.signals.speak_text_directly_event_queue") as speak_mock,
    ):
        notify_ticket_workflow_progress(
            run_id=427,
            step_id=2191,
            body="I've started work on #527. This is step 1.",
            state_fingerprint="step_start:2191",
            priority="high",
            audible=True,
        )

    eng_cls.assert_not_called()
    speak_mock.assert_not_called()


def test_post_execution_has_no_direct_tts_bypass():
    src = Path("distr/core/workflow/post_execution.py").read_text(encoding="utf-8")
    assert "speak_text_directly_event_queue(prepare_workflow_voice_text" not in src


def test_implement_and_correct_steps_get_80_round_budget():
    from distr.core.workflow.run_limits import run_limits_for_scope

    assert run_limits_for_scope(step_role="implement").tool_rounds == 80
    assert run_limits_for_scope(step_role="correct").tool_rounds == 80
    assert run_limits_for_scope(step_role="review").tool_rounds == 80


def test_execution_nudges_skips_workflow_step_sessions():
    src = Path("distr/core/initiative/service/execution_nudges.py").read_text(encoding="utf-8")
    assert 'getattr(row, "run_id", None) or getattr(row, "workflow_id", None)' in src


def test_initiative_voice_records_spoken_text_in_reply_context():
    import distr.core.initiative.outcome_flow as outcome_flow

    with (
        patch.object(outcome_flow, "own_channel_choice", return_value="voice"),
        patch.object(outcome_flow, "_speak", return_value=True),
        patch.object(outcome_flow, "audit"),
        patch("distr.core.human_engagement.record_remote_reply_context") as rec_mock,
    ):
        res = outcome_flow.notify_owner("DecisionsAI update: Phase 8 finished.", settings={}, kind="own_progress")

    assert res["delivered"] is True
    rec_mock.assert_called_once()
    assert "Phase 8 finished" in rec_mock.call_args.kwargs["outbound_text"]

