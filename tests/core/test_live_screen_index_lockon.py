"""Tests for the Lock-On Phase 1 local Screen Index + pre-click hit-test lock.

Covers:
- ``build_screen_index`` fusing AX elements + Apple Vision OCR boxes (merge,
  dedupe, stable ids, numbered reading order) with zero cloud calls.
- ``ScreenIndex.find`` / ``.at`` / ``.badges``.
- ``hit_test_point`` reading AX attributes, ancestor chain, pid/owner and bbox
  from an injected fake ApplicationServices module.
- ``lock_on_object`` matched / re-aimed / unverified / mismatch outcomes.
- ``BaseJumpActuator`` wiring: a resolved target whose centre misses the AX
  hit-test is re-aimed inside its own bounds before the click is dispatched,
  and the lock record is attached to the step result.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from distr.core.agent.services.live.screen_index import (
    HitElement,
    ScreenIndex,
    ScreenObject,
    build_screen_index,
    hit_matches_object,
    hit_test_point,
    lock_on_object,
    lock_resolved_target,
)
from distr.core.agent.services.live.target_resolver import AXElement, ResolvedTarget


# ---------------------------------------------------------------------------
# Heplers: fake macOS AX modules for hit_test_point
# ---------------------------------------------------------------------------


class _FakeNode:
    def __init__(self, attrs: dict[str, Any], parent: "_FakeNode | None" = None) -> None:
        self.attrs = dict(attrs)
        self.parent = parent


class _FakeQuartz:
    kAXValueCGPointType = 0
    kAXValueCGSizeType = 1

    @staticmethod
    def AXValueGetValue(val: Any, typ: Any, _out: Any) -> tuple[bool, Any]:
        return True, val[1]


class _FakeAS:
    """Minimal ApplicationServices stand-in: maps (x, y) → AX node."""

    def __init__(self, nodes_by_point: dict[tuple[int, int], _FakeNode]) -> None:
        self.nodes_by_point = dict(nodes_by_point)
        self.calls = 0

    def AXIsProcessTrusted(self) -> bool:
        return True

    def AXUIElementCreateSystemWide(self) -> str:
        return "system-wide"

    def AXUIElementCopyElementAtPosition(self, sys_el: Any, x: float, y: float, _out: Any):
        self.calls += 1
        node = self.nodes_by_point.get((int(x), int(y)))
        return (0, node) if node is not None else (1, None)

    def AXUIElementCopyAttributeValue(self, node: Any, name: str, _out: Any):
        if name == "AXParent":
            return (0, node.parent) if node.parent is not None else (1, None)
        if name in node.attrs:
            return (0, node.attrs[name])
        return (1, None)

    def AXUIElementGetPid(self, node: Any, _out: Any):
        return (0, int(node.attrs.get("_pid", 0)))


def _node(
    role: str,
    *,
    title: str | None = None,
    desc: str | None = None,
    value: Any = None,
    parent: _FakeNode | None = None,
    rect: tuple[int, int, int, int] | None = None,
    pid: int = 0,
) -> _FakeNode:
    attrs: dict[str, Any] = {"AXRole": role, "_pid": pid}
    if title is not None:
        attrs["AXTitle"] = title
    if desc is not None:
        attrs["AXDescription"] = desc
    if value is not None:
        attrs["AXValue"] = value
    if rect is not None:
        rx, ry, rw, rh = rect
        attrs["AXPosition"] = ("point", SimpleNamespace(x=rx, y=ry))
        attrs["AXSize"] = ("size", SimpleNamespace(width=rw, height=rh))
    return _FakeNode(attrs, parent=parent)


class _FakeAppKit:
    class NSRunningApplication:
        @staticmethod
        def runningApplicationWithProcessIdentifier_(pid: int):
            return SimpleNamespace(localizedName=lambda: "Brave Browser")


def _ax(role: str, label: str, x: int, y: int, w: int, h: int, *, owner: str = "Safari") -> AXElement:
    return AXElement(
        role=role,
        label=label,
        x=x,
        y=y,
        width=w,
        height=h,
        display_id="1",
        owner=owner,
        tree_path=f"{owner} > {role}[{label!r}]",
    )


# ---------------------------------------------------------------------------
# 1. Screen Index build
# ---------------------------------------------------------------------------


def test_build_screen_index_fuses_ax_and_ocr_boxes_with_stable_ids():
    ax_elements = [
        _ax("AXButton", "Publish Now", 800, 510, 160, 40),
        # Icon-only AX button (no label): kept and labelled from the OCR box inside it.
        _ax("AXButton", "", 100, 100, 30, 30),
        # Unlabelled non-interactive container: not indexed.
        _ax("AXGroup", "", 400, 400, 300, 200),
        # Native static text already carrying a label.
        _ax("AXStaticText", "Inbox", 460, 120, 120, 40),
    ]
    bounds = {"x": 0, "y": 0, "width": 1512, "height": 982}
    ocr_boxes = [
        # Duplicate of the labelled AX button → merged/ignored, all AX survives.
        {"text": "Publish Now", "x": 750 / 1512, "y": 500 / 982, "w": 100 / 1512, "h": 20 / 982, "confidence": 0.99},
        # Adopted as the label for the unlabelled icon AXButton.
        {"text": "Search", "x": 92 / 1512, "y": 94 / 982, "w": 16 / 1512, "h": 10 / 982, "confidence": 0.97},
        # Not inside any AX element → standalone OCR object.
        {"text": "Changelog", "x": 300 / 1512, "y": 400 / 982, "w": 120 / 1512, "h": 40 / 982, "confidence": 0.96},
        # Empty text → ignored.
        {"text": "  ", "x": 0.1, "y": 0.1, "w": 0.05, "h": 0.03, "confidence": 0.5},
    ]

    idx = build_screen_index(
        ax_elements=ax_elements,
        ocr_boxes=ocr_boxes,
        image_bounds=bounds,
        display_id="1",
    )
    assert isinstance(idx, ScreenIndex)
    labels = [(o.source, o.role, o.label) for o in idx]
    assert ("ax", "AXButton", "Publish Now") in labels
    assert ("ax", "AXButton", "Search") in labels  # OCR label adopted into the icon button
    assert ("ax", "AXStaticText", "Inbox") in labels
    assert ("ocr", "AXStaticText", "Changelog") in labels
    # The Publish Now OCR box did not create a duplicate standalone object.
    assert sum(1 for o in idx if o.label == "Publish Now") == 1
    # Unlabelled container filtered out.
    assert not any(o.role == "AXGroup" for o in idx)
    # Every object has a deterministic id and a 1..N reading-order index.
    assert [o.index for o in idx] == list(range(1, len(idx) + 1))
    assert all(o.id for o in idx)
    # Rebuilding the same screen yields the same ids (stable across rebuilds).
    idx2 = build_screen_index(ax_elements=ax_elements, ocr_boxes=ocr_boxes, image_bounds=bounds, display_id="1")
    assert [o.id for o in idx] == [o.id for o in idx2]
    # Reading order: top-to-bottom, left-to-right within a 12px band.
    ys = [o.y for o in idx]
    assert ys == sorted(ys)
    # OCR box geometry mapped into desktop points (centre 360..420 x, 420 y).
    changelog = next(o for o in idx if o.label == "Changelog")
    assert 350 <= changelog.x <= 420 and 410 <= changelog.y <= 430
    assert changelog.width > 100 and 30 <= changelog.height <= 45


def test_screen_index_find_at_badges_and_payload():
    ax_elements = [
        _ax("AXButton", "Publish Now", 800, 510, 160, 40),
        _ax("AXRow", "Downloads folder", 240, 180, 160, 26),
        _ax("AXTextField", "Search mail", 700, 140, 280, 32),
    ]
    idx = build_screen_index(ax_elements=ax_elements, display_id="1")

    hits = idx.find("publish now button")
    assert hits and hits[0][0].label == "Publish Now"
    assert hits[0][1] >= 0.99

    # Role hint bonus: "search field" prefers the AXTextField.
    field_hits = idx.find("search field")
    assert field_hits and field_hits[0][0].role == "AXTextField"

    assert idx.find("nonexistent zebra") == []

    # .at(point) returns the smallest containing object.
    outer = _ax("AXRow", "Big row", 500, 200, 600, 80)
    inner = _ax("AXButton", "Inner", 500, 200, 80, 30)
    idx2 = build_screen_index(ax_elements=[outer, inner], display_id="1")
    at = idx2.at(500, 200)
    assert at is not None and at.role == "AXButton" and at.label == "Inner"

    # badges() is numbered and carries labels/bounds.
    badges = idx.badges()
    assert len(badges) == len(idx)
    assert {"index", "id", "label", "role", "bounds", "display_id", "source"} <= set(badges[0])

    payload = idx.to_payload()
    assert payload["object_count"] == len(idx)
    assert payload["bounds"] is None
    json.dumps(payload)  # JSON-serializable for the diagnostics recorder

    # get() / get_by_index() round-trip.
    first = idx.objects[0]
    assert idx.get(first.id) is first
    assert idx.get_by_index(first.index) is first
    assert idx.get("nope") is None


# ---------------------------------------------------------------------------
# 2. hit_test_point
# ---------------------------------------------------------------------------


def test_hit_test_point_reads_ax_attributes_ancestors_owner_and_bbox():
    parent = _node("AXButton", title="Save", rect=(100, 50, 80, 30), pid=4242)
    child = _node("AXStaticText", value="Save", parent=parent, rect=(120, 60, 40, 12), pid=4242)
    grandparent = _node("AXGroup", title="Toolbar", parent=None, pid=4242)
    parent.parent = grandparent

    as_mod = _FakeAS({(130, 70): child})
    hit = hit_test_point(
        130,
        70,
        ax_module=as_mod,
        appkit_module=_FakeAppKit,
        quartz_module=_FakeQuartz,
    )
    assert hit is not None
    assert hit.role == "AXStaticText"
    assert hit.label == "Save"
    assert hit.owner == "Brave Browser"
    assert hit.pid == 4242
    # Bbox decoded to centre coordinates.
    assert (hit.x, hit.y, hit.width, hit.height) == (140, 66, 40, 12)
    # Ancestors climb to the owning button then the toolbar group.
    assert ("AXButton", "Save") in hit.ancestors
    assert ("AXGroup", "Toolbar") in hit.ancestors
    assert set(hit.all_labels()) == {"Save", "Toolbar"}

    # No element under the point → None.
    assert (
        hit_test_point(999, 999, ax_module=as_mod, appkit_module=_FakeAppKit, quartz_module=_FakeQuartz)
        is None
    )
    # Untrusted accessibility → None, no crash.
    as_mod.AXIsProcessTrusted = lambda: False  # type: ignore[attr-defined]
    assert hit_test_point(130, 70, ax_module=as_mod, appkit_module=_FakeAppKit, quartz_module=_FakeQuartz) is None


# ---------------------------------------------------------------------------
# 3. lock_on_object
# ---------------------------------------------------------------------------


def _obj(label: str = "Save", *, x: int = 200, y: int = 100, w: int = 80, h: int = 30, role: str = "AXButton", source: str = "ax") -> ScreenObject:
    return ScreenObject(id="t", index=1, role=role, label=label, x=x, y=y, width=w, height=h, display_id="1", source=source)


def test_lock_on_object_matched_at_centre_without_moving():
    obj = _obj("Save")
    Btn = HitElement(role="AXButton", label="Save", x=200, y=100, width=80, height=30)

    res = lock_on_object(obj, hit_test=lambda _x, _y: Btn)
    assert res.status == "matched"
    assert res.matched is True
    assert (res.x, res.y) == (200, 100)
    assert res.moved is False
    assert res.probes == 1
    assert res.identity_score >= 0.99
    d = res.to_dict()
    assert d["status"] == "matched" and d["hit"]["label"] == "Save"


def test_lock_on_object_reaims_when_centre_misses_and_probe_matches():
    obj = _obj("Save", x=200, y=100, w=80, h=30)
    wrong = HitElement(role="AXButton", label="Cancel", x=260, y=130, width=60, height=20)
    right = HitElement(role="AXButton", label="Save", x=200, y=100, width=80, height=30)

    seen: list[tuple[int, int]] = []

    def fake_hit(px: int, py: int):
        seen.append((px, py))
        if (px, py) == (200, 100):
            return wrong  # centre lands on the wrong control
        return right  # any inner lattice point hits the target

    res = lock_on_object(obj, hit_test=fake_hit, probe=True, max_probes=9)
    assert res.status == "matched"
    assert res.moved is True
    assert res.probes >= 2
    assert (res.x, res.y) != (200, 100)
    # Every probe stayed inside the target's own bounds.
    assert obj.contains(res.x, res.y, pad=1)
    assert res.original == (200, 100)
    assert seen[0] == (200, 100)
    # (0.5, 0.30) of left=160, top=85 → (200, 94)
    assert (res.x, res.y) == (200, 94)


def test_lock_on_object_reports_mismatch_and_keeps_original_point():
    obj = _obj("Save", x=200, y=100, w=80, h=30)
    other = HitElement(role="AXButton", label="Discard", x=260, y=130, width=60, height=20)

    res = lock_on_object(obj, hit_test=lambda _x, _y: other, probe=True, max_probes=5)
    assert res.status == "mismatch"
    assert res.matched is False
    assert (res.x, res.y) == (200, 100)  # never moves to the wrong element
    assert res.moved is False
    assert res.probes == 5
    assert res.hit is not None and res.hit.label == "Discard"
    assert "Discard" in res.detail


def test_lock_on_object_unverified_when_no_ax_under_point():
    obj = _obj("Save")
    calls: list[tuple[int, int]] = []

    def no_ax(px: int, py: int):
        calls.append((px, py))
        return None

    res = lock_on_object(obj, hit_test=no_ax, probe=True, max_probes=9)
    assert res.status == "unverified"
    assert (res.x, res.y) == (200, 100)
    assert res.probes == 1
    assert calls == [(200, 100)]  # no point burning more probes when AX is unavailable here


def test_hit_matches_object_accepts_child_text_and_ocr_label_in_container():
    btn = _obj("Save", role="AXButton")
    text_child = HitElement(role="AXStaticText", label="Save", x=200, y=100, width=40, height=14)
    assert hit_matches_object(btn, text_child)[0] is True

    # OCR object with a label, hit on an unlabeled control that contains the point.
    ocr_obj = _obj("Publish Now", role="AXStaticText", source="ocr", x=800, y=510, w=150, h=48)
    unlabeled_btn = HitElement(role="AXButton", label="", x=800, y=510, width=160, height=40)
    ok, score = hit_matches_object(ocr_obj, unlabeled_btn)
    assert ok is True and score >= 0.75

    # Different labelled control under the point → not a match.
    wrong = HitElement(role="AXButton", label="Cancel", x=880, y=510, width=60, height=30)
    assert hit_matches_object(ocr_obj, wrong)[0] is False
    assert hit_matches_object(ocr_obj, None) == (False, 0.0)


def test_lock_resolved_target_returns_info_and_corrected_point():
    found = ResolvedTarget(
        x=200,
        y=100,
        label="Save",
        via="vision",
        role="vision_grounded",
        display_id="1",
        width=80,
        height=30,
    )
    right = HitElement(role="AXButton", label="Save", x=200, y=100, width=80, height=30)
    wrong = HitElement(role="AXButton", label="Cancel", x=200, y=100, width=80, height=30)

    info, (x, y) = lock_resolved_target(found, hit_test=lambda px, py: wrong if (px, py) == (200, 100) else right)
    assert info["status"] == "matched"
    assert info["moved"] is True
    assert info["label"] == "Save"
    assert (x, y) != (200, 100)
    json.dumps(info)


# ---------------------------------------------------------------------------
# 4. BaseJumpActuator wiring: click is re-aimed before dispatch
# ---------------------------------------------------------------------------


def _make_frame(color=(32, 48, 72)):
    from PIL import Image

    return Image.new("RGB", (640, 360), color)


class _FakeBackgroundInput:
    def __init__(self, *, on_click=None, top_owner="Finder", target_win=(500, 11)):
        self.clicks: list[tuple[int, int, str]] = []
        self._on_click = on_click
        self.top_owner = top_owner
        self.target_win = target_win
        self.bound_window = None

    def available(self) -> bool:
        return True

    def window_at(self, x: int, y: int):
        return (self.target_win[0], self.target_win[1], 0, 0)

    def click(self, x: int, y: int, action: str = "click") -> dict[str, Any]:
        self.clicks.append((int(x), int(y), str(action)))
        if self._on_click is not None:
            self._on_click(int(x), int(y), str(action))
        return {"ok": True, "via": "pid-events", "moved_real_pointer": False}

    def scroll(self, x, y, direction="down", amount=3):
        return {"ok": True, "via": "pid-events", "moved_real_pointer": False}

    def keyboard(self, tool_name, args):
        return {"ok": True, "via": "ax-text", "text_verified": True}

    def type_text(self, *a, **kw):
        return {"ok": True, "via": "ax-text", "text_verified": True}

    def press_keys(self, *a, **kw):
        return {"ok": True, "via": "pid-events"}


def test_actuator_reaims_click_before_dispatch_and_records_lock(tmp_path, monkeypatch):
    from distr.core.agent.services.live.actuator import BaseJumpActuator
    from distr.gui.oracle.live_panel import LiveDisplayOption

    display = (LiveDisplayOption(display_id="1", name="Built-in Retina", width=1512, height=982, x=0, y=0, is_primary=True),)
    state = {"visual_step": 0}
    frames = [_make_frame((28, 36, 52)), _make_frame((80, 140, 210))]

    def _capture():
        return frames[min(state["visual_step"], len(frames) - 1)]

    bg = _FakeBackgroundInput(on_click=lambda *_: state.__setitem__("visual_step", 1))
    monkeypatch.setattr(
        "distr.core.agent.services.live.live_control.WindowControl.windows",
        lambda self: iter([((500, 11), "Finder")]),
    )
    monkeypatch.setattr(
        "distr.core.agent.services.live.live_control.WindowControl.signature",
        lambda self: None,
    )

    ax_items = [
        AXElement(
            role="AXRow",
            label="Downloads",
            x=240,
            y=180,
            width=160,
            height=26,
            display_id="1",
            owner="Finder",
            is_frontmost=True,
            tree_path="Finder > alex > AXRow['Downloads']",
        )
    ]
    wrong = HitElement(role="AXRow", label="Documents", x=120, y=180, width=160, height=26)
    right = HitElement(role="AXRow", label="Downloads", x=240, y=180, width=160, height=26)
    probes: list[tuple[int, int]] = []

    def fake_hit_test(px: int, py: int):
        probes.append((px, py))
        return wrong if (px, py) == (240, 180) else right

    actuator = BaseJumpActuator(
        displays=display,
        background_input=bg,
        frame_capturer=_capture,
        ax_collector=lambda _d: ax_items,
        foreground_inspector=lambda: {
            "frontmost_owner": "Finder",
            "window_title": "alex",
            "pid": 500,
            "modal_surface": "",
        },
        scroll_inspector=lambda _pid: {"scrollable": True, "can_scroll_down": True, "can_scroll_up": False},
        pointer_pos_fn=lambda: (900, 600),
        diagnostic_root_dir=tmp_path,
        hit_test_fn=fake_hit_test,
    )

    res = actuator.act_sync(
        run_id="run-lockon",
        goal={
            "verb": "click",
            "target": "Downloads folder in Finder",
            "success_condition": "Downloads row selected in Finder",
            "prohibited_actions": [],
        },
        step={"verb": "click", "target_query": "Downloads", "role_hint": "row"},
        verify_condition="Downloads row selected in Finder",
        request_frame=False,
    )

    assert res["ok"] is True
    assert res["targeting_source"] == "tree"
    # The click was re-aimed inside the target bounds before dispatch.
    assert probes[0] == (240, 180)
    assert len(bg.clicks) == 1
    clicked_x, clicked_y, _ = bg.clicks[0]
    assert (clicked_x, clicked_y) != (240, 180)
    assert 160 <= clicked_x <= 320 and 167 <= clicked_y <= 193
    # Lock record attached to the step result + telemetry is present.
    lock = res["lock"]
    assert lock["status"] == "matched"
    assert lock["moved"] is True
    assert lock["original_x"] == 240 and lock["original_y"] == 180
    assert lock["hit"]["label"] == "Downloads"
    assert lock["probes"] >= 2
    # The located target reflects the locked point.
    b = res["located_target"]["bounds"]
    assert b["center_x"] == clicked_x and b["center_y"] == clicked_y
    # The audit export also carries the lock record.
    export_path = actuator.export_run("run-lockon", tmp_path / "run-lockon.json")
    exported = json.loads(export_path.read_text(encoding="utf-8"))
    assert "run-lockon" in exported["run"]["run_id"]
    exported_str = json.dumps(exported)
    assert '"lock"' in exported_str and "matched" in exported_str


def test_actuator_keeps_original_point_when_lock_unverified(tmp_path, monkeypatch):
    from distr.core.agent.services.live.actuator import BaseJumpActuator
    from distr.gui.oracle.live_panel import LiveDisplayOption

    display = (LiveDisplayOption(display_id="1", name="Built-in Retina", width=1512, height=982, x=0, y=0, is_primary=True),)
    bg = _FakeBackgroundInput()
    monkeypatch.setattr(
        "distr.core.agent.services.live.live_control.WindowControl.windows",
        lambda self: iter([((500, 11), "Finder")]),
    )
    monkeypatch.setattr(
        "distr.core.agent.services.live.live_control.WindowControl.signature",
        lambda self: None,
    )
    ax_items = [
        AXElement(
            role="AXButton",
            label="Refresh",
            x=300,
            y=140,
            width=80,
            height=28,
            display_id="1",
            owner="Finder",
            is_frontmost=True,
            tree_path="Finder > alex > AXButton['Refresh']",
        )
    ]

    actuator = BaseJumpActuator(
        displays=display,
        background_input=bg,
        frame_capturer=lambda: _make_frame(),
        ax_collector=lambda _d: ax_items,
        foreground_inspector=lambda: {
            "frontmost_owner": "Finder",
            "window_title": "alex",
            "pid": 500,
            "modal_surface": "",
        },
        scroll_inspector=lambda _pid: {"scrollable": False, "can_scroll_down": False, "can_scroll_up": False},
        pointer_pos_fn=lambda: (900, 600),
        diagnostic_root_dir=tmp_path,
        hit_test_fn=lambda _x, _y: None,  # app exposes no AX under the point
    )

    res = actuator.act_sync(
        run_id="run-lockon-unverified",
        goal={"verb": "click", "target": "Refresh", "success_condition": "refreshed", "prohibited_actions": []},
        step={"verb": "click", "target_query": "Refresh"},
        verify_condition="refreshed",
        request_frame=False,
    )
    assert bg.clicks == [(300, 140, "click")]
    assert res["lock"]["status"] == "unverified"
    assert res["lock"]["moved"] is False


def test_index_from_frame_uses_local_ocr_grounder_and_display_union_bounds():
    from PIL import Image

    from distr.core.agent.services.live.screen_index import index_from_frame
    from distr.gui.oracle.live_panel import LiveDisplayOption

    displays = (
        LiveDisplayOption("3", "DELL S2421HN", 1920, 1080, -1920, 0, is_primary=False),
        LiveDisplayOption("1", "Built-in Retina", 1512, 982, 0, 0, is_primary=True),
    )
    frame = Image.new("RGB", (1920, 540), (24, 28, 38))

    class FakeGrounder:
        def __init__(self) -> None:
            self.calls: list[Any] = []

        def scan_image(self, img: Any, *, accurate: bool = False):
            self.calls.append((img.size, accurate))
            return (
                [
                    {"text": "Publish Now", "x": 0.25, "y": 0.30, "w": 0.05, "h": 0.04, "confidence": 0.98},
                ],
                12.5,
            )

    g = FakeGrounder()
    ax_elements = [
        _ax("AXTab", "Pro Silva Cowbell", 0, 40, 140, 28),
    ]
    idx = index_from_frame(
        frame,
        displays=displays,
        ax_elements=ax_elements,
        display_id="1",
        revision=7,
        ocr_grounder=g,
    )
    assert len(g.calls) == 1  # local OCR ran exactly once on the frame
    assert idx.revision == 7
    # Union across the two displays: x=-1920, y=0, width=3432, height=1080.
    assert idx.bounds == {"x": -1920, "y": 0, "width": 3432, "height": 1080}
    assert any(o.label == "Publish Now" and o.source == "ocr" for o in idx)
    assert any(o.label == "Pro Silva Cowbell" and o.source == "ax" for o in idx)
    # OCR box centre: -1920 + (0.25 + 0.025) * 3432 ≈ -976; y = (0.30 + 0.02) * 1080 ≈ 346.
    ocr_obj = next(o for o in idx if o.label == "Publish Now")
    assert -1000 <= ocr_obj.x <= -900 and 320 <= ocr_obj.y <= 370
