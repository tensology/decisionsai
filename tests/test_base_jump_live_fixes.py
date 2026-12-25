"""Focused regression tests for Base Jump Live end-to-end fixes (Slices 1-3)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from distr.core.agent.services.live import background_input as bi
from distr.core.agent.services.live import gemini_live_desktop as gld
from distr.core.agent.services.live.live_control import WindowControl
from distr.core.agent.services.s2s.gemini_live_duplex import LiveDuplexEvent
from distr.gui.oracle.live_panel import LiveDisplayOption
from distr.gui.oracle.live_runtime import LiveDesktopRuntimeBridge


def _make_grid(val: int, overrides: dict[int, int] | None = None) -> bytes:
    arr = bytearray([val] * (WindowControl._GRID_W * WindowControl._GRID_H))
    for idx, v in (overrides or {}).items():
        arr[idx] = v
    return WindowControl._GRID_PREFIX + bytes(arr)


def test_slice1_ax_press_runs_even_when_window_is_bound():
    """AXPress must run for bound windows (not be skipped whenever bound_window is set)."""
    pressed = []

    class FakeAX:
        def AXIsProcessTrusted(self): return True
        def AXUIElementCreateSystemWide(self): return "sys"
        def AXUIElementCopyElementAtPosition(self, sys_el, x, y, _): return 0, "row_elem"
        def AXUIElementGetPid(self, elem, _): return 0, 777
        def AXUIElementCopyAttributeValue(self, elem, name, _):
            if name == "AXRole": return 0, "AXRow"
            return -1, None
        def AXUIElementCopyActionNames(self, elem, _): return 0, ["AXPress"]
        def AXUIElementPerformAction(self, elem, act):
            pressed.append((elem, act))
            return 0

    class FakeQ:
        kCGWindowListOptionOnScreenOnly = 1
        kCGWindowListExcludeDesktopElements = 16
        kCGNullWindowID = 0
        def CGWindowListCopyWindowInfo(self, opt, rel):
            return [{"kCGWindowLayer": 0, "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 1000, "Height": 800},
                     "kCGWindowOwnerPID": 777, "kCGWindowNumber": 42}]

    bg = bi.MacBackgroundInput(ax_module=FakeAX(), quartz_module=FakeQ(), enabled=True, sleep=lambda _: None)
    bg.bound_window = (777, 42)
    res = bg.click(250, 180, "click")
    assert res["ok"] is True, res and res["via"] == "ax-press"
    assert pressed == [("row_elem", "AXPress")]

    # Wrong bound window still returns stale without pressing.
    pressed.clear()
    bg.bound_window = (999, 1)
    stale = bg.click(250, 180, "click")
    assert stale["ok"] is False and stale["via"] == "stale"
    assert pressed == []


def test_slice1_visual_changed_filters_hover_flicker_and_detects_real_change():
    """Subtle hover highlights or 1-pixel ticks must not pass as visual confirmation."""
    base = _make_grid(240)
    # Subtle hover highlight on 5% of cells with delta=10 (<18): NOT a meaningful change
    subtle_hover = _make_grid(240, {i: 230 for i in range(120)})
    assert WindowControl.visual_changed(base, subtle_hover) is False

    # Tiny blinking caret (5 cells with big delta, 0.2% < 1.5%): NOT a meaningful change
    tiny_caret = _make_grid(240, {i: 20 for i in range(5)})
    assert WindowControl.visual_changed(base, tiny_caret) is False

    # Opening an email / modal (10% of cells changed by 60): meaningful change
    real_open = _make_grid(240, {i: 180 for i in range(230)})
    assert WindowControl.visual_changed(base, real_open) is True


def test_slice1_unconfirmed_pid_click_escalates_to_foreground_without_prompt(monkeypatch):
    """When background pid-events gets ignored (hover-only diff), escalate cleanly to foreground."""
    bg_calls = []
    fg_calls = []

    class FakeBG:
        bound_window = None
        def available(self): return True
        def _load(self): return True
        def window_at(self, x, y): return (321, 45, 0, 0)
        def click(self, x, y, action="click"):
            bg_calls.append((x, y, action))
            return {"ok": True, "via": "pid-events", "pid": 321, "window_id": 45}

    base = _make_grid(240)
    hover_only = _make_grid(240, {i: 232 for i in range(80)})
    opened = _make_grid(240, {i: 150 for i in range(400)})
    sigs = iter([base, hover_only, base, opened])

    monkeypatch.setattr(WindowControl, "windows", lambda self: iter([((321, 45), "Brave Browser")]))
    monkeypatch.setattr(WindowControl, "safe", lambda self: True)
    monkeypatch.setattr(WindowControl, "foreground_target", lambda self, pt: ((321, 45), "Brave Browser"))
    monkeypatch.setattr(WindowControl, "signature", lambda self: next(sigs))
    monkeypatch.setattr(
        gld,
        "execute_live_desktop_tool",
        lambda name, args, **kw: fg_calls.append((name, args)) or {"ok": True, "via": "decisions_quartz"},
    )

    bridge = LiveDesktopRuntimeBridge(
        background_input=FakeBG(),
        require_foreground_approval=False,  # Exercise the non-default policy in isolation.
        confirm_action=lambda *_: pytest.fail("Unexpected prompt in opt-out fixture"),
    )
    display = LiveDisplayOption(display_id="1", name="Main", x=0, y=0, width=1920, height=1080)
    ex = bridge._build_pinned_executor(SimpleNamespace(desktop_control=True, displays=(display,)))

    res = asyncio.run(ex("click", {"norm_x": 0.4, "norm_y": 0.3}))
    assert res["ok"] is True, res
    assert res["verified"] is True
    assert res["verification"] == "foreground_visual_changed"
    assert len(bg_calls) == 1
    assert len(fg_calls) == 1 and fg_calls[0][0] == "click"


def test_slice1_tab_intent_clears_after_select_so_next_click_is_not_hijacked(monkeypatch):
    """After select_browser_tab executes, _tab_intent clears so the next click runs normally."""
    from distr.core.agent.services.live import browser_tabs as bt

    tab = bt.Tab((32, 5), "Mailshot - Inbox - Brave", (180, 50), True)
    monkeypatch.setattr(bt, "read_tabs", lambda *_: [tab])
    monkeypatch.setattr(WindowControl, "windows", lambda self: iter([(tab.target, "Brave Browser")]))
    monkeypatch.setattr(WindowControl, "safe", lambda self: False)
    monkeypatch.setattr(WindowControl, "foreground_target", lambda self, pt: (tab.target, "Brave Browser"))
    monkeypatch.setattr(WindowControl, "signature", lambda self: _make_grid(200))

    fg_calls = []
    monkeypatch.setattr(
        gld,
        "execute_live_desktop_tool",
        lambda name, args, **kw: fg_calls.append((name, args)) or {"ok": True, "via": "decisions_quartz"},
    )

    bg = SimpleNamespace(available=lambda: True, _load=lambda: True, window_at=lambda *_: (*tab.target, 0, 0), bound_window=None)
    bridge = LiveDesktopRuntimeBridge(background_input=bg, require_foreground_approval=False)
    display = LiveDisplayOption(display_id="1", name="Main", x=0, y=0, width=1920, height=1080)
    ex = bridge._build_pinned_executor(SimpleNamespace(desktop_control=True, displays=(display,)))

    bridge._dispatch_event(LiveDuplexEvent("transcript_user", {"text": "Go to Mailshot", "final": True}))
    # Requirement 5 / AC 8: transcript_user never populates _tab_intent or rewrites tool calls.
    assert bridge._tab_intent == ""
    r1 = asyncio.run(ex("select_browser_tab", {"name": "Mailshot"}))
    assert r1["ok"] is True
    assert bridge._tab_intent == ""

    # Next click goes straight to click (never hijacked into select_browser_tab)
    r2 = asyncio.run(ex("click", {"norm_x": 0.5, "norm_y": 0.5}))
    assert r2["ok"] is True, r2
    assert len(fg_calls) == 1 and fg_calls[0][0] == "click"


def test_slice1_run_type_text_uses_ax_then_quartz_before_sidecar(monkeypatch):
    """run_type_text prefers AX insert, then in-process Quartz, and avoids sidecar 500 on macOS."""
    import platform

    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    sidecar_calls = []

    # 1. AX insert succeeds -> no Quartz, no sidecar
    monkeypatch.setattr(gld, "_try_macos_ax_type_text", lambda text: {"ok": True, "via": "ax-text", "text_verified": True})
    res = gld.run_type_text("hello", lambda *a, **kw: sidecar_calls.append(a) or {"success": True})
    assert res["ok"] is True, res and res["via"] == "ax-text" and sidecar_calls == []

    # 2. AX unavailable -> in-process Quartz succeeds -> no sidecar
    typed = []
    monkeypatch.setattr(gld, "_try_macos_ax_type_text", lambda text: None)
    monkeypatch.setattr(gld, "_post_macos_text", lambda text: typed.append(text) or {"success": True, "via": "decisions_quartz"})
    res2 = gld.run_type_text("Ster-Kinekor", lambda *a, **kw: sidecar_calls.append(a) or {"success": True})
    assert res2["ok"] is True and res2["via"] == "decisions_quartz" and typed == ["Ster-Kinekor"] and sidecar_calls == []


def test_slice2_copilot_overlay_pins_on_init_show_and_cursor_visibility(monkeypatch):
    """_CopilotOverlayWidget must pin its native macOS window on init, showEvent, and cursor spawn."""
    import os
    import sys
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from distr.gui import copilot_overlay as co

    app = QApplication.instance() or QApplication(sys.argv)
    calls = []
    monkeypatch.setattr(co, "_pin_macos_overlay_window", lambda w: calls.append(w) or True)

    state = co.CopilotAnnotationState()
    widget = co.create_qt_copilot_overlay(state, display_bounds={"x": 0, "y": 0, "width": 800, "height": 600})
    try:
        assert len(calls) == 1 and calls[0] is widget
        widget.show()
        app.processEvents()
        assert len(calls) >= 2 and all(c is widget for c in calls)
        before_spawn = len(calls)
        state.agent_cursor.spawn((400, 300))
        widget._on_tick()
        assert len(calls) == before_spawn + 1
    finally:
        widget.close()


def test_slice2_copilot_overlay_native_nswindow_pinned_on_real_cocoa():
    """Verify real macOS Cocoa NSWindow pinning on _CopilotOverlayWidget with visible agent cursor."""
    import os
    import subprocess
    import sys

    if sys.platform != "darwin":
        pytest.skip("macOS AppKit only")

    code = r"""
