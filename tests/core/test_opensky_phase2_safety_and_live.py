"""Offline unit tests for Opensky Phase 2: Window-Only pin, monotonic cost lexicon, Gemini Live wire."""

from __future__ import annotations

import pytest

from distr.core.agent.services.s2s.gemini_live_duplex import (
    build_create_payload,
    format_partial_plan_tail,
)
from distr.core.decide.local import classify_action_cost, has_risky_text
from distr.core.safety.acting_lease import DesktopActingLease
from distr.core.safety.commands import Command
from distr.core.safety.computer_gate import SafetyGate
from distr.core.safety.window_only_pin import (
    WindowOnlyError,
    WindowOnlyGuard,
    scoped_grapheme_chunks,
    validate_scoped_batch,
)


def _win_snap(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "pid": 4242,
        "window_id": "98765",
        "token": "tok-abc",
        "frame": {"x": 100, "y": 50, "width": 1200, "height": 800},
        "display_id": "disp-1",
        "scale_factor": 2.0,
        "rotation": 0,
    }
    base.update(overrides)
    return base


def test_window_only_pin_verifies_exact_identity_and_geometry() -> None:
    guard = WindowOnlyGuard()
    pin = guard.select(_win_snap(), expected_token="tok-abc")
    assert pin.pid == 4242 and pin.window_id == "98765"

    # Exact match passes
    assert guard.verify(_win_snap()) == pin

    # Moving window, switching pid, or changing token fails closed
    with pytest.raises(WindowOnlyError):
        guard.verify(_win_snap(frame={"x": 101, "y": 50, "width": 1200, "height": 800}))
    with pytest.raises(WindowOnlyError):
        guard.verify(_win_snap(pid=9999))
    with pytest.raises(WindowOnlyError):
        guard.verify(_win_snap(token="other-tok"))

    # LeaseHolder stores optional window_pin cleanly
    lease = DesktopActingLease()
    holder = lease.acquire("base_jump_live", task_label="pinned", window_pin=pin)
    assert holder.window_pin == pin
    lease.release(holder.token)


def test_window_only_grapheme_chunks_and_scoped_batch() -> None:
    chunks = list(scoped_grapheme_chunks("a" * 45, max_utf16_units=20))
    assert chunks == ["a" * 20, "a" * 20, "a" * 5]

    # Safe scoped batch passes
    validate_scoped_batch(
        [
            {"verb": "click", "target": "Save"},
            {"verb": "type", "text": "hello world"},
            {"verb": "press", "keys": "tab"},
            {"verb": "wait", "ms": 100},
        ]
    )

    # Control chars in typing or global shortcuts blocked
    with pytest.raises(WindowOnlyError):
        validate_scoped_batch([{"verb": "type", "text": "line1\nline2"}])
    with pytest.raises(WindowOnlyError):
        validate_scoped_batch([{"verb": "press", "keys": "cmd+q"}])


def test_multilingual_cost_lexicon_and_priority() -> None:
    assert classify_action_cost("Kostenpflichtig bestellen") == "pay"
    assert classify_action_cost("Оплатить заказ") == "pay"
    assert classify_action_cost("Verwijderen") == "delete"
    assert classify_action_cost("Verzenden") == "send"
    assert has_risky_text("Zapłać teraz") is True
    assert has_risky_text("Open Settings") is False
    # Priority: pay outranks send when both appear
    assert classify_action_cost("Submit payment and send receipt") == "pay"


@pytest.mark.asyncio
async def test_safety_gate_monotonic_risk_floor() -> None:
    gate = SafetyGate(mode="foreground", confirmations=True, fast_path=False)
    cmd = Command(verb="click", args={"x": 100, "y": 200}, raw="click 100 200")

    # 1. Neutral button + model declares `pay` -> MUST escalate to confirm
    v_declared = await gate.evaluate(
        cmd,
        target_element={"role": "AXButton", "label": "Continue"},
        declared_effect="pay",
    )
    assert v_declared.decision == "confirm"
    assert "declared_effect:pay" in v_declared.reason

    # 2. Local risky button (`Betalen`) + model claims `none` -> MUST STILL confirm (monotonic)
    v_local = await gate.evaluate(
        cmd,
        target_element={"role": "AXButton", "label": "Betalen"},
        declared_effect="none",
    )
    assert v_local.decision == "confirm"


def test_gemini_live_media_resolution_and_partial_plan_tail() -> None:
    payload = build_create_payload(
        model="gemini-live-duplex-1",
        media_resolution="MEDIA_RESOLUTION_HIGH",
    )
    assert payload["generation_config"]["media_resolution"] == "MEDIA_RESOLUTION_HIGH"

    tail = format_partial_plan_tail(
        executed_steps=["click Preview"],
        remaining_steps=["click Next", "click Save Draft"],
        pause_reason="waiting_for_fresh_screen",
    )
    assert tail["partial_execution"] is True
    assert tail["executed_count"] == 1
    assert tail["remaining_steps"] == ["click Next", "click Save Draft"]
    assert "still pending" in tail["note"]
