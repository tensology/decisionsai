"""Tests for Basejump Flight Plan lifecycle, unified Esc-twice & voice stop, watchers, and batched actuation."""

from __future__ import annotations

import json
from pathlib import Path
import time

import pytest

from distr.core.agent.services.live.actuator import BaseJumpActuator
from distr.core.agent.services.live.flight_plan import (
    FlightPlanManager,
    FlightPlanSpec,
    FlightRuleSpec,
    FlightWatcherSpec,
)
from distr.core.agent.services.live.watchers import (
    IdleWatcher,
    TranscriptTailWatcher,
    classify_transcript_line,
)
from distr.core.agent.services.s2s.gemini_live_duplex import parse_wire_event
from distr.core.agent.services.s2s.realtime_live import parse_realtime_wire_event
from distr.core.agent.tools.input.base_jump_act import BaseJumpActTool
from distr.core.agent.tools.input.base_jump_flight import BaseJumpFlightTool
from distr.core.execution_router import route_request
from distr.core.safety.acting_lease import desktop_acting_lease
from distr.core.safety.stop_intent import is_stop_phrase, match_stop_intent
from distr.gui.copilot_overlay import CopilotAnnotationState


class _StubActuator(BaseJumpActuator):
    """Minimal headless actuator stub for deterministic batch & interrupt tests."""

    def __init__(self, *, interrupt_on_step: int | None = None) -> None:
        super().__init__(
            displays=(),
            auto_start_keyboard_monitor=False,
            annotation_state=CopilotAnnotationState(),
            tool_executor=lambda name, args: {"ok": True},
        )
        self.calls: list[dict] = []
        self._interrupt_on_step = interrupt_on_step

    async def act(
        self,
        *,
        step,
        run_id: str = "",
        goal=None,
        verify_condition: str = "",
        request_frame: bool = False,
    ) -> dict:
        idx = len(self.calls)
        self.calls.append(dict(step))
        if self._interrupt_on_step is not None and idx == self._interrupt_on_step:
            self.interrupt(reason="double_escape")
            return {"ok": False, "status": "interrupted_by_user", "interrupt_reason": "double_escape"}
        return {"ok": True, "status": "verified", "step_index": idx, "verb": step.get("verb")}


def test_stop_intent_matcher_handles_natural_phrases_without_false_positives():
    for phrase in (
        "stop",
        "Stop doing what you're doing!",
        "Hey Decisions, stop doing what you are doing right now",
        "stop watching",
        "cancel the flight plan",
        "stand down",
        "abort mission",
        "please stop everything",
    ):
        intent = match_stop_intent(phrase)
        assert intent is not None and intent.kind == "stop", f"Expected stop for {phrase!r}, got {intent}"
        assert is_stop_phrase(phrase) is True

    assert match_stop_intent("pause the flight plan").kind == "pause"
    assert match_stop_intent("carry on").kind == "resume"
    assert match_stop_intent("what are you watching?").kind == "status"

    # Negative cases must NOT false-trigger
    for safe_phrase in (
        "don't stop the server",
        "never stop watching logs",
        "stop by the office and check the invoices",
        "open Safari and go to github.com",
    ):
        assert match_stop_intent(safe_phrase) is None, f"False positive on {safe_phrase!r}"


def test_live_wire_parsers_emit_stop_command_on_natural_phrases():
    gem_events = parse_wire_event(
        {"type": "output.transcript.stop", "source": "user", "text": "Stop doing what you're doing!"}
    )
    assert any(e.kind == "stop_command" for e in gem_events)

    rt_events = parse_realtime_wire_event(
        {
            "type": "conversation.item.input_audio_transcription.completed",
            "transcript": "Hey Decisions, stop watching please",
        }
    )
    assert any(e.kind == "stop_command" for e in rt_events)


def test_execution_router_intercepts_flight_lifecycle_before_llm():
    d_active = route_request("stop doing what you're doing", active_flight_plan=True)
    assert d_active.tier == "instant"
    assert d_active.reason == "instant_flight_stop"
    assert d_active.lifecycle_intent is not None
    assert d_active.lifecycle_intent.kind == "stop"

    # When no Flight Plan is active, router does not intercept as flight stop
    d_inactive = route_request("stop doing what you're doing", active_flight_plan=False)
    assert d_inactive.reason != "instant_flight_stop"


