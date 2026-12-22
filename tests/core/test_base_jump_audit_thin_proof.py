"""Thin proof tests for the Freefall / DeskDive / Opensky 100x audit (Criteria 4, 5, 6, 8)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from distr.core.agent.services.live.actuator import BaseJumpActuator
from distr.core.agent.services.live.diagnostic_log import assemble_run_timeline
from distr.core.agent.services.live.doctor import run_basejump_doctor
from tests.core.test_base_jump_run_mt01_acceptance import (
    _FakeBG,
    _display_1080,
    _frame,
    _mailshot_inbox_ax,
    _mailshot_thread_ax,
    _patch_window_control,
)


def test_doctor_json_wire_contract_and_single_watcher_guard() -> None:
    """Criteria 6 & 7/8: DeskDive-style doctor --json wire format enforces single-watcher invariant."""
    ok_rep = run_basejump_doctor(
        active_event_taps=1,
        active_screen_watchers=1,
        accessibility_probe=lambda: (True, "granted", ""),
        screen_recording_probe=lambda: (True, "granted", ""),
        ane_probe=lambda: (True, "ready", ""),
    )
    assert ok_rep["status"] == "ok"
    assert ok_rep["next_steps"] == []
    names = {c["name"]: c for c in ok_rep["checks"]}
    assert names["single_event_tap"]["ok"] is True
    assert names["single_screen_watcher"]["ok"] is True

    # Two watchers colliding MUST fail readiness with actionable fix
    bad_rep = run_basejump_doctor(
        active_event_taps=2,
        active_screen_watchers=2,
        accessibility_probe=lambda: (True, "granted", ""),
        screen_recording_probe=lambda: (True, "granted", ""),
        ane_probe=lambda: (False, "not built", ""),
    )
    assert bad_rep["status"] == "issues"
    bad_names = {c["name"]: c for c in bad_rep["checks"]}
    assert bad_names["single_event_tap"]["ok"] is False
    assert bad_names["single_screen_watcher"]["ok"] is False
    assert len(bad_rep["next_steps"]) == 2


@pytest.mark.asyncio
async def test_thin_proof_recorded_in_events_and_timeline_export_with_measured_improvement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criteria 4, 5, 6, 8: Adapted AX-row + doctor telemetry improves image tokens/vision calls and exports to timeline."""
    _patch_window_control(monkeypatch, owner="Brave Browser")
    ui = {"view": "thread"}
    vision_calls = {"n": 0}

    def _on_click(x: int, y: int, _act: str) -> None:
        if x < 260 and 290 <= y <= 345:
            ui["view"] = "inbox"
        elif x >= 260 and 265 <= y <= 335:
            ui["view"] = "thread"

    def _vision_check(_img: Any, _prompt: str) -> str:
        vision_calls["n"] += 1
        return json.dumps({"answer": "yes", "detail": "Sender: demoowner <demoowner@gmail.com>"})

    actuator = BaseJumpActuator(
        displays=(_display_1080(),),
        background_input=_FakeBG(on_click=_on_click),
        ax_collector=lambda _d: _mailshot_inbox_ax() if ui["view"] == "inbox" else _mailshot_thread_ax(),
        vision_caller=_vision_check,
        frame_capturer=lambda: {"pil_image": _frame(ui["view"])},
        foreground_inspector=lambda: {
            "frontmost_owner": "Brave Browser",
            "window_title": "Mailshot",
            "pid": 4242,
            "modal_surface": "",
        },
        diagnostic_root_dir=tmp_path,
        auto_start_keyboard_monitor=False,
    )
    actuator.warm()

    # Ask 2: Return to inbox (AX tree, 0 vision calls, 0 image tokens)
    r2 = await actuator.act(
        run_id="audit-proof-ask2",
        goal={"verb": "click", "target": "Inbox link", "success_condition": "Returned to the inbox list"},
        step={"verb": "click", "target_query": "Inbox link"},
    )
    assert r2["ok"] is True and r2["status"] == "acted_verified"
    assert r2["targeting_source"] == "tree"
    assert r2["telemetry"]["actuator_vision_tokens_in"] == 0

    # Ask 3: Open top email (AX tree, 0 vision calls, 0 image tokens, verified by post-state AX thread view)
    r3 = await actuator.act(
        run_id="audit-proof-ask3",
        goal={"verb": "click", "target": "top email in the inbox", "success_condition": "The top email thread view is opened"},
        step={"verb": "click", "target_query": "top email in the inbox"},
    )
    assert r3["ok"] is True and r3["status"] == "acted_verified"
    assert r3["targeting_source"] == "tree"
    assert r3["telemetry"]["actuator_vision_tokens_in"] == 0
    assert r3["telemetry"]["actuator_verifier_tokens_in"] == 0
    assert "thread view verified" in r3["post_state"]["detail"].lower()

    # Ask 4: Vision read cross-checked against AX sender label (only 1 vision call across Asks 2-4 vs 3+ in run-mt-01)
    r4 = await actuator.act(
        run_id="audit-proof-ask4",
        goal={"verb": "check", "target": "sender of opened email", "success_condition": "Sender identified"},
        step={"verb": "check", "question": "Who is the sender of the currently opened email?"},
    )
    assert r4["ok"] is True and r4["status"] == "acted_verified"
    assert vision_calls["n"] == 1  # Baseline run-mt-01 required >=3 vision calls (grounder + verifier + sender check)

    # Criterion 8: Doctor report + phase timings appear in both events.jsonl AND assemble_run_timeline export
    run_dir = Path(r3["evidence"]["run_dir"])
    raw_events = [json.loads(line) for line in Path(r3["evidence"]["events_path"]).read_text().splitlines()]
    assert any(ev.get("event") == "doctor_report" for ev in raw_events)

    timeline = assemble_run_timeline(run_dir, embed_frames=False)
    assert isinstance(timeline.get("doctor_report"), dict)
    assert timeline["doctor_report"]["status"] in ("ok", "issues")
    chk_map = {c["name"]: c for c in timeline["doctor_report"]["checks"]}
    assert chk_map["single_event_tap"]["ok"] is True
    assert chk_map["single_screen_watcher"]["ok"] is True
    assert len(timeline["timeline"]) == 1
    assert "phase_timings_ms" in timeline["timeline"][0]["action_log"]["timing"]


