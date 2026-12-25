"""Offline unit and integration tests for FreeFall-style semantic target resolution and act(lines)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from PIL import Image

from distr.core.agent.services.live.target_resolver import (
    AXElement,
    LiveTargetResolver,
    parse_act_line,
    score_ax_elements,
)
from distr.gui.oracle.live_panel import LiveDisplayOption
from distr.gui.oracle.live_runtime import LiveDesktopRuntimeBridge, compute_union_bounds


def _displays():
    return (
        LiveDisplayOption("3", "DELL S2421HN", 1920, 1080, -1920, 0, is_primary=False),
        LiveDisplayOption("1", "Built-in Retina", 1512, 982, 0, 0, is_primary=True),
        LiveDisplayOption("5", "LG IPS FULLHD", 1920, 1080, 1512, 0, is_primary=False),
    )


def test_score_ax_elements_role_hints_fuzzy_words_and_ordinals():
    els = [
        AXElement(role="AXTab", label="Facebook", x=100, y=40, width=120, height=30, display_id="1"),
        AXElement(role="AXTab", label="Pro Silva Cowbell - YouTube", x=240, y=40, width=140, height=30, display_id="1"),
        AXElement(role="AXTab", label="Mailshot - Inbox", x=400, y=40, width=120, height=30, display_id="1"),
        AXElement(role="AXTextField", label="Search mail", x=500, y=120, width=300, height=32, display_id="1"),
        AXElement(role="AXRow", label="Ster-Kinekor Happy Birthday!", x=500, y=260, width=400, height=40, display_id="1"),
        AXElement(role="AXRow", label="Ster-Kinekor Ticket Confirmation", x=500, y=310, width=400, height=40, display_id="1"),
    ]

    # Fuzzy multi-word + role hint
    hit = score_ax_elements(els, "Pro Silva Cowbell tab")
    assert hit is not None and hit[0].label == "Pro Silva Cowbell - YouTube"

    # Search field role hint
    hit_field = score_ax_elements(els, "search field")
    assert hit_field is not None and hit_field[0].role == "AXTextField"

    # Ordinals: left-to-right for tabs, top-to-bottom for rows
    third_tab = score_ax_elements(els, "third tab")
    assert third_tab is not None and third_tab[0].label == "Mailshot - Inbox"

    last_tab = score_ax_elements(els, "last tab")
    assert last_tab is not None and last_tab[0].label == "Mailshot - Inbox"

    second_row = score_ax_elements(els, "second Ster-Kinekor row")
    assert second_row is not None and second_row[0].label == "Ster-Kinekor Ticket Confirmation"


def test_parse_act_line_variants():
    assert parse_act_line('click @"Pro Silva Cowbell tab"') == ("click", {"action": "click", "target": "Pro Silva Cowbell tab"})
    assert parse_act_line('double @"Happy Birthday email"') == ("click", {"action": "double_click", "target": "Happy Birthday email"})
    assert parse_act_line("right_click @t1") == ("click", {"action": "right_click", "target": "@t1"})
    assert parse_act_line('scroll @"inbox list" 0 5') == ("scroll", {"direction": "down", "amount": 5, "target": "inbox list"})
    assert parse_act_line('scroll @"inbox list" 0 -4') == ("scroll", {"direction": "up", "amount": 4, "target": "inbox list"})
    assert parse_act_line('type "hello world"') == ("type_text", {"text": "hello world"})
    assert parse_act_line("press cmd+l") == ("press_keys", {"keys": "cmd,l"})
    assert parse_act_line("wait 250") == ("wait", {"ms": 250})
    assert parse_act_line("   ") is None


def test_resolver_vision_fallback_and_check_across_three_monitors():
    displays = _displays()
    bounds = compute_union_bounds(displays)  # x=-1920, y=0, width=5352, height=1080
    frame = Image.new("RGB", (1920, 388), (20, 20, 20))

    async def fake_vision(_img, prompt):
        if "Locate" in prompt:
            # 500/1000 across [-1920..3432] -> x = 756 (inside Retina display 1 [0..1512])
            return '```json\n{"found": true, "x": 500, "y": 250, "label": "Play icon"}\n```'
        return '{"answer": "yes", "detail": "The Pro Silva video is open."}'

    resolver = LiveTargetResolver(
        displays,
        display_bounds=bounds,
        get_latest_frame=lambda: frame,
        ax_collector=lambda _d: [],  # Force Stage 2 vision fallback
        vision_caller=fake_vision,
    )

    found = asyncio.run(resolver.resolve("Play icon"))
    assert found is not None
    assert found.via == "vision"
    assert found.display_id == "1"
    assert 0 <= found.x < 1512 and 0 <= found.y < 982

    chk = asyncio.run(resolver.check("Is the Pro Silva video open?"))
    assert chk == {"ok": True, "answer": "yes", "detail": "The Pro Silva video is open."}


def test_runtime_find_ref_act_batch_and_semantic_click_end_to_end():
    displays = _displays()
    ax_els = [
        AXElement(role="AXTab", label="Pro Silva Cowbell - YouTube", x=300, y=40, width=120, height=28, display_id="1"),
        AXElement(role="AXTextField", label="Search", x=700, y=140, width=280, height=32, display_id="1"),
    ]
    resolver = LiveTargetResolver(
        displays,
        display_bounds=compute_union_bounds(displays),
        ax_collector=lambda _d: ax_els,
    )
    executed = []
    bridge = LiveDesktopRuntimeBridge(
        tool_executor=lambda name, args: executed.append((name, dict(args))) or {"ok": True},
        require_foreground_approval=False,
        target_resolver=resolver,
    )
    ex = bridge._build_pinned_executor(SimpleNamespace(desktop_control=True, displays=displays))

    # 1) find() resolves via AX and issues ref @t1
    f_res = asyncio.run(ex("find", {"target": "Pro Silva Cowbell tab"}))
    assert f_res["ok"] is True and f_res["found"] is True
    assert f_res["ref"] == "t1" and f_res["via"] == "ax"
    assert (f_res["x"], f_res["y"]) == (300, 40)

    # 2) act() executes batched multi-step sequence using @t1 + @"search field" + type + press
    a_res = asyncio.run(ex("act", {"lines": [
        "click @t1",
        'click @"search field"',
        'type "cowbell"',
        "press enter",
    ]}))
    assert a_res["ok"] is True and len(a_res["steps"]) == 4
    assert [name for name, _ in executed] == ["click", "click", "type_text", "press_keys"]
    assert (executed[0][1]["x"], executed[0][1]["y"]) == (300, 40)
    assert (executed[1][1]["x"], executed[1][1]["y"]) == (700, 140)
    assert executed[2][1]["text"] == "cowbell"
    assert executed[3][1]["keys"] == "enter"

    # 3) Missing target returns clean target_not_found without crashing
    miss = asyncio.run(ex("click", {"target": "nonexistent unicorn button"}))
    assert miss["ok"] is False and miss["reason"] == "target_not_found"


def test_frontmost_app_wins_ax_scoring_and_background_only_pointer_never_moves_real_mouse(monkeypatch):
    """Frontmost app beats background apps in AX scoring, and background_only_pointer never warps real mouse."""
    from distr.core.agent.services.live import gemini_live_desktop as gld
    from distr.core.agent.services.live.live_control import WindowControl

    # 1) Frontmost Brave Mailshot row beats background WhatsApp/iPhone Mirroring row
    els = [
        AXElement(role="AXRow", label="Ster-Kinekor Theatres Double tap to open", x=2222, y=1080, width=300, height=40, display_id="1", owner="iPhone Mirroring", is_frontmost=False),
        AXElement(role="AXRow", label="Ster-Kinekor Happy Birthday!", x=648, y=270, width=400, height=40, display_id="3", owner="Brave Browser", is_frontmost=True),
    ]
    hit = score_ax_elements(els, "Ster-Kinekor Happy Birthday email")
    assert hit is not None and hit[0].owner == "Brave Browser" and (hit[0].x, hit[0].y) == (648, 270)

    # 2) background_only_pointer=True delivers via background pid-events even when target app IS frontmost (safe() == False)
    #    and NEVER calls foreground HID execute_live_desktop_tool!
    bg_calls = []
    fg_calls = []

    class FakeBG:
        bound_window = None
        def available(self): return True
        def _load(self): return True
        def window_at(self, x, y): return (321, 45, 0, 0)
        def click(self, x, y, action="click"):
            bg_calls.append(("click", x, y, action))
            return {"ok": True, "via": "pid-events", "moved_real_pointer": False}

    monkeypatch.setattr(WindowControl, "windows", lambda self: iter([((321, 45), "Brave Browser")]))
    monkeypatch.setattr(WindowControl, "safe", lambda self: False)  # Target app IS frontmost!
    monkeypatch.setattr(WindowControl, "signature", lambda self: None)
    monkeypatch.setattr(
        gld,
        "execute_live_desktop_tool",
        lambda name, args, **kw: fg_calls.append((name, args)) or {"ok": True},
    )

    display = LiveDisplayOption("3", "DELL", 1920, 1080, 0, 0, is_primary=True)
    bridge = LiveDesktopRuntimeBridge(
        background_input=FakeBG(),
        require_foreground_approval=False,
        background_only_pointer=True,
    )
    ex = bridge._build_pinned_executor(SimpleNamespace(desktop_control=True, displays=(display,)))
    res = asyncio.run(ex("click", {"norm_x": 0.34, "norm_y": 0.25}))
    assert res["ok"] is True
    assert res.get("moved_real_pointer") is False
    assert len(bg_calls) == 1
    assert fg_calls == []  # Real OS mouse was NEVER moved!


def test_semantic_annotate_screen_draws_animated_arrow_and_box_with_cache():
    """annotate_screen(kind='arrow'|'box', target=...) resolves semantically, caches hits, and paints cleanly."""
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from distr.gui.copilot_overlay import create_qt_copilot_overlay

    displays = _displays()
    ax_calls = [0]

    def collector(_d):
        ax_calls[0] += 1
        return [
            AXElement(role="AXLink", label="Latin Percussion Salsa Bongo Cowbell", x=650, y=400, width=220, height=32, display_id="1", is_frontmost=True)
        ]

    resolver = LiveTargetResolver(
        displays,
        display_bounds=compute_union_bounds(displays),
        ax_collector=collector,
    )
    bridge = LiveDesktopRuntimeBridge(
        require_foreground_approval=False,
        background_only_pointer=True,
        target_resolver=resolver,
    )
    ex = bridge._build_pinned_executor(SimpleNamespace(desktop_control=True, displays=displays))

    r_arrow = asyncio.run(ex("annotate_screen", {"kind": "arrow", "target": "Latin Percussion Salsa Bongo Cowbell", "text": "Best pick", "color": "#00E676"}))
    assert r_arrow["ok"] is True and r_arrow["kind"] == "arrow" and (r_arrow["x"], r_arrow["y"]) == (650, 400)
    assert ax_calls[0] == 1

    # Second call with same target hits 8-second cache (zero extra AX/vision lookup!)
    r_box = asyncio.run(ex("annotate_screen", {"kind": "box", "target": "Latin Percussion Salsa Bongo Cowbell", "text": "LP ES-6"}))
    assert r_box["ok"] is True and r_box["kind"] == "box"
    assert ax_calls[0] == 1

    active = bridge.annotation_state.active()
    assert [it.kind for it in active] == ["arrow", "box"]
    assert bridge.annotation_state.agent_cursor.visible is True

    # Paint both arrow + box on Qt offscreen overlay without error
    app = QApplication.instance() or QApplication([])
    ov = create_qt_copilot_overlay(bridge.annotation_state, display_bounds={"x": 0, "y": 0, "width": 1512, "height": 982})
    try:
        ov.show()
        app.processEvents()
        pix = ov.grab()
        assert not pix.isNull()
    finally:
        ov.close()
        app.processEvents()


def test_fifo_tool_queue_runs_multi_tool_burst_in_order_and_drains_on_barge_in():
    """Back-to-back tool calls execute in FIFO order without self-cancelling; barge_in drains queue cleanly."""
    from distr.core.agent.services.s2s.desktop import run_live_desktop
    from distr.core.agent.services.s2s.gemini_live_duplex import LiveDuplexEvent
    from distr.core.safety.acting_lease import desktop_acting_lease
    from distr.core.safety.computer_gate import SafetyGate

    desktop_acting_lease.force_release(reason="test_setup")

    async def scenario():
        q: asyncio.Queue = asyncio.Queue()
        tool_results: list[tuple[str, str, dict, bool]] = []
        executed_order: list[str] = []
        slow_started = asyncio.Event()

        class FakeSession:
            async def connect(self):
                q.put_nowait(LiveDuplexEvent("created", {}))

            async def send_audio_pcm(self, _pcm): pass
            async def send_video_frame(self, _img): pass

            async def send_tool_result(self, call_id, name, result, *, is_error=False):
                tool_results.append((call_id, name, dict(result or {}), is_error))

            async def events(self):
                while True:
                    ev = await q.get()
                    if ev is None:
                        return
                    yield ev

            async def close(self):
                q.put_nowait(None)

        async def fake_exec(name, args):
            if args.get("slow"):
                slow_started.set()
                await asyncio.sleep(5.0)
            await asyncio.sleep(0.02)
            executed_order.append(f"{name}:{args.get('step')}")
            return {"ok": True}

        async def mic():
            yield b"\x00\x00" * 16
            while True:
                await asyncio.sleep(0.1)

        async def drive():
            await asyncio.sleep(0.02)
            # 1) Fire 3 tool calls in the same millisecond burst -> all 3 must complete in FIFO order!
            q.put_nowait(LiveDuplexEvent("tool_call", {"call_id": "c1", "name": "find", "arguments": {"step": 1}}))
            q.put_nowait(LiveDuplexEvent("tool_call", {"call_id": "c2", "name": "click", "arguments": {"step": 2}}))
            q.put_nowait(LiveDuplexEvent("tool_call", {"call_id": "c3", "name": "check", "arguments": {"step": 3}}))
            while len(tool_results) < 3:
                await asyncio.sleep(0.01)

            # 2) Fire 1 slow call + 2 queued calls, then barge_in -> active cancelled AND queued drained!
            q.put_nowait(LiveDuplexEvent("tool_call", {"call_id": "c4", "name": "click", "arguments": {"slow": True}}))
            q.put_nowait(LiveDuplexEvent("tool_call", {"call_id": "c5", "name": "click", "arguments": {"step": 5}}))
            q.put_nowait(LiveDuplexEvent("tool_call", {"call_id": "c6", "name": "check", "arguments": {"step": 6}}))
            await slow_started.wait()
            q.put_nowait(LiveDuplexEvent("barge_in", {"source": "speech"}))
            while len(tool_results) < 6:
                await asyncio.sleep(0.01)
            q.put_nowait(LiveDuplexEvent("stop_command", {"text": "stop"}))

        events = []
        await asyncio.wait_for(
            asyncio.gather(
                run_live_desktop(
                    FakeSession(),
                    audio=mic(),
                    on_event=events.append,
                    allow_desktop_control=True,
                    tool_executor=fake_exec,
                    safety_gate=SafetyGate(mode="drive", platform="macos", confirmations=False),
                ),
                drive(),
            ),
            timeout=4.0,
        )
        assert executed_order == ["find:1", "click:2", "check:3"]
        assert [cid for cid, _, _, err in tool_results[:3] if not err] == ["c1", "c2", "c3"]
        interrupted_ids = {cid for cid, _, res, err in tool_results[3:] if err and res.get("error") == "interrupted"}
        assert interrupted_ids == {"c4", "c5", "c6"}
        assert desktop_acting_lease.current_holder() is None
        assert asyncio.all_tasks() == {asyncio.current_task()}

    asyncio.run(scenario())


def test_chromium_web_dom_ax_unlock_and_bfs_reaches_deep_web_cards_past_400_toolbar_nodes():
    """collect_macos_ax_elements enables AXManualAccessibility/AXEnhancedUserInterface and prioritizes AXWebArea."""
    from distr.core.agent.services.live import target_resolver as tr

    tr._CHROMIUM_AX_ENABLED_PIDS.discard(8888)
    set_attrs: list[tuple[str, str, bool]] = []

    # Build 420 toolbar nodes + 1 AXWebArea with 55 product cards (card #48 is our target!)
    toolbar_nodes = [f"tb_{i}" for i in range(420)]
    card_nodes = [f"card_{i}" for i in range(55)]
    tree = {
        "app": {"AXWindows": ["win"]},
        "win": {"AXRole": "AXWindow", "AXChildren": ["toolbar", "webarea"]},
        "toolbar": {"AXRole": "AXToolbar", "AXChildren": toolbar_nodes},
        "webarea": {"AXRole": "AXWebArea", "AXChildren": card_nodes},
    }
    for i, n in enumerate(toolbar_nodes):
        tree[n] = {"AXRole": "AXGroup", "AXChildren": []}
    for i, n in enumerate(card_nodes):
        label = "Latin Percussion LP ES-6 Salsa Bongo Cowbell" if i == 48 else f"Generic Bell {i}"
        tree[n] = {
            "AXRole": "AXLink",
            "AXTitle": label,
            "AXPosition": SimpleNamespace(x=100 + (i % 5) * 120, y=220 + (i // 5) * 60),
            "AXSize": SimpleNamespace(width=110, height=48),
            "AXChildren": [],
        }

    class FakeAX:
        kAXValueCGPointType = 1
        kAXValueCGSizeType = 2
        def AXIsProcessTrusted(self): return True
        def AXUIElementCreateApplication(self, pid): return "app"
        def AXUIElementSetAttributeValue(self, el, attr, val):
            set_attrs.append((el, attr, val))
            return 0
        def AXUIElementCopyAttributeValue(self, el, name, _):
            d = tree.get(el, {})
            return (0, d[name]) if name in d else (-1, None)
        def AXValueGetValue(self, val, _t, _):
            return True, val

    class FakeQ:
        kCGWindowListOptionOnScreenOnly = 1
        kCGWindowListExcludeDesktopElements = 16
        kCGNullWindowID = 0
        def CGWindowListCopyWindowInfo(self, _o, _n):
            return [{
                "kCGWindowLayer": 0,
                "kCGWindowOwnerPID": 8888,
                "kCGWindowOwnerName": "Brave Browser",
                "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 1512, "Height": 982},
            }]

    disp = LiveDisplayOption("1", "Retina", 1512, 982, 0, 0, is_primary=True)
    els = tr.collect_macos_ax_elements((disp,), ax_module=FakeAX(), quartz_module=FakeQ(), front_pid_override=8888)
    assert ("app", "AXManualAccessibility", True) in set_attrs
    assert ("app", "AXEnhancedUserInterface", True) in set_attrs
    hit = score_ax_elements(els, "Latin Percussion LP ES-6 Salsa Bongo Cowbell")
    assert hit is not None
    assert hit[0].label == "Latin Percussion LP ES-6 Salsa Bongo Cowbell"
    assert hit[0].is_frontmost is True


def test_active_display_high_res_vision_grounding_and_fresh_post_click_frame_for_check():
    """Stage 2 grounds on the sharp active display first; post-click check() grabs a fresh frame."""
    import base64
    from io import BytesIO

    displays = _displays()
    active_frame = Image.new("RGB", (1920, 1080), (10, 80, 20))
    composite_frame = Image.new("RGB", (1920, 388), (80, 10, 20))
    seen_sizes: list[tuple[int, int]] = []

    async def fake_vision(img, prompt):
        seen_sizes.append(img.size)
        if "Locate" in prompt and img.size == (1920, 1080):
            # Found on active DELL display (-1920, 0, 1920x1080) at (500, 500) -> (-960, 540)
            return '{"found": true, "x": 500, "y": 500, "label": "Pearl Primera"}'
        return '{"answer": "yes", "detail": "Fresh post-click panel visible."}'

    resolver = LiveTargetResolver(
        displays,
        display_bounds=compute_union_bounds(displays),
        get_latest_frame=lambda: composite_frame,
        get_active_display_frame=lambda: (active_frame, {"x": -1920, "y": 0, "width": 1920, "height": 1080}, "3"),
        ax_collector=lambda _d: [],
        vision_caller=fake_vision,
    )
    found = asyncio.run(resolver.resolve("Pearl Primera"))
    assert found is not None and found.display_id == "3"
    assert (-1920 <= found.x < 0) and (400 <= found.y <= 700)
    assert seen_sizes[0] == (1920, 1080)  # Grounded on sharp 1080p active display, NOT 388px composite!

    # Now verify fresh post-click capture refresh on LiveDesktopRuntimeBridge
    capture_count = [0]

    def fake_capture():
        capture_count[0] += 1
        im = Image.new("RGB", (320, 180), (capture_count[0] * 40, 0, 0))
        buf = BytesIO()
        im.save(buf, format="PNG")
        return {"data": base64.b64encode(buf.getvalue()).decode("ascii"), "mime_type": "image/png"}

    single_disp = (LiveDisplayOption("1", "Retina", 1512, 982, 0, 0, is_primary=True),)
    bridge = LiveDesktopRuntimeBridge(
        tool_executor=lambda _n, _a: {"ok": True},
        require_foreground_approval=False,
    )
    # Pre-seed an older backdrop frame
    bridge.annotation_state.update_backdrop_frame(Image.new("RGB", (320, 180), (1, 1, 1)))
    ex = bridge._build_pinned_executor(SimpleNamespace(desktop_control=True, displays=single_disp), capture_fn=fake_capture)
    # Run a mutating click -> marks last_mutating_t newer than backdrop
    asyncio.run(ex("click", {"norm_x": 0.5, "norm_y": 0.5}))
    # Patch vision caller on the bridge's internal resolver via closure check: capture_fn is invoked when check() runs
    from unittest.mock import AsyncMock, patch
    with patch("distr.core.agent.services.live.target_resolver._call_configured_vision_model", AsyncMock(return_value='{"answer":"yes","detail":"updated"}')):
        chk = asyncio.run(ex("check", {"question": "Did the panel open?"}))
    assert chk["ok"] is True and chk["answer"] == "yes"
    assert capture_count[0] == 1  # Fresh post-click frame was captured on demand!


def test_unified_annotations_no_duplicate_center_ghost_on_run_live_desktop():
    """run_live_desktop + wrapped_executor draws semantic annotate_screen once with zero (0.5, 0.5) ghost."""
    from distr.core.agent.services.s2s.desktop import run_live_desktop
    from distr.core.agent.services.s2s.gemini_live_duplex import LiveDuplexEvent

    displays = _displays()
    resolver = LiveTargetResolver(
        displays,
        display_bounds=compute_union_bounds(displays),
        ax_collector=lambda _d: [
            AXElement(role="AXLink", label="LP ES-6 Cowbell", x=1200, y=350, width=180, height=30, display_id="1", is_frontmost=True)
        ],
    )
    bridge = LiveDesktopRuntimeBridge(
        require_foreground_approval=False,
        background_only_pointer=True,
        target_resolver=resolver,
        overlay_factory=lambda state, **kw: None,
    )
    ex = bridge._build_pinned_executor(SimpleNamespace(desktop_control=True, displays=displays))
    assert getattr(ex, "_handles_annotations", False) is True

    async def scenario():
        q: asyncio.Queue = asyncio.Queue()

        class FakeSession:
            async def connect(self):
                q.put_nowait(LiveDuplexEvent("created", {}))
            async def send_audio_pcm(self, _pcm): pass
            async def send_video_frame(self, _img): pass
            async def send_tool_result(self, call_id, _name, _res, *, is_error=False):
                if call_id == "ann-1":
                    q.put_nowait(LiveDuplexEvent("stop_command", {"text": "stop"}))
            async def events(self):
                while True:
                    ev = await q.get()
                    if ev is None:
                        return
                    yield ev
            async def close(self):
                q.put_nowait(None)

        async def mic():
            yield b"\x00\x00" * 16
            while True:
                await asyncio.sleep(0.1)

        q.put_nowait(LiveDuplexEvent("tool_call", {
            "call_id": "ann-1",
            "name": "annotate_screen",
            "arguments": {"kind": "arrow", "target": "LP ES-6 Cowbell", "text": "Best pick"},
        }))
        seen_counts: list[tuple[int, list[tuple[str, int, int]]]] = []

        def on_ev(ev):
            if ev.kind == "action_executed" and ev.data.get("name") == "annotate_screen":
                items = bridge.annotation_state.active()
                seen_counts.append((len(items), [(it.kind, it.x2, it.y2) for it in items]))

        await asyncio.wait_for(
            run_live_desktop(
                FakeSession(),
                audio=mic(),
                on_event=on_ev,
                allow_desktop_control=True,
                tool_executor=ex,
                annotation_state=bridge.annotation_state,
                display_bounds=compute_union_bounds(displays),
            ),
            timeout=3.0,
        )
        assert seen_counts == [(1, [("arrow", 1200, 350)])]

    asyncio.run(scenario())


def test_window_control_allows_overhanging_window_centered_on_shared_display():
    """Windows slightly overhanging a display edge remain targetable if centered on a shared display."""
    from distr.core.agent.services.live.live_control import WindowControl

    shared = (LiveDisplayOption("1", "Retina", 1512, 982, 0, 0, is_primary=True),)
    fake_wins = [
        # Overhangs bottom edge by 24 px (982 + 24 = 1006), center (756, 515) is on display 1
        {"kCGWindowLayer": 0, "kCGWindowOwnerPID": 400, "kCGWindowNumber": 10, "kCGWindowOwnerName": "Brave Browser",
         "kCGWindowBounds": {"X": 20, "Y": 24, "Width": 1472, "Height": 982}},
        # Window centered on an unshared external monitor at x=2000 -> excluded
        {"kCGWindowLayer": 0, "kCGWindowOwnerPID": 401, "kCGWindowNumber": 11, "kCGWindowOwnerName": "Terminal",
         "kCGWindowBounds": {"X": 1600, "Y": 0, "Width": 1200, "Height": 800}},
    ]
    fake_q = SimpleNamespace(
        kCGWindowListOptionOnScreenOnly=1,
        kCGWindowListExcludeDesktopElements=2,
        CGWindowListCopyWindowInfo=lambda *_a: fake_wins,
    )
    ctrl = WindowControl(SimpleNamespace(_q=fake_q), shared)
    found = list(ctrl.windows())
    assert found == [((400, 10), "Brave Browser")]


def test_ax_single_click_prefers_parent_link_and_pressable_group_and_enables_web_ax():
    """Clicking child AXStaticText inside an AXLink presses the AXLink; <div onclick> AXGroup works too."""
    from distr.core.agent.services.live import target_resolver as tr
    from distr.core.agent.services.live.background_input import MacBackgroundInput

    tr._CHROMIUM_AX_ENABLED_PIDS.discard(777)
    set_attrs: list[tuple[str, Any]] = []
    pressed: list[str] = []

    web_area = {"id": "web", "AXRole": "AXWebArea", "actions": []}
    link_node = {"id": "link", "AXRole": "AXLink", "AXParent": web_area, "actions": ["AXPress"]}
    leaf_text = {"id": "span", "AXRole": "AXStaticText", "AXParent": link_node, "actions": ["AXPress"]}

    card_group = {"id": "card_div", "AXRole": "AXGroup", "AXParent": web_area, "actions": ["AXPress"]}
    card_img = {"id": "img", "AXRole": "AXImage", "AXParent": card_group, "actions": []}

    hit_target = [leaf_text]

    class FakeAS:
        @staticmethod
        def AXIsProcessTrusted():
            return True

        @staticmethod
        def AXUIElementCreateSystemWide():
            return "sys"

        @staticmethod
        def AXUIElementCreateApplication(pid):
            return {"id": f"app:{pid}"}

        @staticmethod
        def AXUIElementSetAttributeValue(el, attr, val):
            set_attrs.append((attr, val))
            return 0

        @staticmethod
        def AXUIElementCopyElementAtPosition(_sys, _x, _y, _out):
            return (0, hit_target[0])

        @staticmethod
        def AXUIElementGetPid(_el, _out):
            return (0, 777)

        @staticmethod
        def AXUIElementCopyAttributeValue(el, name, _out):
            if isinstance(el, dict) and name in el:
                return (0, el[name])
            return (-1, None)

        @staticmethod
        def AXUIElementCopyActionNames(el, _out):
            return (0, el.get("actions", []))

        @staticmethod
        def AXUIElementPerformAction(el, action):
            if action == "AXPress":
                pressed.append(el["id"])
                return 0
            return -1

    fake_q = SimpleNamespace(
        kCGWindowListOptionOnScreenOnly=1,
        kCGWindowListExcludeDesktopElements=2,
        kCGNullWindowID=0,
        CGWindowListCopyWindowInfo=lambda *_a: [
            {"kCGWindowLayer": 0, "kCGWindowOwnerPID": 777, "kCGWindowNumber": 88,
             "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 1200, "Height": 900}}
        ],
    )
    bg = MacBackgroundInput(ax_module=FakeAS, quartz_module=fake_q, enabled=True)
    bg.bound_window = (777, 88)

    # Case 1: leaf AXStaticText inside AXLink -> presses AXLink (and unlocks web AX)
    r1 = bg.click(200, 300, "click")
    assert r1["ok"] is True and r1["via"] == "ax-press" and r1["role"] == "AXLink"
    assert pressed == ["link"]
    assert ("AXManualAccessibility", True) in set_attrs

    # Case 2: leaf AXImage inside <div onclick> AXGroup -> presses AXGroup in pass 2
    pressed.clear()
    hit_target[0] = card_img
    r2 = bg.click(400, 500, "click")
    assert r2["ok"] is True and r2["via"] == "ax-press" and r2["role"] == "AXGroup"
    assert pressed == ["card_div"]


def test_vision_grounding_handles_think_blocks_normalized_coords_and_secondary_monitors():
    """Stage 2 strips <think> blocks, rescues 0..1 normalized floats, and falls through to crisp secondary monitor frames."""
    displays = _displays()
    active_img = Image.new("RGB", (1512, 982), (20, 20, 20))
    right_img = Image.new("RGB", (1920, 1080), (40, 40, 40))
    calls: list[tuple[int, int]] = []

    async def fake_vision(img, _prompt):
        calls.append(img.size)
        if img.size == (1512, 982):
            # Active monitor does not have it (even with a <think> block containing dummy JSON)
            return '<think>Checking {"found": true, "x": 100, "y": 100}... nope not here.</think>\n{"found": false}'
        # Secondary right monitor (display 5 at x=1512..3432) returns 0..1 normalized coords!
        return '<think>Found card on right screen</think>```json\n{"found": true, "x": 0.5, "y": 0.25, "label": "Pearl Cowbell"}\n```'

    resolver = LiveTargetResolver(
        displays,
        display_bounds=compute_union_bounds(displays),
        get_active_display_frame=lambda: (active_img, {"x": 0, "y": 0, "width": 1512, "height": 982}, "1"),
        get_other_display_frames=lambda exclude_did: [
            (right_img, {"x": 1512, "y": 0, "width": 1920, "height": 1080}, "5")
        ] if exclude_did == "1" else [],
        ax_collector=lambda _d: [],
        vision_caller=fake_vision,
    )
    found = asyncio.run(resolver.resolve("Pearl Cowbell"))
    assert found is not None
    assert found.display_id == "5"
    assert abs(found.x - (1512 + 960)) <= 2
    assert abs(found.y - 270) <= 2
    assert calls == [(1512, 982), (1920, 1080)]


def test_interrupt_preserves_backdrop_and_rich_overlay_shapes_named_colors_and_ids():
    """interrupt() keeps backdrop frame for check(); step/card/edge-arrow/element-box/named-colors/annotation_id work."""
    from PySide6.QtWidgets import QApplication
    from distr.gui.copilot_overlay import choose_annotation_contrast, create_qt_copilot_overlay

    # 1) Named semantic colors ("green", "red") preserve real hue instead of collapsing to white
    dark_img = Image.new("RGB", (200, 200), (10, 12, 18))
    light_img = Image.new("RGB", (200, 200), (248, 250, 252))
    st_dark = choose_annotation_contrast(dark_img, norm_x=0.5, norm_y=0.5, semantic_color="green")
    st_light = choose_annotation_contrast(light_img, norm_x=0.5, norm_y=0.5, semantic_color="green")
    assert st_dark.border_color == "#15803d"
    assert st_light.border_color == "#22c55e"

    # 2) interrupt() clears drawn items without wiping _backdrop_image
    displays = (LiveDisplayOption("1", "Retina", 1512, 982, 0, 0, is_primary=True),)
    resolver = LiveTargetResolver(
        displays,
        display_bounds={"x": 0, "y": 0, "width": 1512, "height": 982},
        ax_collector=lambda _d: [
            # Top-left browser tab near y=22, x=48 -> arrow tail must flip inside screen (>0)
            AXElement(role="AXTab", label="Pro Silva Tab", x=48, y=22, width=140, height=28, display_id="1", is_frontmost=True),
            # Large product card -> box must size to actual element width/height (+14/+12)
            AXElement(role="AXLink", label="LP Cowbell Card", x=600, y=500, width=260, height=320, display_id="1", is_frontmost=True),
        ],
    )
    bridge = LiveDesktopRuntimeBridge(
        require_foreground_approval=False,
        background_only_pointer=True,
        target_resolver=resolver,
        overlay_factory=lambda state, **kw: None,
    )
    bridge.annotation_state.update_backdrop_frame(light_img, display_bounds={"x": 0, "y": 0, "width": 1512, "height": 982})
    ex = bridge._build_pinned_executor(SimpleNamespace(desktop_control=True, displays=displays))

    # Draw edge arrow + real-sized box + step badge + explanation card + zero-coord point
    asyncio.run(ex("annotate_screen", {"kind": "arrow", "target": "Pro Silva Tab", "text": "Open tab", "color": "cyan", "annotation_id": "a1"}))
    asyncio.run(ex("annotate_screen", {"kind": "box", "target": "LP Cowbell Card", "text": "Top pick", "color": "green", "annotation_id": "b1"}))
    # Replacing b1 with updated text keeps count stable instead of stacking duplicates
    asyncio.run(ex("annotate_screen", {"kind": "box", "target": "LP Cowbell Card", "text": "Best value", "color": "green", "annotation_id": "b1"}))
    asyncio.run(ex("annotate_screen", {"kind": "step", "step": 1, "target": "Pro Silva Tab", "text": "Click here", "annotation_id": "s1"}))
    asyncio.run(ex("annotate_screen", {"kind": "card", "norm_x": 0.0, "norm_y": 0.0, "text": "Brushed steel 4.6 stars\nDeep salsa tone", "annotation_id": "c1"}))

    items = {it.annotation_id: it for it in bridge.annotation_state.active()}
    assert set(items.keys()) == {"a1", "b1", "s1", "c1"}
    # Edge arrow tail flipped inside monitor bounds (x > 48, y > 22)
    assert items["a1"].x > 48 and items["a1"].y > 22 and (items["a1"].x2, items["a1"].y2) == (48, 22)
    # Box sized to real 260x320 card (+14/+12)
    assert (items["b1"].w, items["b1"].h) == (274, 332) and items["b1"].label == "Best value"
    # norm_x=0.0, norm_y=0.0 preserved as (0, 0) instead of 0.5 fallback
    assert (items["c1"].x, items["c1"].y) == (0, 0)

    # Paint all 4 shapes (arrow, box, step badge, card) via real QPainter
    app = QApplication.instance() or QApplication([])
    ov = create_qt_copilot_overlay(bridge.annotation_state, display_bounds={"x": 0, "y": 0, "width": 1512, "height": 982})
    try:
        ov.show()
        app.processEvents()
        pix = ov.grab()
        assert not pix.isNull()
    finally:
        ov.close()
        app.processEvents()

    # Selective clear_annotations(annotation_id="b1") removes only b1
    asyncio.run(ex("clear_annotations", {"annotation_id": "b1"}))
    assert {it.annotation_id for it in bridge.annotation_state.active()} == {"a1", "s1", "c1"}

    # interrupt() clears remaining annotations WITHOUT wiping _backdrop_image
    bridge.interrupt("test_interrupt")
    assert bridge.annotation_state.active() == []
    assert bridge.annotation_state._backdrop_image is light_img


def test_post_macos_keys_without_pid_tags_decisions_event_tag(monkeypatch):
    """Foreground _post_macos_keys(pid=None) tags events with DECISIONS_EVENT_TAG so Esc never self-triggers double_escape."""
    import sys
    from distr.core.agent.services.live import gemini_live_desktop as g
    from distr.core.agent.services.live.background_input import DECISIONS_EVENT_TAG
    from distr.core.agent.services.live.input_monitor import ESCAPE_KEYCODE, LiveKeyboardMonitor

    posted_tags: list[tuple[int, int]] = []

    class FakeQuartz:
        kCGEventFlagMaskCommand = 1 << 20
        kCGEventFlagMaskControl = 1 << 18
        kCGEventFlagMaskAlternate = 1 << 19
        kCGEventFlagMaskShift = 1 << 17
        kCGEventFlagMaskSecondaryFn = 1 << 23
        kCGEventSourceStatePrivate = 0
        kCGEventSourceStateHIDSystemState = 1
        kCGEventSourceUserData = 42
        kCGHIDEventTap = 0

        @staticmethod
        def CGEventSourceCreate(_state):
            return {"src": True}

        @staticmethod
        def CGEventSourceSetUserData(src, tag):
            src["tag"] = tag

        @staticmethod
        def CGEventCreateKeyboardEvent(_src, keycode, down):
            return {"keycode": keycode, "down": down, "fields": {}}

        @staticmethod
        def CGEventKeyboardSetUnicodeString(ev, _n, s):
            ev["str"] = s

        @staticmethod
        def CGEventSetFlags(ev, flags):
            ev["flags"] = flags

        @staticmethod
        def CGEventSetIntegerValueField(ev, field, val):
            ev["fields"][field] = val

        @staticmethod
        def CGEventPost(_tap, ev):
            posted_tags.append((ev["keycode"], ev["fields"].get(42, 0)))

    monkeypatch.setitem(sys.modules, "Quartz", FakeQuartz)
    g._post_macos_keys([], ["escape", "escape"], pid=None)
    assert posted_tags and all(tag == DECISIONS_EVENT_TAG for _, tag in posted_tags)

    stopped = []
    mon = LiveKeyboardMonitor(
        on_double_escape=lambda: stopped.append(True),
        on_user_key=lambda _r: None,
        agent_keyboard_busy=lambda: False,
        agent_acting=lambda: True,
    )
    for idx, (code, tag) in enumerate(posted_tags):
        if idx % 2 == 0:  # key-downs
            assert mon.handle_key_down(ESCAPE_KEYCODE, user_data=tag, t=10.0 + idx * 0.05) == "ignored_injected"
    assert stopped == []

