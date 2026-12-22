"""Tests for Basejump Live 100x optimizations:
- Deictic mouse understanding (dwell, lasso, prompt block, ROI bbox, CorrectionMemory)
- AXMenuBar zero-cost reflexes (matching, destructive-word guard, caching)
- Window-aware background keyboard arbitration (LiveKeyboardMonitor)
- ROI smart frame cropper coordinate round-trip & pixel savings
- WindowAnchor & occlusion detection (scene_graph)
- Hot-apply of all Basejump runtime engine settings into LiveDesktopBridge + Duplex session
"""

from __future__ import annotations

from PIL import Image

from distr.core.agent.services.live.basejump_reflex import RoiFrameCropper
from distr.core.agent.services.live.input_monitor import LiveKeyboardMonitor
from distr.core.agent.services.live.menubar_reflex import MenuBarItem, MenuBarReflexRouter
from distr.core.agent.services.live.pointer_intent import (
    CorrectionMemory,
    PointerIntentTracker,
    is_deictic_utterance,
)
from distr.core.agent.services.live.scene_graph import WindowAnchor, check_point_occlusion
from distr.core.agent.services.s2s.gemini_live_duplex import GeminiLiveDuplexSession


def test_deictic_utterance_and_pointer_dwell_and_lasso():
    assert is_deictic_utterance("What is this button?")
    assert is_deictic_utterance("Click right here")
    assert not is_deictic_utterance("Open Safari and go to Gmail")

    tracker = PointerIntentTracker(
        probe_fn=lambda x, y: {
            "element_role": "AXButton",
            "element_title": "Archive",
            "element_bbox": (x - 20, y - 10, 60, 24),
            "selected_text": "Invoice 42",
            "owner": "Mail",
        }
    )
    tracker.observe(500, 300, now=1.0)
    tracker.observe(504, 302, now=1.55)
    snap = tracker.snapshot_deictic_context(now=1.6)
    assert snap.dwell_ms >= 550.0
    assert snap.element_role == "AXButton"
    assert snap.element_title == "Archive"
    block = snap.to_prompt_block()
    assert "[POINTER CONTEXT]" in block
    assert "Archive" in block
    assert "Invoice 42" in block

    # Lasso loop gesture
    pts = [
        (200, 200), (260, 200), (280, 250), (250, 290),
        (190, 285), (185, 230), (205, 205),
    ]
    t = 5.0
    for px, py in pts:
        tracker.observe(px, py, now=t)
        t += 0.08
    lasso_snap = tracker.snapshot_deictic_context(now=t)
    assert lasso_snap.lasso_bbox is not None
    lx, ly, lw, lh = lasso_snap.lasso_bbox
    assert lw >= 80 and lh >= 80
    roi = lasso_snap.to_roi_norm_bbox(1000, 1000)
    assert roi is not None and 0.15 <= roi[0] <= 0.25


def test_correction_memory_boosts_human_corrected_target():
    mem = CorrectionMemory(window_s=2.5)
    mem.record_agent_action(
        app="Brave Browser",
        utterance="click inbox",
        target_label="Inbox Zero",
        x=100,
        y=100,
        now=10.0,
    )
    corr = mem.observe_human_click(
        app="Brave Browser",
        target_label="Primary Inbox",
        role="AXLink",
        x=240,
        y=140,
        now=11.2,
    )
    assert corr is not None
    assert corr.label == "Primary Inbox"
    boost = mem.boost_score(
        app="Brave Browser",
        query="click inbox",
        candidate_label="Primary Inbox",
        candidate_role="AXLink",
    )
    assert boost >= 0.18
    assert mem.boost_score(app="Brave Browser", query="click inbox", candidate_label="Inbox Zero") == 0.0


def test_menubar_reflex_matches_safe_commands_and_blocks_destructive():
    pressed: list[str] = []
    items = [
        MenuBarItem(title="New Tab", path=("File", "New Tab"), cmd_char="T"),
        MenuBarItem(title="Find...", path=("Edit", "Find..."), cmd_char="F"),
        MenuBarItem(title="Delete All Messages", path=("Edit", "Delete All Messages")),
        MenuBarItem(title="Quit Mail", path=("Mail", "Quit Mail"), cmd_char="Q"),
    ]
    router = MenuBarReflexRouter(
        collector_fn=lambda pid: items if pid == 42 else [],
        press_fn=lambda item: (pressed.append(item.title) or True),
    )

    m = router.match("please new tab", pid=42)
    assert m is not None
    assert m.item.title == "New Tab"
    assert router.execute(m) is True
    assert pressed == ["New Tab"]

    # Destructive commands are never matched as $0 silent reflexes
    assert router.match("delete all messages", pid=42) is None
    assert router.match("quit mail", pid=42) is None