@pytest.mark.asyncio
async def test_scene_revision_and_refused_turn_tracker_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify DeskDive-style scene_revision/frame_reused and Freefall RefusedTurnTracker halt after 3 refusals."""
    _patch_window_control(monkeypatch, owner="Brave Browser")
    actuator = BaseJumpActuator(
        displays=(_display_1080(),),
        background_input=_FakeBG(),
        ax_collector=lambda _d: [],
        vision_caller=lambda _img, _prompt: '{"candidates": []}',
        frame_capturer=lambda: {"pil_image": _frame("inbox")},
        foreground_inspector=lambda: {
            "frontmost_owner": "Brave Browser",
            "window_title": "Mailshot",
            "pid": 4242,
            "modal_surface": "",
        },
        diagnostic_root_dir=tmp_path / "refused_limit",
        auto_start_keyboard_monitor=False,
    )
    actuator.warm()

    results = []
    for _ in range(3):
        results.append(
            await actuator.act(
                run_id="refused-3-run",
                goal={"verb": "click", "target": "Missing Button", "success_condition": "Clicked"},
                step={"verb": "click", "target_query": "Missing Button"},
            )
        )
    # Step 1 sets scene_revision=1 (frame_reused=False); Step 2 & 3 see identical frame (frame_reused=True, revision stays 1)
    assert results[0]["post_state"]["scene_revision"] == 1
    assert results[0]["post_state"]["frame_reused"] is False
    assert results[1]["post_state"]["scene_revision"] == 1
    assert results[1]["post_state"]["frame_reused"] is True
    assert "refused_turn_limit" not in results[0]
    assert "refused_turn_limit" not in results[1]
    assert results[2]["refused_turn_limit"]["stopped"] is True
    assert results[2]["refused_turn_limit"]["consecutive_refused_turns"] == 3

