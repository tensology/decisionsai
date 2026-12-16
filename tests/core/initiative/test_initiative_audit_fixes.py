"""Regression tests for Initiative audit fixes."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from distr.core.initiative.policy import PolicyDecision, evaluate
from distr.core.initiative.proposed_action import ProposedAction, parse_llm_response
from distr.core.initiative.service import InitiativeService, build_initiative_boundaries
from distr.core.initiative.suggestion_gate import gate


def test_observe_always_skips_even_with_policy_overrides():
    action = ProposedAction(
        action_type="external_comms",
        description="Ping client",
        payload={"risk_level": "critical", "confidence": 0.1},
    )
    decision = evaluate(
        action,
        "observe",
        {"initiative_ask_external_comms": True},
        policy_context={
            "always_require_ask_for": ["external_comms"],
            "minimum_confidence_to_execute": 0.9,
            "minimum_risk_to_require_ask": "low",
        },
    )
    assert decision == PolicyDecision.SKIP


def test_routine_lane_move_cannot_bypass_draft_and_ask(monkeypatch):
    service = InitiativeService.__new__(InitiativeService)
    service._cycle_situational = {}
    service._draft_and_ask = MagicMock()
    service._execute_action = MagicMock()
    service._recommend_oversight_only = MagicMock(return_value=False)

    action = ProposedAction(
        action_type="ticket_lane_move",
        description="Move ticket 42 to In Progress",
        payload={"ticket_ids": [42], "target_lane": "In Progress"},
    )
    settings = {
        "initiative_level": "operate",
        "initiative_allow_ticket_lane_moves": False,
        "initiative_routine_lane_moves_inform_only": True,
    }
    boundaries = build_initiative_boundaries(settings)
    decision = evaluate(action, "operate", boundaries)
    assert decision == PolicyDecision.DRAFT_AND_ASK

    service._dispatch_action(action, settings, decision, boundaries)
    service._execute_action.assert_not_called()
    service._draft_and_ask.assert_called_once()


def test_suggestion_gate_does_not_call_seen_for_low_confidence():
    seen_calls: list[str] = []

    def seen(key: str) -> bool:
        seen_calls.append(key)
        return False

    inbox, interrupts = gate(
        [{"kind": "idea", "text": "Low confidence idea", "confidence": 0.2}],
        interrupt_threshold=0.85,
        budget_remaining=3,
        seen=seen,
        min_speak=0.5,
    )
    assert inbox == []
    assert interrupts == []
    assert seen_calls == []


def test_parse_llm_response_handles_none_and_non_dict_json():
    assert parse_llm_response(None).action_type == "none"
    assert parse_llm_response("").action_type == "none"
    assert parse_llm_response("[]").action_type == "none"
    assert parse_llm_response("null").action_type == "none"
    assert parse_llm_response('"hello"').action_type == "none"


def test_get_status_reports_running_not_degraded_during_normal_cycle():
    service = InitiativeService.__new__(InitiativeService)
    service._consecutive_cycle_failures = 0
    service._cycle_running = True
    service._cycle_count = 1
    service._last_cycle_at = None
    service._last_cycle_error = None
    service._last_cycle_success_at = None
    service._last_cycle_failure_at = None

    st = service.get_status()
    assert st["status"] == "running"
    assert st["running"] is True


def test_remote_notification_failure_falls_back_to_telegram(monkeypatch):
    import queue as queue_mod

    q = queue_mod.Queue()
    service = InitiativeService.__new__(InitiativeService)
    service.event_queue = q
    service.telegram_manager = None
    service.chat_manager = None
    service._cycle_situational = {}
    service._send_remote_notification = MagicMock(return_value=False)
    service._telegram_record_copy = MagicMock()

    fake_decision = SimpleNamespace(
        channel="remote",
        should_send=True,
        route_reason="remote_active",
        suppress_reason="",
        intent="notify",
        format="text",
        final_text="Build finished",
        final_voice_text="",
    )
    monkeypatch.setattr(
        "distr.core.human_engagement.HumanEngagementService.decide",
        lambda self, *args, **kwargs: fake_decision,
    )
    monkeypatch.setattr(
        "distr.core.initiative.notice_dedup.should_post",
        lambda *args, **kwargs: True,
    )

    service._send_telegram_if_allowed(
        "Build finished",
        {"initiative_allow_telegram": True},
        kind="test_notice",
    )

    assert not q.empty()
    event_name, payload = q.get_nowait()
    assert event_name == "send_to_telegram"
    assert "Build finished" in payload["text"]


def test_daily_plan_prompt_passes_settings_and_avoids_double_telegram(monkeypatch):
    from distr.core.initiative import daily_plan_prompt

    monkeypatch.setattr("distr.core.automation_resolver.has_active_daily_plan_automation", lambda: False)
    monkeypatch.setattr("distr.core.engagement_gates.daily_plan_prompt_due", lambda: True)
    monkeypatch.setattr("distr.core.engagement_gates.mark_daily_plan_prompt_sent", lambda: None)

    service = MagicMock()
    service._get_level.return_value = "operate"
    settings = {"initiative_level": "operate", "initiative_allow_telegram": True}

    daily_plan_prompt.maybe_suggest_daily_plan_automation(service, settings)

    service._log_to_chat.assert_called_once()
    assert len(service._log_to_chat.call_args[0]) == 2
    assert service._log_to_chat.call_args[0][1] is settings
    service._send_telegram_if_allowed.assert_not_called()
    service._draft_and_ask.assert_called_once()


def test_ambient_suggestions_skip_observe_mode_and_enforce_daily_budget(monkeypatch):
    from distr.core.initiative.service import helpers

    assess_mock = MagicMock(return_value={"kind": "idea", "text": "Try X", "confidence": 0.9})
    monkeypatch.setattr("distr.core.initiative.situation_log.summarise", lambda: "User editing code")
    monkeypatch.setattr("distr.core.initiative.assessor.assess", assess_mock)
    monkeypatch.setattr("distr.core.initiative.value_monitor._is_quiet_hours", lambda cfg: False)

    # 1. Quiet mode must not even call the assessor
    helpers._maybe_suggest_from_desktop_awareness(
        {"initiative_recommendations": True, "initiative_level": "observe"}
    )
    assess_mock.assert_not_called()

    # 2. Active mode subtracts today's count from budget_remaining
    captured_budget: list[int] = []
    monkeypatch.setattr("distr.core.initiative.suggestion_store.muted_kinds", lambda: [])
    monkeypatch.setattr("distr.core.initiative.suggestion_store.recent_texts", lambda limit=10: [])
    monkeypatch.setattr("distr.core.initiative.suggestion_store.is_muted", lambda kind: False)
    monkeypatch.setattr("distr.core.initiative.suggestion_store.count_since", lambda ts: 6)
    monkeypatch.setattr("distr.core.initiative.suggestion_store.add", lambda **kw: 1)
    monkeypatch.setattr("distr.core.initiative.suggestion_store.prune", lambda: 0)
    monkeypatch.setattr("distr.core.initiative.notice_dedup.should_post", lambda *a, **k: True)
    monkeypatch.setattr("distr.core.initiative.service._deliver_suggestion", lambda *a, **k: "inbox")

    def spy_gate(candidates, *, interrupt_threshold, budget_remaining, seen=None, **kw):
        captured_budget.append(budget_remaining)
        return gate(
            candidates,
            interrupt_threshold=interrupt_threshold,
            budget_remaining=budget_remaining,
            seen=seen,
        )

    monkeypatch.setattr("distr.core.initiative.suggestion_gate.gate", spy_gate)

    helpers._maybe_suggest_from_desktop_awareness(
        {
            "initiative_recommendations": True,
            "initiative_level": "operate",
            "initiative_suggestion_budget_per_day": 6,
        }
    )
    assert captured_budget == [0]
