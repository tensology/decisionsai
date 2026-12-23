"""Tests for Set-of-Mark badges (Lock-On Pillar B): badge rendering, registry, parser, and live resolution.

Covers:
- ``render_index_badges`` draws numbered markers on a copy without mutating the source frame.
- ``BadgeRegistry`` publish/lookup/revision/staleness semantics.
- ``parse_act_line`` badge syntax ("click #7", "double #3", "scroll #4 down").
- ``LiveDesktopRuntimeBridge`` executor resolving ``click(badge=N)`` -> exact desktop point,
  target verified flags and provenance; stale/unknown badges are refused.
- ``_make_badge_preparer`` indexing a frame (AX-only run), publishing it to the registry and
  returning the badged image.
- ``run_live_desktop`` sends the badge_preparer output as the streamed video frame.
"""

from __future__ import annotations

import asyncio
import base64
from io import BytesIO
from types import SimpleNamespace

from PIL import Image
import pytest

from distr.core.agent.services.live.screen_index import (
    BadgeRegistry,
    build_screen_index,
    render_index_badges,
)
from distr.core.agent.services.live.target_resolver import AXElement, LiveTargetResolver, parse_act_line
from distr.gui.oracle.live_panel import LiveDisplayOption


def _displays():
    return (
        LiveDisplayOption("3", "DELL S2421HN", 1920, 1080, -1920, 0, is_primary=False),
        LiveDisplayOption("1", "Built-in Retina", 1512, 982, 0, 0, is_primary=True),
    )


def _index():
    ax = [
        AXElement(role="AXButton", label="Save", x=300, y=40, width=80, height=28, display_id="1", owner="Brave Browser", tree_path="Brave > AXButton['Save']"),
        AXElement(role="AXTab", label="Pro Silva Cowbell - YouTube", x=500, y=40, width=140, height=28, display_id="1", owner="Brave Browser", tree_path="Brave > AXTab['Pro Silva Cowbell - YouTube']"),
        AXElement(role="AXRow", label="Ster-Kinekor Happy Birthday!", x=400, y=260, width=400, height=40, display_id="1", owner="Brave Browser", tree_path="Brave > AXRow"),
    ]
    return build_screen_index(ax_elements=ax, display_id="1")


# ---------------------------------------------------------------------------
# 1. Badge rendering
# ---------------------------------------------------------------------------


def test_render_index_badges_draws_numbered_markers_on_a_copy_without_mutating_source():
    idx = _index()
    bounds = {"x": 0, "y": 0, "width": 1512, "height": 982}
    image = Image.new("RGB", (756, 491), (30, 34, 44))  # half-scale stream frame
    original_pixels = image.tobytes()

    out = render_index_badges(image, idx, image_bounds=bounds)
    assert out is not image
    assert image.tobytes() == original_pixels  # source never mutated
    assert out.size == image.size
    assert out.tobytes() != original_pixels  # badges were actually painted

    # The badge for object 1 ("Save" at desktop 300,40 → object left edge = 260, y=40)
    # maps to image px ((260-0)*0.5, 40*0.5) = (130, 20). The dark numeral sits at the
    # centre of the yellow disc, so sample the disc ring just left of it.
    ring = [out.getpixel((x, y)) for x in range(122, 139) for y in range(12, 29)]
    assert any(p[0] > 200 and p[1] > 150 and p[2] < 120 for p in ring), "badge fill not painted"

    # max_badges caps how many markers are drawn: with 1, the badge for the bottom row
    # (object at desktop y=260 → image y=130) is NOT painted.
    one = render_index_badges(image, idx, image_bounds=bounds, max_badges=1)
    row_ring = [one.getpixel((x, y)) for x in range(94, 107) for y in range(124, 137)]
    assert not any(p[0] > 200 and p[1] > 150 and p[2] < 120 for p in row_ring)
    # ...while the full render does paint the bottom row badge.
    full_row_ring = [out.getpixel((x, y)) for x in range(94, 107) for y in range(124, 137)]
    assert any(p[0] > 200 and p[1] > 150 and p[2] < 120 for p in full_row_ring)


def test_render_index_badges_returns_image_unchanged_without_bounds():
    idx = build_screen_index(ax_elements=[AXElement(role="AXButton", label="Save", x=10, y=10, width=20, height=20)], display_id="1")
    image = Image.new("RGB", (200, 120), (10, 10, 10))
    before = image.tobytes()
    out = render_index_badges(image, idx)  # no index bounds, no image_bounds
    assert out is image
    assert out.tobytes() == before


# ---------------------------------------------------------------------------
# 2. Badge registry
# ---------------------------------------------------------------------------