def test_keyboard_monitor_background_agent_arbitration():
    yields: list[str] = []
    aborts: list[bool] = []
    in_bg = {"val": True}
    kb = LiveKeyboardMonitor(
        on_double_escape=lambda: aborts.append(True),
        on_user_key=lambda reason: yields.append(reason),
        agent_keyboard_busy=lambda: False,
        agent_acting=lambda: True,
        agent_acting_in_background=lambda: in_bg["val"],
    )
    # Typing in foreground while agent acts in background does NOT yield the agent
    assert kb.handle_key_down(0, t=1.0) == "ignored_background_agent"
    assert yields == []

    # Double Escape still hard-stops even in background mode
    assert kb.handle_key_down(53, t=2.0) == "single_escape"
    assert kb.handle_key_down(53, t=2.3) == "double_escape"
    assert aborts == [True]

    # When agent is acting in foreground, physical typing yields immediately
    in_bg["val"] = False
    assert kb.handle_key_down(0, t=3.0) == "yield"
    assert yields == ["physical_keyboard_override"]


def test_roi_frame_cropper_sends_anchor_then_crops_and_maps_coords():
    cropper = RoiFrameCropper(min_roi_px=384, max_roi_px=512, full_refresh_s=10.0)
    img = Image.new("RGB", (1920, 1080), color=(30, 40, 60))

    # First frame is always a full anchor
    r1 = cropper.prepare(img, roi_norm_bbox=(0.45, 0.45, 0.1, 0.1), now_t=1.0)
    assert r1.cropped is False
    assert r1.image.size == (1920, 1080)

    # Subsequent frame within refresh window crops around ROI and saves >75% pixels
    r2 = cropper.prepare(img, roi_norm_bbox=(0.45, 0.45, 0.1, 0.1), now_t=3.0)
    assert r2.cropped is True
    assert r2.pixel_savings_ratio > 0.75
    fx, fy = r2.to_full_norm(0.5, 0.5)
    assert 0.45 <= fx <= 0.55 and 0.45 <= fy <= 0.55


def test_window_anchor_and_occlusion_detection():
    anchor = WindowAnchor.from_screen_rect(
        window_id=99,
        win_bounds=(100, 100, 800, 600),
        x=300,
        y=250,
        w=80,
        h=30,
    )
    # Window moved +200 right, +50 down
    rx, ry, rw, rh = anchor.resolve_screen_rect((300, 150, 800, 600))
    assert (rx, ry, rw, rh) == (500.0, 300.0, 80.0, 30.0)

    windows = [
        {"kCGWindowNumber": 200, "kCGWindowOwnerPID": 888, "kCGWindowOwnerName": "DecisionsAI", "kCGWindowLayer": 25, "kCGWindowAlpha": 1.0, "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 1920, "Height": 1080}},
        {"kCGWindowNumber": 150, "kCGWindowOwnerPID": 777, "kCGWindowOwnerName": "Finder", "kCGWindowLayer": 0, "kCGWindowAlpha": 1.0, "kCGWindowBounds": {"X": 200, "Y": 200, "Width": 300, "Height": 300}},
        {"kCGWindowNumber": 99, "kCGWindowOwnerPID": 555, "kCGWindowOwnerName": "Mail", "kCGWindowLayer": 0, "kCGWindowAlpha": 1.0, "kCGWindowBounds": {"X": 100, "Y": 100, "Width": 800, "Height": 600}},
    ]
    occ = check_point_occlusion(target_pid=555, target_window_id=99, x=250, y=250, window_list=windows)
    assert occ["occluded"] is True
    assert occ["occluded_by_owner"] == "Finder"

    clear = check_point_occlusion(target_pid=555, target_window_id=99, x=600, y=250, window_list=windows)
    assert clear["occluded"] is False


def test_duplex_session_hot_apply_runtime_config():
    sess = GeminiLiveDuplexSession(
        api_key="test-key",
        capture_max_width=1280,
        zero_idle_frames=True,
        roi_crop_enabled=False,
    )
    assert sess.capture_max_width == 1280
    assert sess.zero_idle_frames is True
    assert sess.roi_crop_enabled is False

    sess.update_runtime_config(capture_max_width=960, zero_idle_frames=False, roi_crop_enabled=True)
    assert sess.capture_max_width == 960
    assert sess.zero_idle_frames is False
    assert sess.roi_crop_enabled is True
