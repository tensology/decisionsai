"""Wave 4 verification: Python/Go AX parity, Background #N streaming execution, BusyScreenFilter, FrameGuard privacy, and 6-clock trace telemetry."""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path

from PIL import Image, ImageDraw
import pytest

from distr.core.action_clock import ActionTiming, SessionClock
from distr.core.agent_trace import load_agent_traces, record_agent_trace
from distr.core.ax_elements import (
    StaleTargetError,
    build_element_table,
    clean_ax_text,
    verify_target_not_stale,
)
from distr.core.capture import (
    BusyScreenFilter,
    ChangeGate,
    FrameGuard,
    encode_jpeg,
    lit_outside_rects,
    mask_frame_to_rects,
)
from distr.core.turn_runtime.stream_guard import StreamDelta
from distr.core.workflow.step_executor import StepExecutorMixin

PARITY_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "ax_safety_parity.json"


class _Wave4Harness(StepExecutorMixin):
    pass


def test_python_matches_shared_go_ax_safety_parity_fixture():
    fx = json.loads(PARITY_FIXTURE.read_text(encoding="utf-8"))

    for tc in fx["text_cleaning"]:
        assert clean_ax_text(tc["raw"]) == tc["cleaned"]

    ordering = fx["table_ordering"]
    fw, fh = ordering["frame"]
    table = build_element_table(ordering["elements"], width=fw, height=fh, table_id="tbl_parity_1")
    names = [el.get("name") for el in table.elements.values()]
    assert names == ordering["expected_order_names"]

    for el in table.elements.values():
        if el.get("name") == "Password":
            assert "value" not in el

    lines = table.prompt_lines(space="norm1000")
    assert lines[0].startswith('#1 menuitem "Export PDF" (in open menu) @')
    assert '(in open dialog)' in lines[1]

    for sc in fx["stale_checks"]:
        if sc["expect_stale"]:
            with pytest.raises(StaleTargetError):
                verify_target_not_stale(sc["cached"], sc["live"], tolerance_px=sc["tolerance_px"])
        else:
            verify_target_not_stale(sc["cached"], sc["live"], tolerance_px=sc["tolerance_px"])


def test_private_window_masking_and_fail_closed_frame_guard(monkeypatch: pytest.MonkeyPatch):
    # Full desktop with bright background leak outside target app window [100, 80, 300, 220]
    desktop = Image.new("RGB", (800, 600), (240, 240, 250))
    draw = ImageDraw.Draw(desktop)
    draw.rectangle((100, 80, 400, 300), fill=(30, 140, 220))
    unmasked_jpeg = encode_jpeg(desktop)

    target_rects = [[100, 80, 300, 220]]
    assert lit_outside_rects(unmasked_jpeg, target_rects) > 0.50

    # Unmasked frame trips FrameGuard fail-closed
    guard = FrameGuard(target_rects, size=(800, 600))
    assert guard.check_jpeg(unmasked_jpeg) is False
    assert guard.tripped is not None

    # Masked frame passes FrameGuard with ~0% leak outside target rects
    masked_img = mask_frame_to_rects(desktop, target_rects)
    masked_jpeg = encode_jpeg(masked_img)
    assert lit_outside_rects(masked_jpeg, target_rects) == 0.0
    clean_guard = FrameGuard(target_rects, size=(800, 600))
    assert clean_guard.check_jpeg(masked_jpeg) is True
    assert clean_guard.passed == 1

    # Verify _cu_capture_screenshot applies private_window_rects masking end-to-end
    png_buf = io.BytesIO()
    desktop.save(png_buf, format="PNG")
    raw_b64 = base64.b64encode(png_buf.getvalue()).decode("ascii")
    monkeypatch.setattr(
        "distr.core.agent.tools.input.sidecar_http.call_sidecar_tool",
        lambda _tool, _params, timeout=15: {"data": raw_b64},
    )
    harness = _Wave4Harness()
    out_b64 = harness._cu_capture_screenshot(max_width=800, private_window_rects=target_rects)
    assert out_b64 is not None
    assert lit_outside_rects(base64.b64decode(out_b64), target_rects) <= 0.005