import os, sys
os.environ.pop("QT_QPA_PLATFORM", None)
sys.path.insert(0, os.getcwd())
from PySide6.QtWidgets import QApplication
app = QApplication(sys.argv)
if app.platformName() != "cocoa":
    print("SKIP_NO_COCOA"); sys.exit(0)
import objc
from AppKit import (
    NSStatusWindowLevel,
    NSWindowCollectionBehaviorCanJoinAllSpaces,
    NSWindowCollectionBehaviorFullScreenAuxiliary,
)
from distr.gui.copilot_overlay import CopilotAnnotationState, create_qt_copilot_overlay

state = CopilotAnnotationState()
state.agent_cursor.spawn((400, 300))
state.agent_cursor.glide_to(520, 360)
overlay = create_qt_copilot_overlay(state, display_bounds={"x": 0, "y": 0, "width": 800, "height": 600})
overlay.show()
app.processEvents()
nw = objc.objc_object(c_void_p=int(overlay.winId())).window()
cb = int(nw.collectionBehavior())
assert not nw.hidesOnDeactivate(), f"hidesOnDeactivate={nw.hidesOnDeactivate()}"
assert int(nw.level()) >= int(NSStatusWindowLevel), f"level={nw.level()}"
assert bool(nw.ignoresMouseEvents()) is True, "ignoresMouseEvents must be True"
assert bool(nw.canBecomeKeyWindow()) is False, "canBecomeKeyWindow must be False"
assert cb & int(NSWindowCollectionBehaviorCanJoinAllSpaces), hex(cb)
assert cb & int(NSWindowCollectionBehaviorFullScreenAuxiliary), hex(cb)
print(
    "COCOA_OVERLAY_OK",
    f"class={nw.className()}",
    f"hidesOnDeactivate={bool(nw.hidesOnDeactivate())}",
    f"level={int(nw.level())}",
    f"ignoresMouseEvents={bool(nw.ignoresMouseEvents())}",
    f"canBecomeKeyWindow={bool(nw.canBecomeKeyWindow())}",
    f"collectionBehavior={hex(cb)}",
)
overlay.close()
"""
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=90,
        cwd=os.getcwd(),
    )
    if "SKIP_NO_COCOA" in proc.stdout:
        pytest.skip("cocoa platform unavailable")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "COCOA_OVERLAY_OK" in proc.stdout, proc.stdout


def test_slice3_vpio_aec_gated_on_live_tts_enabled(monkeypatch):
    """VPIO AEC must be bypassed when live_tts_enabled (speak_replies) is False, and enabled when True."""
    from distr.gui.oracle import live_vpio_audio as lva

    monkeypatch.setattr(lva, "vpio_helper_available", lambda: True)
    sel = SimpleNamespace(
        microphone=SimpleNamespace(device_id="Built-in Mic", name="Built-in Mic"),
        output_device="Built-in Speakers",
    )

    # TTS disabled -> NO VPIO AEC; falls back to clean direct sounddevice mic capture
    bridge_off = LiveDesktopRuntimeBridge(speak_replies=False)
    assert bridge_off._prepare_vpio_duplex(sel) is None
    assert bridge_off._mic_stream_factory.__name__ == "_default_mic_stream"

    # TTS enabled -> VPIO AEC ON
    bridge_on = LiveDesktopRuntimeBridge(speak_replies=True)
    duplex = bridge_on._prepare_vpio_duplex(sel)
    try:
        assert isinstance(duplex, lva.LiveVpioDuplex)
        assert duplex.input_device == "Built-in Mic"
        assert duplex.output_device == "Built-in Speakers"
    finally:
        bridge_on._close_vpio_duplex()


def test_per_display_cursor_overlays_spawn_and_close_for_multi_monitor():
    """Each attached display gets its own overlay window sharing annotation_state (macOS multi-Space safe)."""
    created = []
    closed = []

    class FakeOverlay:
        def __init__(self, state, *, display_bounds=None):
            self.state = state
            self.bounds = dict(display_bounds or {})
            self.shown = False
            self.pinned = False
            created.append(self)

        def show(self):
            self.shown = True

        def ensure_pinned(self):
            self.pinned = True

        def close(self):
            closed.append(self)

    displays = (
        LiveDisplayOption("3", "DELL S2421HN", 1920, 1080, -1920, 0, is_primary=False),
        LiveDisplayOption("1", "Built-in Retina", 1512, 982, 0, 0, is_primary=True),
        LiveDisplayOption("5", "LG IPS FULLHD", 1920, 1080, 1512, 0, is_primary=False),
    )
    bridge = LiveDesktopRuntimeBridge(overlay_factory=FakeOverlay)
    bridge._ensure_overlay(displays=displays)
    assert len(created) == 3
    assert len(bridge._overlay_widgets) == 3
    assert [w.bounds for w in created] == [
        {"x": -1920, "y": 0, "width": 1920, "height": 1080},
        {"x": 0, "y": 0, "width": 1512, "height": 982},
        {"x": 1512, "y": 0, "width": 1920, "height": 1080},
    ]
    assert all(w.shown and w.pinned and w.state is bridge.annotation_state for w in created)

    bridge._close_overlay()
    assert len(closed) == 3
    assert bridge._overlay_widgets == []
    assert bridge._overlay_widget is None


def test_ax_press_requires_visual_change_when_signature_available(monkeypatch):
    """False-positive AXPress (no visual diff) must not be reported as ax_confirmed."""
    fg_calls = []

    class FakeBG:
        bound_window = None
        def available(self): return True
        def _load(self): return True
        def window_at(self, x, y): return (321, 45, 0, 0)
        def click(self, x, y, action="click"):
            return {"ok": True, "via": "ax-press", "role": "AXStaticText"}

    base = _make_grid(240)
    unchanged = _make_grid(240)
    changed = _make_grid(240, {i: 120 for i in range(400)})
    sigs = iter([base, unchanged, base, changed])

    monkeypatch.setattr(WindowControl, "windows", lambda self: iter([((321, 45), "Brave Browser")]))
    monkeypatch.setattr(WindowControl, "safe", lambda self: True)
    monkeypatch.setattr(WindowControl, "foreground_target", lambda self, pt: ((321, 45), "Brave Browser"))
    monkeypatch.setattr(WindowControl, "signature", lambda self: next(sigs))
    monkeypatch.setattr(
        gld,
        "execute_live_desktop_tool",
        lambda name, args, **kw: fg_calls.append((name, args)) or {"ok": True, "via": "decisions_quartz"},
    )

    bridge = LiveDesktopRuntimeBridge(background_input=FakeBG(), require_foreground_approval=False)
    display = LiveDisplayOption(display_id="1", name="Main", x=0, y=0, width=1920, height=1080)
    ex = bridge._build_pinned_executor(SimpleNamespace(desktop_control=True, displays=(display,)))

    res = asyncio.run(ex("click", {"norm_x": 0.4, "norm_y": 0.3}))
    assert res["ok"] is True
    assert res["verification"] == "foreground_visual_changed"
    assert len(fg_calls) == 1


def test_caption_pill_never_calls_raise_and_openrouter_uses_ga_schema(monkeypatch):
    """Caption pill stays non-activating (no raise_()), and OpenRouter sends output_modalities."""
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from distr.gui import copilot_overlay as co
    from distr.core.agent.services.s2s.realtime_live import build_realtime_session_update

    app = QApplication.instance() or QApplication([])
    pill = co.create_qt_live_caption()
    raised = []
    monkeypatch.setattr(pill, "raise_", lambda: raised.append(True))
    try:
        pill.show_caption("Opening inbox")
        app.processEvents()
        assert raised == []
    finally:
        pill.close()

    payload = build_realtime_session_update(speak=True, voice_name="marin")
    sess = payload["session"]
    assert "modalities" not in sess
    assert sess["type"] == "realtime"
    assert sess["output_modalities"] == ["audio"]
    assert sess["audio"]["output"]["voice"] == "marin"


def test_realtime_pcm_resampling_16k_to_24k_and_overlay_topology_refresh():
    """Realtime audio upsamples 16 kHz -> 24 kHz cleanly, and overlay topology changes refresh windows."""
    from array import array
    from distr.core.agent.services.s2s.realtime_live import resample_pcm16_mono

    # 160 samples at 16 kHz (10 ms) -> 240 samples at 24 kHz (10 ms)
    src = array("h", [1000] * 160).tobytes()
    dst = resample_pcm16_mono(src, src_rate=16000, dst_rate=24000)
    out_samples = array("h")
    out_samples.frombytes(dst)
    assert len(out_samples) == 240
    assert all(v == 1000 for v in out_samples)
    assert resample_pcm16_mono(b"", src_rate=16000, dst_rate=24000) == b""
    assert resample_pcm16_mono(b"\x01", src_rate=16000, dst_rate=24000) == b""
    assert resample_pcm16_mono(src, src_rate=24000, dst_rate=24000) == src

    # Overlay topology refresh: 2 displays -> 3 displays closes old 2 and spawns 3 new
    created = []
    closed = []

    class FakeOverlay:
        def __init__(self, state, *, display_bounds=None):
            self.bounds = dict(display_bounds or {})
            created.append(self)

        def show(self): pass
        def ensure_pinned(self): pass
        def close(self): closed.append(self)

    d1 = LiveDisplayOption("1", "Retina", 1512, 982, 0, 0, is_primary=True)
    d2 = LiveDisplayOption("2", "DELL", 1920, 1080, -1920, 0)
    d3 = LiveDisplayOption("3", "LG", 1920, 1080, 1512, 0)
    bridge = LiveDesktopRuntimeBridge(overlay_factory=FakeOverlay)
    bridge._ensure_overlay(displays=(d1, d2))
    assert len(bridge._overlay_widgets) == 2 and len(closed) == 0
    # Same topology reuses existing overlays
    bridge._ensure_overlay(displays=(d1, d2))
    assert len(created) == 2 and len(closed) == 0
    # New monitor plugged in -> old 2 closed, 3 fresh overlays created
    bridge._ensure_overlay(displays=(d1, d2, d3))
    assert len(closed) == 2
    assert len(bridge._overlay_widgets) == 3
    bridge._close_overlay()
    assert len(closed) == 5


def test_agent_cursor_auto_hides_after_idle():
    """Drawn cursor + glow ring fades out after idling instead of lingering forever."""
    from distr.gui.copilot_overlay import AgentCursorState

    c = AgentCursorState()
    c.spawn((500, 400), now=10.0)
    c.glide_to(600, 450, now=10.0, duration_s=0.3)
    c.pulse("click", now=10.3)
    # Visible during pulse and idle grace
    s1 = c.snapshot(now=10.5)
    assert s1["visible"] is True and s1["opacity"] == 1.0
    s2 = c.snapshot(now=12.0)
    assert s2["visible"] is True and s2["opacity"] == 1.0
    # Fading smoothly after IDLE_HIDE_S past pulse end (10.75 + 2.0 = 12.75)
    s_fade = c.snapshot(now=12.95)
    assert s_fade["visible"] is True and 0.0 < s_fade["opacity"] < 1.0
    # Completely hidden after IDLE_HIDE_S + FADE_OUT_S (10.75 + 2.45 = 13.20)
    s_gone = c.snapshot(now=13.5)
    assert s_gone["visible"] is False and s_gone["opacity"] == 0.0