def test_badge_registry_publish_lookup_revision_and_staleness():
    reg = BadgeRegistry(max_age_s=30.0)
    assert reg.current() is None
    assert reg.lookup(1) is None

    idx = _index()
    rev1 = reg.publish(idx)
    assert rev1 == 1
    cur = reg.current()
    assert cur is not None and cur[0] is idx and cur[1] == 1

    hit = reg.lookup(1)
    assert hit is not None
    obj, rev = hit
    assert obj.label == "Save" and obj.role == "AXButton"
    assert rev == 1
    assert idx.revision == 1

    # String / "#N" forms accepted; unknown numbers and junk refused.
    assert reg.lookup("#2")[0].label.startswith("Pro Silva")
    assert reg.lookup("3") is not None
    assert reg.lookup(99) is None
    assert reg.lookup("abc") is None
    assert reg.lookup(None) is None

    # Republishing bumps the revision.
    rev2 = reg.publish(_index())
    assert rev2 == 2
    assert reg.current()[1] == 2

    # Fresh beyond max_age_s → refused (stale badge can never click a moved target).
    reg._published_at -= 60.0
    assert reg.lookup(1) is None
    assert reg.lookup(1, max_age_s=120.0) is not None

    reg.clear()
    assert reg.current() is None
    assert reg.lookup(1, max_age_s=10_000.0) is None


# ---------------------------------------------------------------------------
# 3. parse_act_line badge syntax
# ---------------------------------------------------------------------------


def test_parse_act_line_badge_forms():
    assert parse_act_line("click #7") == ("click", {"action": "click", "badge": 7})
    assert parse_act_line("double #3") == ("click", {"action": "double_click", "badge": 3})
    assert parse_act_line("right #12") == ("click", {"action": "right_click", "badge": 12})
    assert parse_act_line("right_click badge=5") == ("click", {"action": "right_click", "badge": 5})
    assert parse_act_line("click badge 5") == ("click", {"action": "click", "badge": 5})
    assert parse_act_line("hold on") is None
    # Badge does not consume the scroll amount; existing forms are unchanged.
    assert parse_act_line("scroll #4 down") == ("scroll", {"direction": "down", "amount": 3, "badge": 4})
    assert parse_act_line("scroll #4 down 2") == ("scroll", {"direction": "down", "amount": 2, "badge": 4})
    assert parse_act_line('click @"Save"') == ("click", {"action": "click", "target": "Save"})
    assert parse_act_line("click 0.5 0.2") == ("click", {"action": "click", "norm_x": 0.5, "norm_y": 0.2})


# ---------------------------------------------------------------------------
# 4. Runtime executor resolves badges to exact desktop points
# ---------------------------------------------------------------------------


def _bridge_with_badges():
    from distr.gui.oracle.live_runtime import LiveDesktopRuntimeBridge

    displays = _displays()
    executed: list[tuple[str, dict]] = []
    resolver = LiveTargetResolver(
        displays,
        display_bounds={"x": -1920, "y": 0, "width": 3432, "height": 982},
        ax_collector=lambda _d: [],
    )
    bridge = LiveDesktopRuntimeBridge(
        tool_executor=lambda name, args: executed.append((name, dict(args))) or {"ok": True},
        require_foreground_approval=False,
        target_resolver=resolver,
    )
    ex = bridge._build_pinned_executor(SimpleNamespace(desktop_control=True, displays=displays))
    return bridge, ex, executed


def test_runtime_executor_resolves_badge_to_exact_desktop_point_and_verified_target():
    bridge, ex, executed = _bridge_with_badges()
    idx = _index()
    bridge._badge_registry.publish(idx)

    asyncio.run(ex("click", {"badge": 1}))
    assert [n for n, _ in executed] == ["click"]
    args = executed[0][1]
    # Resolved from the indexed object's real bounds at native desktop points.
    assert (args["x"], args["y"]) == (300, 40)
    assert args["display_id"] == "1"
    assert args["badge"] == 1
    assert args["verified_target"] == "Save"
    assert args["target_verified"] is True
    assert args["norm_x"] == pytest.approx(300 / 1512, rel=1e-6)
    assert args["norm_y"] == pytest.approx(40 / 982, rel=1e-6)

    # Badge on the secondary display maps into that display's own coordinates.
    idx2 = build_screen_index(
        ax_elements=[AXElement(role="AXTab", label="Mail", x=-1000, y=200, width=80, height=24, display_id="3", owner="Brave Browser")],
        display_id="3",
    )
    bridge._badge_registry.publish(idx2)
    asyncio.run(ex("click", {"badge": 1}))
    args2 = executed[-1][1]
    assert args2["display_id"] == "3"
    assert (args2["x"], args2["y"]) == (-1000, 200)