def test_busy_screen_filter_suppresses_repeating_banner_but_forwards_new_modal():
    cg = ChangeGate(threshold=1.5, heartbeat_s=2.0)
    bf = BusyScreenFilter()
    ax_hash = "hash_steady_1"

    base = Image.new("RGB", (640, 400), (13, 22, 66))
    keep0, changed0, _ = cg.check(base, now_t=0.0)
    assert keep0 is True and changed0 is True

    # Identical frame within heartbeat is dropped by ChangeGate
    keep_same, changed_same, _ = cg.check(base, now_t=0.5)
    assert keep_same is False and changed_same is False

    # 8 frames of an animated ad banner in top-right (480..620, 10..60) with unchanged AX hash
    sent_flags: list[bool] = []
    for step in range(8):
        frame = base.copy()
        ImageDraw.Draw(frame).rectangle((480, 10, 620, 60), fill=(250, (step * 55) % 255, 30))
        sent_flags.append(bf.should_send_to_model(frame, ax_hash=ax_hash))

    # First frame + initial banner onset forwarded; repeating banner mutations suppressed!
    assert sum(sent_flags) <= 2
    assert bf.suppressed_frames >= 6

    # Now a modal opens in the center (180..440, 120..280) -> immediately forwarded!
    modal_frame = base.copy()
    ImageDraw.Draw(modal_frame).rectangle((180, 120, 440, 280), fill=(235, 235, 245))
    assert bf.should_send_to_model(modal_frame, ax_hash=ax_hash) is True


def test_streaming_computer_use_background_dispatch_and_6_clock_trace(tmp_path: Path):
    table = build_element_table(
        [
            {"role": "AXSearchField", "label": "Search", "x": 200, "y": 60, "w": 300, "h": 30, "enabled": True},
            {"role": "AXButton", "label": "Apply", "x": 520, "y": 60, "w": 80, "h": 30, "enabled": True},
            {"role": "AXButton", "label": "Se\u200bnd Email", "x": 620, "y": 60, "w": 100, "h": 30, "enabled": True},
        ],
        width=1280,
        height=800,
        table_id="tbl_99_1",
    )
    harness = _Wave4Harness()
    sidecar_calls: list[tuple[str, dict]] = []
    previews: list[tuple[int, int, str]] = []

    res = harness.execute_streamed_computer_use_plan(
        [
            StreamDelta("press #1\n", offset=0, attempt=0),
            StreamDelta("press #1\n", offset=0, attempt=0),  # duplicate chunk ignored by StreamGuard!
            StreamDelta('type #1 "hello"\npress #2\n', offset=9, attempt=0),
        ],
        mode="background",
        element_table=table,
        target_pid=99,
        on_target_preview=lambda x, y, raw: previews.append((x, y, raw)),
        sidecar_caller=lambda tool, params, timeout=10: sidecar_calls.append((tool, params)) or {"ok": True},
    )

    assert res["passed"] is True
    assert len(sidecar_calls) == 3
    assert sidecar_calls[0] == ("act_element_background", {"op": "press", "n": 1, "table_id": "tbl_99_1", "pid": 99})
    assert sidecar_calls[1] == (
        "act_element_background",
        {"op": "type", "n": 1, "table_id": "tbl_99_1", "pid": 99, "text": "hello"},
    )
    assert len(previews) == 3
    assert len(res["action_timings"]) == 3

    # Spoofed zero-width Send button (#3) halts for confirmation before sidecar receives it
    sidecar_calls.clear()
    blocked = harness.execute_streamed_computer_use_plan(
        ["press #3\n"],
        mode="background",
        element_table=table,
        target_pid=99,
        sidecar_caller=lambda tool, params, timeout=10: sidecar_calls.append((tool, params)) or {"ok": True},
    )
    assert blocked["passed"] is False
    assert "Confirmation required" in blocked["output"]
    assert sidecar_calls == []

    # 6-clock timings persist cleanly in agent_trace JSONL
    clock = SessionClock()
    at = ActionTiming(turn=1, index=1, command="press #1", frame_t=0.0, request_t=0.01, headers_t=0.05, line_start_t=0.12, line_done_t=0.13, dispatched_t=0.14)
    assert "obs=10" in at.format_compact()
    _ = clock.now()
    rec = record_agent_trace(
        project_folder=tmp_path,
        harness="decisions",
        model="local",
        prompt="search",
        success=True,
        action_timings=res["action_timings"],
    )
    assert rec is not None
    loaded = load_agent_traces(tmp_path)
    assert len(loaded) == 1 and len(loaded[0]["action_timings"]) == 3
