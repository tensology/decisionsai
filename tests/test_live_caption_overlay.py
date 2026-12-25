"""Live caption pill: macOS always-on-top pinning + tightened Live action-first instruction."""
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from distr.gui import copilot_overlay as co


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(sys.argv)


def test_live_caption_pins_native_window_on_init_show_and_show_caption(app, monkeypatch):
    calls = []
    monkeypatch.setattr(co, "_pin_macos_overlay_window", lambda w: calls.append(w) or True)
    pill = co.create_qt_live_caption()
    try:
        assert len(calls) == 1 and calls[0] is pill  # native window pinned at creation
        pill.show_caption("Checking Brave Browser")
        app.processEvents()
        assert pill.isVisible()
        # showEvent + show_caption both re-pin
        assert len(calls) >= 3 and all(c is pill for c in calls)
        n = len(calls)
        pill.show_caption("Done.")  # already visible: show_caption still re-pins
        assert len(calls) == n + 1
    finally:
        pill.close()


def test_pin_helper_is_noop_offscreen(app):
    pill = co.create_qt_live_caption()
    try:
        if app.platformName() != "cocoa":
            assert co._pin_macos_overlay_window(pill) is False
        pill.show_caption("hello")
        assert pill.isVisible()
    finally:
        pill.close()


def test_pin_helper_is_noop_on_non_darwin(app, monkeypatch):
    import platform


    monkeypatch.setattr(platform, "system", lambda: "Linux")
    pill = co.create_qt_live_caption()
    try:
        assert co._pin_macos_overlay_window(pill) is False
    finally:
        pill.close()


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS AppKit only")
def test_live_caption_native_nswindow_pinned_on_real_cocoa():
    """Run the real cocoa Qt platform in a subprocess and inspect the native NSWindow."""
    import subprocess

    code = r"""
import os, sys
os.environ.pop("QT_QPA_PLATFORM", None)
sys.path.insert(0, os.getcwd())
from PySide6.QtWidgets import QApplication
app = QApplication(sys.argv)
if app.platformName() != "cocoa":
    print("SKIP_NO_COCOA"); sys.exit(0)
import objc
from AppKit import (NSWindowCollectionBehaviorCanJoinAllSpaces,
                    NSWindowCollectionBehaviorFullScreenAuxiliary, NSStatusWindowLevel)
from distr.gui.copilot_overlay import create_qt_live_caption
pill = create_qt_live_caption()
pill.show_caption("Checking Brave Browser")
app.processEvents()
nw = objc.objc_object(c_void_p=int(pill.winId())).window()
cb = int(nw.collectionBehavior())
assert nw.hidesOnDeactivate() is False or not nw.hidesOnDeactivate(), "hidesOnDeactivate"
assert int(nw.level()) >= NSStatusWindowLevel, nw.level()
assert nw.ignoresMouseEvents(), "ignoresMouseEvents"
assert cb & NSWindowCollectionBehaviorCanJoinAllSpaces, hex(cb)
assert cb & NSWindowCollectionBehaviorFullScreenAuxiliary, hex(cb)
assert int(nw.styleMask()) & (1 << 7), hex(int(nw.styleMask()))
assert not nw.canBecomeKeyWindow()
print("NATIVE", nw.className(), bool(nw.hidesOnDeactivate()), int(nw.level()), bool(nw.ignoresMouseEvents()), hex(cb))
pill.close()
print("OK")
"""
    proc = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=90, cwd=os.getcwd()
    )
    if "SKIP_NO_COCOA" in proc.stdout:
        pytest.skip("cocoa platform unavailable")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "OK" in proc.stdout, proc.stdout


def test_live_caption_keeps_click_through_non_activating_flags(app):
    from PySide6.QtCore import Qt

    pill = co.create_qt_live_caption()
    try:
        flags = pill.windowFlags()
        for f in (
            Qt.WindowType.FramelessWindowHint,
            Qt.WindowType.WindowStaysOnTopHint,
            Qt.WindowType.Tool,
            Qt.WindowType.WindowTransparentForInput,
            Qt.WindowType.WindowDoesNotAcceptFocus,
        ):
            assert flags & f
        assert pill.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        assert pill.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        assert pill.focusPolicy() == Qt.FocusPolicy.NoFocus
    finally:
        pill.close()


def test_live_desktop_instruction_is_action_first_and_keeps_existing_rules():
    from distr.core.agent.services.live import gemini_live_desktop as g

    text = g.LIVE_DESKTOP_SYSTEM_INSTRUCTION
    for phrase in (
        "ACTION FIRST, MINIMAL WORDS",
        "act immediately with tool calls",
        "never narrate each step, attempt, or retry",
        "Never give play-by-play recaps",
        "few words at most",
        "'Done.'",
    ):
        assert phrase in text, phrase
    # Existing critical rules stay intact.
    for phrase in (
        "combined image",
        "no display_id is needed",
        "call click directly at its coordinates",
        "do NOT call focus_window first",
        "pick the matching open app",
        "Never claim something opened, clicked, or succeeded unless",
        "pause to confirm before irreversible actions",
    ):
        assert phrase in text, phrase


def test_overlay_high_contrast_bigger_fonts_green_cursor_and_mermaid_parity(app):
    from PIL import Image
    from distr.core.agent.services.live import gemini_live_desktop as g

    assert co.AGENT_CURSOR_RING_COLOR == "#22c55e"
    assert co.AGENT_CURSOR_FILL_COLOR == "#0b0f19"
    assert co.AGENT_CURSOR_STROKE_COLOR == "#ffffff"
    assert co.LIVE_CAPTION_FONT_PT >= 22
    assert co.OVERLAY_CARD_FONT_PT >= 16

    # Backdrop-aware caption contrast: dark screen -> white plate/black text; light screen -> dark plate/white text
    state = co.CopilotAnnotationState()
    dark_img = Image.new("RGB", (640, 360), (10, 14, 24))
    state.update_backdrop_frame(dark_img, display_bounds={"x": 0, "y": 0, "width": 1440, "height": 900})
    st_on_dark = state.contrast_for_point(720, 810, norm_x=0.5, norm_y=0.90)
    assert st_on_dark.mode == "light_plate"
    assert st_on_dark.plate_bg == "#ffffff"
    assert st_on_dark.text_color == "#0f172a"
    assert st_on_dark.plate_alpha >= 250

    light_img = Image.new("RGB", (640, 360), (248, 250, 252))
    state.update_backdrop_frame(light_img, display_bounds={"x": 0, "y": 0, "width": 1440, "height": 900})
    st_on_light = state.contrast_for_point(720, 810, norm_x=0.5, norm_y=0.90)
    assert st_on_light.mode == "dark_plate"
    assert st_on_light.plate_bg == "#0f172a"
    assert st_on_light.text_color == "#f8fafc"
    assert st_on_light.plate_alpha >= 250

    pill = co.create_qt_live_caption()
    try:
        pill.show_caption("Here is the gallery navigation bar", contrast_style=st_on_dark)
        app.processEvents()
        assert pill.isVisible()
        assert pill._contrast_style is st_on_dark
        pill.show_caption("Here is the gallery navigation bar", contrast_style=st_on_light)
        app.processEvents()
        assert pill._contrast_style is st_on_light
    finally:
        pill.close()

    # Basejump Live has Mermaid diagram parity with the main Oracle Agent
    tool_names = {d["name"] for d in g.DESKTOP_LIVE_FUNCTION_DECLARATIONS}
    assert "show_mermaid_diagram" in tool_names
    assert "annotate_screen" in tool_names