def test_runtime_executor_refuses_unknown_and_stale_badges():
    bridge, ex, executed = _bridge_with_badges()
    # No index published yet.
    miss = asyncio.run(ex("click", {"badge": 7}))
    assert miss["ok"] is False and miss["reason"] == "badge_not_found"
    assert executed == []

    idx = _index()
    bridge._badge_registry.publish(idx)
    unknown = asyncio.run(ex("click", {"badge": 99}))
    assert unknown["ok"] is False and unknown["reason"] == "badge_not_found"

    bridge._badge_registry._published_at -= 120.0
    stale = asyncio.run(ex("click", {"badge": 1}))
    assert stale["ok"] is False and stale["reason"] == "badge_not_found"
    assert executed == []


def test_runtime_executor_supports_badge_in_act_lines():
    bridge, ex, executed = _bridge_with_badges()
    bridge._badge_registry.publish(_index())
    res = asyncio.run(ex("act", {"lines": ["click #1"]}))
    assert res["ok"] is True
    assert [n for n, _ in executed] == ["click"]
    assert (executed[0][1]["x"], executed[0][1]["y"]) == (300, 40)


# ---------------------------------------------------------------------------
# 5. Badge preparer + run_live_desktop frame hook
# ---------------------------------------------------------------------------


def test_badge_preparer_indexes_frame_publishes_registry_and_returns_badged_copy(monkeypatch):
    from distr.gui.oracle.live_runtime import LiveDesktopRuntimeBridge

    displays = _displays()
    bounds = {"x": -1920, "y": 0, "width": 3432, "height": 982}
    ax_els = [
        AXElement(role="AXButton", label="Publish Now", x=800, y=510, width=160, height=40, display_id="1", owner="Brave Browser", tree_path="t"),
    ]
    resolver = LiveTargetResolver(displays, display_bounds=bounds, ax_collector=lambda _d: ax_els)
    bridge = LiveDesktopRuntimeBridge(tool_executor=lambda _n, _a: {"ok": True}, target_resolver=resolver)
    bridge._target_resolver = resolver  # as _build_pinned_executor normally stashes it

    monkeypatch.setattr(
        "distr.core.agent.services.live.ane_grounder.is_ane_grounder_available",
        lambda: False,
    )

    preparer = bridge._make_badge_preparer(displays, bounds)
    frame = Image.new("RGB", (858, 246), (30, 34, 44))
    before = frame.tobytes()

    out = preparer(frame, bounds)
    assert out is not None and out.size == frame.size
    assert frame.tobytes() == before  # clean frame untouched
    assert out.tobytes() != before  # badges painted

    hit = bridge._badge_registry.lookup(1)
    assert hit is not None
    obj, rev = hit
    assert obj.label == "Publish Now" and obj.source == "ax"
    assert obj.x == 800 and obj.y == 510
    assert rev >= 1


def test_run_live_desktop_sends_badged_frame_from_preparer():
    from distr.core.agent.services.s2s.desktop import run_live_desktop
    from distr.core.agent.services.s2s.gemini_live_duplex import LiveDuplexEvent

    class FakeSocket:
        def __init__(self) -> None:
            self.q: asyncio.Queue = asyncio.Queue()
            self.frames: list = []
            self.closed = False

        async def connect(self) -> None:
            self.q.put_nowait(LiveDuplexEvent("created", {"interaction_id": "s-1"}))

        async def send_video_frame(self, img, *, force: bool = False) -> bool:
            self.frames.append(img)
            return True

        async def send_audio_pcm(self, _pcm: bytes) -> None:
            return None

        async def send_tool_result(self, *_a, **_k) -> None:
            return None

        async def events(self):
            while not self.closed:
                item = await self.q.get()
                if item is None:
                    return
                yield item

        async def close(self) -> None:
            self.closed = True
            self.q.put_nowait(None)

    async def scenario():
        sock = FakeSocket()
        stop_ev = asyncio.Event()
        preparer_calls: list = []

        def cap():
            im = Image.new("RGB", (320, 200), (20, 30, 40))
            buf = BytesIO()
            im.save(buf, format="PNG")
            return {"data": base64.b64encode(buf.getvalue()).decode("ascii"), "secure_rects": []}

        def preparer(img, bounds):
            preparer_calls.append((img.size, dict(bounds or {})))
            marked = img.copy()
            marked.putpixel((5, 5), (255, 0, 0))
            return marked

        async def driver():
            for _ in range(300):
                if sock.frames:
                    break
                await asyncio.sleep(0.01)
            stop_ev.set()

        drv = asyncio.create_task(driver())
        await asyncio.wait_for(
            run_live_desktop(
                sock,
                capture=cap,
                on_event=lambda _e: None,
                interval=1.0,
                display_bounds={"x": 0, "y": 0, "width": 160, "height": 100},
                badge_preparer=preparer,
                stop_signal=stop_ev,
            ),
            timeout=6,
        )
        await drv
        assert preparer_calls, "badge_preparer should run for each prepared frame"
        assert sock.frames, "the badged frame should be sent to the session"
        assert sock.frames[0].getpixel((5, 5)) == (255, 0, 0)

    asyncio.run(scenario())