def test_double_escape_and_voice_stop_teardown_flight_plan_and_lease(tmp_path: Path):
    desktop_acting_lease.force_release(reason="test_setup")
    desktop_acting_lease.acquire("flight-agent", task_label="Watch Codex")

    log_file = tmp_path / "transcript.jsonl"
    log_file.write_text("", encoding="utf-8")

    actuator = _StubActuator()
    actuator.annotation_state.show_target_preview(100, 100, label="Approve")
    mgr = FlightPlanManager()

    spec = FlightPlanSpec(
        plan_id="flight-codex-1",
        title="Watch Codex threads",
        goal={"verb": "collaborate", "target": "Codex", "success_condition": "Threads supervised"},
        watchers=[FlightWatcherSpec(kind="transcript_tail", source_id="codex", paths=[str(log_file)], poll_interval_s=0.05)],
    )
    started = mgr.start_plan(spec, actuator=actuator)
    assert started["ok"] is True
    assert mgr.has_active_plan() is True
    assert started["plan"]["active_watchers"] == 1

    # Esc twice on the actuator cascades directly into FlightPlanManager.stop_all()
    outcome, _deliver = actuator.trigger_double_escape(t=100.0)
    assert outcome == "double_escape"
    assert mgr.has_active_plan() is False
    st = mgr.status("flight-codex-1")["plan"]
    assert st["state"] == "stopped"
    assert st["stop_reason"] == "double_escape"
    assert st["active_watchers"] == 0
    assert desktop_acting_lease.current_holder() is None
    assert actuator.annotation_state.active() == []

    # Start a second plan and stop it via natural voice/text phrase
    spec2 = FlightPlanSpec(
        plan_id="flight-codex-2",
        title="Watch Antigravity threads",
        goal={"verb": "collaborate", "target": "Antigravity", "success_condition": "Threads supervised"},
    )
    mgr.start_plan(spec2, actuator=actuator)
    assert mgr.has_active_plan() is True

    paused = mgr.handle_lifecycle_text("pause the flight plan")
    assert paused is not None and paused["action"] == "paused"
    assert mgr.status("flight-codex-2")["plan"]["state"] == "paused"

    resumed = mgr.handle_lifecycle_text("carry on")
    assert resumed is not None and resumed["action"] == "resumed"
    assert mgr.status("flight-codex-2")["plan"]["state"] == "running"

    stopped = mgr.handle_lifecycle_text("stop doing what you're doing")
    assert stopped is not None and stopped["plans_stopped"] == 1
    assert mgr.has_active_plan() is False
    assert mgr.status("flight-codex-2")["plan"]["state"] == "stopped"


def test_act_batch_executes_chain_and_aborts_mid_batch_on_interrupt():
    act_ok = _StubActuator()
    res = act_ok.act_batch_sync(
        run_id="batch-1",
        goal={"verb": "click", "target": "Chain", "success_condition": "Done"},
        steps=[
            {"verb": "focus_window", "target_query": "Codex"},
            {"verb": "click", "target_query": "Approve"},
            {"verb": "wait", "ms": 50},
        ],
    )
    assert res["ok"] is True
    assert res["steps_executed"] == 3
    assert len(act_ok.calls) == 3

    # Interrupt on step index 1 -> step index 2 must never run
    act_int = _StubActuator(interrupt_on_step=1)
    res_int = act_int.act_batch_sync(
        run_id="batch-2",
        goal={"verb": "click", "target": "Chain", "success_condition": "Done"},
        steps=[
            {"verb": "focus_window", "target_query": "Codex"},
            {"verb": "click", "target_query": "Approve"},
            {"verb": "click", "target_query": "Next Thread"},
        ],
    )
    assert res_int["ok"] is False
    assert res_int["status"] == "interrupted_by_user"
    assert res_int["steps_executed"] == 2
    assert len(act_int.calls) == 2


def test_transcript_tail_watcher_triggers_flight_rule_and_escalation(tmp_path: Path):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text('{"type": "init", "text": "started"}\n', encoding="utf-8")

    assert classify_transcript_line('{"type": "permission_request", "text": "Approve pytest?"}') == "approval_needed"
    assert classify_transcript_line("Traceback (most recent call last):") == "error"
    assert classify_transcript_line("100% Done. All tests passed.") == "turn_complete"

    escalated: list[tuple[str, str]] = []
    actuator = _StubActuator()
    mgr = FlightPlanManager()
    watcher = TranscriptTailWatcher("antigravity", [transcript], poll_interval_s=0.05, from_end=True)

    spec = FlightPlanSpec(
        plan_id="flight-watch-1",
        title="Watch Antigravity",
        goal={"verb": "collaborate", "target": "Antigravity", "success_condition": "Complete"},
        autonomy_level="L2_copilot",
        rules=[
            FlightRuleSpec(
                rule_id="on-turn-complete",
                on_event="transcript_delta",
                signal_match="turn_complete",
                steps=[{"verb": "check", "target_query": "Next Thread"}],
                escalate=True,
            )
        ],
    )
    mgr.start_plan(
        spec,
        actuator=actuator,
        watchers=[watcher],
        on_escalate=lambda pid, ev, rule: escalated.append((pid, rule.rule_id)),
    )

    try:
        with transcript.open("a", encoding="utf-8") as fh:
            fh.write('{"type": "turn_end", "text": "100% Done."}\n')
        deadline = time.monotonic() + 2.0
        while not escalated and time.monotonic() < deadline:
            time.sleep(0.03)
        assert escalated == [("flight-watch-1", "on-turn-complete")]
        assert len(actuator.calls) == 1
        st = mgr.status("flight-watch-1")["plan"]
        assert st["events_seen"] >= 1
        assert st["rules_fired"] == 1
    finally:
        mgr.stop_all(reason="test_cleanup")


def test_tools_batch_and_flight_lifecycle_inprocess():
    actuator = _StubActuator()
    act_tool = BaseJumpActTool(actuator=actuator)
    batch_out = json.loads(
        act_tool._run(
            run_id="tool-batch-1",
            goal={"verb": "click", "target": "Test", "success_condition": "OK"},
            steps=[{"verb": "find", "target_query": "Save"}, {"verb": "click", "target_query": "Save"}],
        )
    )
    assert batch_out["ok"] is True
    assert batch_out["steps_executed"] == 2

    flight_tool = BaseJumpFlightTool(actuator=actuator)
    started = json.loads(
        flight_tool._run(
            action="start",
            plan_id="tool-flight-1",
            title="Supervise Codex",
            autonomy_level="L2_copilot",
        )
    )
    assert started["ok"] is True
    assert started["plan"]["state"] == "running"

    stopped = json.loads(flight_tool._run(action="stop", plan_id="tool-flight-1", reason="user_done"))
    assert stopped["ok"] is True
    assert stopped["plan"]["state"] == "stopped"
