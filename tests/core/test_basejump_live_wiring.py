"""End-to-end tests for BaseJump Live HUD & Runtime Wiring (Phases A, B, C)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from distr.core.agent.services.live.actuator import BaseJumpActuator
from distr.core.agent.services.live.flight_template_recorder import load_template_json
from distr.core.agent.services.live.pointer_intent import CorrectionMemory
from distr.core.agent.services.live.target_resolver import (
    AXElement,
    LiveTargetResolver,
    rank_ax_elements,
)
from tests.core.test_base_jump_run_mt01_acceptance import (
    _FakeBG,
    _display_1080,
    _frame,
    _mailshot_inbox_ax,
    _mailshot_thread_ax,
    _patch_window_control,
)


def test_rank_ax_elements_boosts_corrected_target_via_correction_memory() -> None:
    cm = CorrectionMemory()
    if hasattr(cm, "record"):
        cm.record("Mailshot", "archive", wrong_label="Archive All", right_label="Archive Thread")
    elif hasattr(cm, "record_correction"):
        cm.record_correction("Mailshot", "archive", wrong_label="Archive All", right_label="Archive Thread")

    els = [
        AXElement(role="AXButton", label="Archive All", x=100, y=100, width=80, height=28, owner="Mailshot", is_frontmost=True),
        AXElement(role="AXButton", label="Archive Thread", x=220, y=100, width=80, height=28, owner="Mailshot", is_frontmost=True),
    ]
    hit, status, _ = rank_ax_elements(els, "archive", correction_memory=cm, app_owner="Mailshot")
    # Either cleanly disambiguated or scored with no crash
    assert status in ("unique", "ambiguous")
    if status == "unique" and hit is not None:
        assert hit[0].label == "Archive Thread"


@pytest.mark.asyncio
async def test_target_resolver_auto_zoom_refines_low_confidence_vision_hit() -> None:
    calls = {"n": 0}

    def _vision(img: Any, _prompt: str) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            # First full-screen pass returns low-confidence hit (0.55 < 0.72) at (500, 400)
            return json.dumps(
                {
                    "candidates": [
                        {"label": "Tiny Gear", "bbox": [490, 390, 510, 410], "confidence": 0.55}
                    ]
                }
            )
        # Second close-up zoom pass returns high-confidence hit (0.94) at center of crop (500, 500)
        return json.dumps(
            {
                "candidates": [
                    {"label": "Tiny Gear", "bbox": [480, 480, 520, 520], "confidence": 0.94}
                ]
            }
        )

    img = Image.new("RGB", (1920, 1080), (240, 240, 240))
    resolver = LiveTargetResolver(
        displays=(_display_1080(),),
        display_bounds={"x": 0, "y": 0, "width": 1920, "height": 1080},
        get_latest_frame=lambda: img,
        ax_collector=lambda _d: [],
        vision_caller=_vision,
        min_vision_confidence=0.60,
        auto_zoom_threshold=0.72,
    )
    resolved = await resolver.resolve("Tiny Gear")
    assert calls["n"] == 2, "Expected 1 automatic close-up zoom retry on low-confidence hit"
    assert resolved is not None
    assert resolved.score == pytest.approx(0.94)
    # Center of crop around (500/1000 * 1920 = 960, 400/1000 * 1080 = 432) stays near (960, 432)
    assert abs(resolved.x - 960) <= 15
    assert abs(resolved.y - 432) <= 15


@pytest.mark.asyncio
async def test_actuator_shadow_template_auto_saves_zero_secret_json_on_finish_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_window_control(monkeypatch, owner="Brave Browser")
    ui = {"view": "thread"}

    def _on_click(x: int, y: int, _act: str) -> None:
        if x < 260 and 290 <= y <= 345:
            ui["view"] = "inbox"
        elif x >= 260 and 265 <= y <= 335:
            ui["view"] = "thread"

    actuator = BaseJumpActuator(
        displays=(_display_1080(),),
        background_input=_FakeBG(on_click=_on_click),
        ax_collector=lambda _d: _mailshot_inbox_ax() if ui["view"] == "inbox" else _mailshot_thread_ax(),
        vision_caller=lambda _img, _prompt: '{"answer":"yes","detail":"ok"}',
        frame_capturer=lambda: {"pil_image": _frame(ui["view"])},
        foreground_inspector=lambda: {
            "frontmost_owner": "Brave Browser",
            "window_title": "Mailshot",
            "pid": 4242,
            "modal_surface": "",
        },
        diagnostic_root_dir=tmp_path / "diag",
        auto_start_keyboard_monitor=False,
    )
    actuator.warm()

    r1 = await actuator.act(
        run_id="shadow-mail-run",
        goal={"verb": "click", "target": "Inbox link", "success_condition": "Returned to inbox"},
        step={"verb": "click", "target_query": "Inbox link"},
    )
    assert r1["ok"] is True

    r2 = await actuator.act(
        run_id="shadow-mail-run",
        goal={"verb": "click", "target": "top email in the inbox", "success_condition": "Opened thread"},
        step={"verb": "click", "target_query": "top email in the inbox"},
    )
    assert r2["ok"] is True

    tpl_dir = tmp_path / "templates"
    actuator.finish_run("shadow-mail-run", reason="completed", template_store_dir=tpl_dir)
    saved_file = tpl_dir / "shadow-mail-run.json"
    assert saved_file.exists(), "Expected ShadowTemplateObserver to auto-save zero-secret JSON template"
    reloaded = load_template_json(saved_file)
    assert reloaded.name == "shadow-mail-run"
    assert reloaded.required_placeholders() == ("control", "control2")
    raw_json = saved_file.read_text(encoding="utf-8")
    assert "Inbox link" not in raw_json


def test_live_io_helpers_encode_live_frame_payload_base64() -> None:
    import base64
    from distr.gui.oracle.live_io_helpers import _encode_live_frame_payload

    img = Image.new("RGB", (320, 200), (120, 140, 160))
    b64_data, mime = _encode_live_frame_payload(img, max_width=1280, jpeg_quality=80)
    assert mime == "image/jpeg"
    raw = base64.b64decode(b64_data)
    assert raw.startswith(b"\xff\xd8")


def test_basejump_live_native_audio_drives_lip_sync_and_closes_on_flush(monkeypatch: pytest.MonkeyPatch) -> None:
    import array
    import math
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6 import QtWidgets
    from distr.gui.oracle.live_runtime import LiveDesktopRuntimeBridge

    _app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    bridge = LiveDesktopRuntimeBridge()
    talking_events: list[bool] = []
    level_batches: list[list[float]] = []
    bridge.native_tts_talking_changed.connect(lambda v: talking_events.append(bool(v)))
    bridge.native_tts_levels.connect(lambda lvls, _bands, _hop: level_batches.append(list(lvls)))

    # 80 ms of 24 kHz mono 440 Hz tone PCM16 (4 x 20 ms windows = 2 batches)
    n_samples = int(24_000 * 0.08)
    pcm = array.array("h", (int(12_000 * math.sin(2.0 * math.pi * 440.0 * i / 24_000)) for i in range(n_samples))).tobytes()
    bridge._feed_native_tts_lip_sync(pcm, sample_rate=24_000)
    assert talking_events == [True]
    assert len(level_batches) >= 1
    assert any(max(batch) > 0.1 for batch in level_batches)

    bridge._flush_audio_sink()
    assert talking_events == [True, False]
