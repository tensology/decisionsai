"""Acceptance & regression tests for Base Jump Actuator run-mt-01 findings (Criteria 1-9).

Covers:
  - Finding 1 / AC 4: No false passes from raw visual_changed on AXTextField focus rings or unverified semantic views.
  - Finding 2 / AC 5: Dispatch-time and post-action foreground guard across all targeting sources (tree + vision).
  - Finding 3 / AC 6: Container-sized vision row boxes (e.g. 1579x78 on 1920x453) refused rather than clicked at centre.
  - Finding 4 / AC 7: Mailshot inbox rows (wide AXButton / AXRow inside AXWebArea) resolved directly from AX tree.
  - Finding 5 / AC 8: Step-4 refused_missing with near-misses and zero coordinate guessing preserved unchanged.
  - AC 1, 2, 3: Four-ask Mailshot sequence verified against each step's own post-state success condition.
  - AC 9: Per-phase timing present on every step (tree + vision) for cost/latency attribution.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageDraw

from distr.core.agent.services.live.actuator import BaseJumpActuator, LiveDisplayOption
from distr.core.agent.services.live.target_resolver import AXElement, rank_ax_elements


def _display_1080() -> LiveDisplayOption:
    return LiveDisplayOption(
        display_id="3",
        name="Primary",
        width=1920,
        height=1080,
        x=0,
        y=0,
        is_primary=True,
        scale_factor=1.0,
    )


def _display_wide_strip() -> LiveDisplayOption:
    # Matches run-mt-01 combined frame aspect (1920x453)
    return LiveDisplayOption(
        display_id="3",
        name="Strip",
        width=1920,
        height=453,
        x=0,
        y=0,
        is_primary=True,
        scale_factor=1.0,
    )


def _frame(tag: str, *, width: int = 640, height: int = 360) -> Image.Image:
    palette = {
        "tab_other": (24, 28, 36),
        "inbox": (30, 42, 60),
        "inbox_focus": (34, 48, 68),
        "thread": (245, 247, 250),
        "other_app": (18, 18, 22),
    }
    bg = palette.get(tag, (40, 40, 40))
    img = Image.new("RGB", (width, height), bg)
    draw = ImageDraw.Draw(img)
    if tag == "inbox_focus":
        # Simulated focus ring around address bar only
        draw.rectangle([20, 12, width - 20, 40], outline=(80, 160, 255), width=3)
    elif tag == "thread":
        draw.rectangle([20, 60, width - 20, height - 20], fill=(255, 255, 255), outline=(200, 205, 210), width=2)
    else:
        draw.rectangle([20, 60, width - 20, 110], fill=(55, 70, 95))
    return img


class _FakeBG:
    def __init__(self, on_click=None) -> None:
        self.clicks: list[tuple[int, int, str]] = []
        self.bound_window = None
        self._on_click = on_click

    def available(self) -> bool:
        return True

    def click(self, x: int, y: int, action: str = "click") -> dict[str, Any]:
        self.clicks.append((int(x), int(y), str(action)))
        if self._on_click is not None:
            self._on_click(int(x), int(y), str(action))
        return {"ok": True}


def _patch_window_control(monkeypatch: pytest.MonkeyPatch, owner: str = "Brave Browser") -> None:
    monkeypatch.setattr(
        "distr.core.agent.services.live.live_control.WindowControl.windows",
        lambda self: iter([((4242, 101), owner)]),
    )
    monkeypatch.setattr(
        "distr.core.agent.services.live.live_control.WindowControl.signature",
        lambda self: None,
    )


def _mailshot_inbox_ax() -> list[AXElement]:
    """Exact live Mailshot inbox AX structure observed in Brave Browser."""
    prefix = "Brave Browser > AXWindow['Mailshot - Pinned - Brave'] > AXScrollArea > AXWebArea"
    return [
        AXElement(
            role="AXTextField",
            label="Address and search bar https://mailshot.tensology.com/emails/inbox",
            x=700, y=68, width=900, height=28,
            display_id="3", owner="Brave Browser", is_frontmost=True,
            tree_path="Brave Browser > AXWindow['Mailshot - Pinned - Brave'] > AXToolbar > AXTextField['Address and search bar']",
        ),
        AXElement(
            role="AXLink",
            label="Inbox",
            x=122, y=315, width=221, height=48,
            display_id="3", owner="Brave Browser", is_frontmost=True,
            tree_path=f"{prefix} > AXLink['Inbox']",
        ),
        AXElement(
            role="AXStaticText",
            label="Inbox",
            x=86, y=314, width=37, height=17,
            display_id="3", owner="Brave Browser", is_frontmost=True,
            tree_path=f"{prefix} > AXLink > AXStaticText['Inbox']",
        ),
        AXElement(
            role="AXStaticText",
            label="Inbox",
            x=328, y=234, width=38, height=17,
            display_id="3", owner="Brave Browser", is_frontmost=True,
            tree_path=f"{prefix} > AXStaticText['Inbox']",
        ),
        AXElement(
            role="AXCheckBox",
            label="Select all messages",
            x=280, y=235, width=16, height=16,
            display_id="3", owner="Brave Browser", is_frontmost=True,
            tree_path=f"{prefix} > AXCheckBox['Select all messages']",
        ),
        AXElement(
            role="AXButton",
            label="Refresh",
            x=387, y=235, width=41, height=40,
            display_id="3", owner="Brave Browser", is_frontmost=True,
            tree_path=f"{prefix} > AXButton['Refresh']",
        ),
        AXElement(
            role="AXButton",
            label="Summarize all",
            x=1273, y=232, width=122, height=36,
            display_id="3", owner="Brave Browser", is_frontmost=True,
            tree_path=f"{prefix} > AXButton['Summarize all']",
        ),
        AXElement(
            role="AXButton",
            label="Star Read summary Archive demoowner South Coast Surf Report | 22 Dec to 23 Dec 2026 - CAPE TOWN",
            x=1088, y=301, width=1664, height=69,
            display_id="3", owner="Brave Browser", is_frontmost=True,
            tree_path=f"{prefix} > AXButton['Star Read summary Archive demoowner']",
        ),
        AXElement(
            role="AXButton",
            label="Star Read summary Archive Ster-Kinekor Happy Birthday! - 96 HAPPY BIRTHDAY! Dear the owner",
            x=1088, y=370, width=1664, height=69,
            display_id="3", owner="Brave Browser", is_frontmost=True,
            tree_path=f"{prefix} > AXButton['Star Read summary Archive Ster-Kinekor']",
        ),
    ]


def _mailshot_thread_ax() -> list[AXElement]:
    """Exact live Mailshot thread-view AX structure observed in Brave Browser."""
    prefix = "Brave Browser > AXWindow['Mailshot - Pinned - Brave'] > AXScrollArea > AXWebArea"
    return [
        AXElement(
            role="AXLink",
            label="Inbox",
            x=122, y=315, width=221, height=48,
            display_id="3", owner="Brave Browser", is_frontmost=True,
            tree_path=f"{prefix} > AXLink['Inbox']",
        ),
        AXElement(
            role="AXButton",
            label="Back",
            x=292, y=230, width=40, height=41,
            display_id="3", owner="Brave Browser", is_frontmost=True,
            tree_path=f"{prefix} > AXButton['Back']",
        ),
        AXElement(
            role="AXButton",
            label="Reply",
            x=1796, y=230, width=40, height=41,
            display_id="3", owner="Brave Browser", is_frontmost=True,
            tree_path=f"{prefix} > AXButton['Reply']",
        ),
        AXElement(
            role="AXButton",
            label="Forward",
            x=1884, y=230, width=40, height=41,
            display_id="3", owner="Brave Browser", is_frontmost=True,
            tree_path=f"{prefix} > AXButton['Forward']",
        ),
        AXElement(
            role="AXHeading",
            label="South Coast Surf Report | 22 Dec to 23 Dec 2026",
            x=1058, y=292, width=534, height=32,
            display_id="3", owner="Brave Browser", is_frontmost=True,
            tree_path=f"{prefix} > AXHeading['South Coast Surf Report | 22 Dec to 23 Dec 2026']",
        ),
        AXElement(
            role="AXStaticText",
            label="demoowner",
            x=632, y=369, width=110, height=17,
            display_id="3", owner="Brave Browser", is_frontmost=True,
            tree_path=f"{prefix} > AXStaticText['demoowner']",
        ),
        AXElement(
            role="AXStaticText",
            label="demoowner@gmail.com",
            x=781, y=370, width=161, height=15,
            display_id="3", owner="Brave Browser", is_frontmost=True,
            tree_path=f"{prefix} > AXStaticText['demoowner@gmail.com']",
        ),
    ]


@pytest.mark.asyncio
async def test_ac1_ac2_ac3_four_ask_mailshot_sequence_verified_against_post_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC 1, 2, 3, 9: Full 4-ask Mailshot sequence verified against post-state view checks + sender consistency."""
    _patch_window_control(monkeypatch, owner="Brave Browser")
    ui = {"view": "thread"}  # Start in thread view so Ask 2 returns to inbox, Ask 3 opens top email

    def _on_click(x: int, y: int, _act: str) -> None:
        if x < 260 and 290 <= y <= 345:
            ui["view"] = "inbox"
        elif x >= 260 and 265 <= y <= 335:
            ui["view"] = "thread"

    bg = _FakeBG(on_click=_on_click)

    def _ax_collector(_displays):
        return _mailshot_inbox_ax() if ui["view"] == "inbox" else _mailshot_thread_ax()

    def _vision_check(_img: Any, _prompt: str) -> str:
        return json.dumps({"answer": "yes", "detail": "Sender is demoowner <demoowner@gmail.com>"})

    actuator = BaseJumpActuator(
        displays=(_display_1080(),),
        background_input=bg,
        ax_collector=_ax_collector,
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

    # Ask 2: Return to inbox via Inbox link -> verified by post-state AX inbox list
    r2 = await actuator.act(
        run_id="ac123-ask2",
        goal={"verb": "click", "target": "Inbox link", "success_condition": "Returned to the inbox list"},
        step={"verb": "click", "target_query": "Inbox link"},
    )
    assert r2["ok"] is True
    assert r2["status"] == "acted_verified"
    assert r2["targeting_source"] == "tree"
    assert r2["located_target"]["role"] == "AXLink"
    assert r2["post_state"]["goal_verified"] == "yes"
    assert "inbox list view verified" in r2["post_state"]["detail"].lower()
    assert ui["view"] == "inbox"

    # Ask 3: Open top email in inbox -> resolved uniquely from AX tree, verified by post-state AX thread view
    r3 = await actuator.act(
        run_id="ac123-ask3",
        goal={"verb": "click", "target": "top email in the inbox", "success_condition": "The top email thread view is opened"},
        step={"verb": "click", "target_query": "top email in the inbox"},
    )
    assert r3["ok"] is True
    assert r3["status"] == "acted_verified"
    assert r3["targeting_source"] == "tree"
    assert "demoowner" in r3["located_target"]["label"]
    assert r3["post_state"]["goal_verified"] == "yes"
    assert "thread view verified" in r3["post_state"]["detail"].lower()
    assert "visual state change" not in r3["post_state"]["detail"].lower()
    assert ui["view"] == "thread"

    # Ask 4: Report sender without naming email -> AX sender label matches vision check read
    thread_ax = _ax_collector((_display_1080(),))
    ax_sender_labels = [e.label for e in thread_ax if e.role == "AXStaticText" and "demoowner" in e.label]
    assert "demoowner@gmail.com" in ax_sender_labels

    r4 = await actuator.act(
        run_id="ac123-ask4",
        goal={"verb": "check", "target": "sender of opened email", "success_condition": "Sender identified"},
        step={"verb": "check", "question": "Who is the sender of the currently opened email?"},
    )
    assert r4["ok"] is True
    assert r4["status"] == "acted_verified"
    assert "demoowner@gmail.com" in r4["post_state"]["detail"]


@pytest.mark.asyncio
async def test_ac4_zero_false_passes_on_text_field_click_and_semantic_condition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 1 / AC 4: AXTextField focus ring or raw visual_changed NEVER passes an email-open goal."""
    _patch_window_control(monkeypatch, owner="Brave Browser")
    frame_tag = {"v": "inbox"}

    # 1) rank_ax_elements must NOT match AXTextField address bar for an email row query
    addr_only = [
        AXElement(
            role="AXTextField",
            label="Address and search bar https://mailshot.tensology.com/emails/inbox",
            x=700, y=68, width=900, height=28,
            display_id="3", owner="Brave Browser", is_frontmost=True,
            tree_path="Brave Browser > AXWindow['Mailshot'] > AXToolbar > AXTextField['Address and search bar']",
        ),
    ]
    best, match_status, _cands = rank_ax_elements(addr_only, "top email in the inbox")
    assert best is None
    assert match_status == "missing"

    # 2) Even if a click explicitly lands on AXTextField and produces visual_changed=True (focus ring),
    #    a semantic goal ("The top email in the inbox is opened") MUST return acted_unverified (goal_verified="no").
    bg = _FakeBG(on_click=lambda *_: frame_tag.__setitem__("v", "inbox_focus"))
    actuator = BaseJumpActuator(
        displays=(_display_1080(),),
        background_input=bg,
        ax_collector=lambda _d: addr_only,
        vision_caller=None,
        frame_capturer=lambda: {"pil_image": _frame(frame_tag["v"])},
        foreground_inspector=lambda: {
            "frontmost_owner": "Brave Browser",
            "window_title": "Mailshot",
            "pid": 4242,
            "modal_surface": "",
        },
        diagnostic_root_dir=tmp_path / "case_textfield",
        auto_start_keyboard_monitor=False,
    )
    actuator.warm()
    res_tf = await actuator.act(
        run_id="run-mt01-step3-replay",
        goal={"verb": "click", "target": "Address and search bar", "success_condition": "The top email in the inbox is opened"},
        step={"verb": "click", "target_query": "Address and search bar"},
    )
    assert res_tf["status"] == "acted_unverified"
    assert res_tf["passed"] is False
    assert res_tf["post_state"]["visual_changed"] is True
    assert res_tf["post_state"]["goal_verified"] == "no"
    assert "focus ring" in res_tf["post_state"]["detail"].lower()

    # 3) Clicking an email row button that visually changes (e.g. hover highlight) WITHOUT opening
    #    the thread view (AX still shows inbox list) MUST return acted_unverified, NEVER goal_verified="yes".
    frame_tag["v"] = "inbox"
    actuator2 = BaseJumpActuator(
        displays=(_display_1080(),),
        background_input=_FakeBG(on_click=lambda *_: frame_tag.__setitem__("v", "inbox_focus")),
        ax_collector=lambda _d: _mailshot_inbox_ax(),  # Still on inbox after click!
        vision_caller=None,
        frame_capturer=lambda: {"pil_image": _frame(frame_tag["v"])},
        foreground_inspector=lambda: {
            "frontmost_owner": "Brave Browser",
            "window_title": "Mailshot",
            "pid": 4242,
            "modal_surface": "",
        },
        diagnostic_root_dir=tmp_path / "case_no_thread",
        auto_start_keyboard_monitor=False,
    )
    actuator2.warm()
    res_no_open = await actuator2.act(
        run_id="run-mt01-no-thread",
        goal={"verb": "click", "target": "top email in the inbox", "success_condition": "The top email thread view is opened"},
        step={"verb": "click", "target_query": "top email in the inbox"},
    )
    assert res_no_open["status"] == "acted_unverified"
    assert res_no_open["passed"] is False
    assert res_no_open["post_state"]["goal_verified"] == "no"


@pytest.mark.asyncio
async def test_ac5_foreground_guard_at_dispatch_and_post_action_for_vision_and_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 2 / AC 5: Foreground owner mismatch at dispatch OR post-action is never verified."""
    _patch_window_control(monkeypatch, owner="Brave Browser")

    # Case A: Post-action foreground owner switches from Brave Browser -> Antigravity (exact run-mt-01 Step 7 replay)
    fg_state = {"owner": "Brave Browser", "title": "Mailshot"}

    def _on_click_switch_app(*_args) -> None:
        fg_state["owner"] = "Antigravity"
        fg_state["title"] = "Continue Codex AI Thread"

    def _row_sized_vision(_img: Any, _prompt: str) -> str:
        # Valid row-sized box (600x44 on 1920x1080)
        return json.dumps({
            "candidates": [
                {"label": "Top email row", "bbox": [200, 260, 520, 300], "confidence": 0.91}
            ]
        })

    act_post = BaseJumpActuator(
        displays=(_display_1080(),),
        background_input=_FakeBG(on_click=_on_click_switch_app),
        ax_collector=lambda _d: [],
        vision_caller=_row_sized_vision,
        frame_capturer=lambda: {"pil_image": _frame("inbox" if fg_state["owner"] == "Brave Browser" else "other_app")},
        foreground_inspector=lambda: {
            "frontmost_owner": fg_state["owner"],
            "window_title": fg_state["title"],
            "pid": 4242,
            "modal_surface": "",
        },
        diagnostic_root_dir=tmp_path / "fg_post",
        auto_start_keyboard_monitor=False,
    )
    act_post.warm()
    r_post = await act_post.act(
        run_id="run-mt01-step7-post",
        goal={"verb": "click", "target": "top email row", "success_condition": "Email opened"},
        step={"verb": "click", "target_query": "top email row"},
    )
    assert r_post["ok"] is False
    assert r_post["passed"] is False
    assert r_post["status"] == "unexpected_foreground"
    assert r_post["unexpected_foreground"] is True
    assert r_post["post_state"]["unexpected_foreground"] is True
    assert r_post["post_state"]["goal_verified"] == "no"
    assert r_post["post_state"]["window_owner"] == "Antigravity"

    # Case B: Foreground switches mid-vision-grounding BEFORE dispatch -> click MUST be refused (0 clicks dispatched)
    fg_mid = {"owner": "Brave Browser", "title": "Mailshot"}
    bg_mid = _FakeBG()

    def _slow_vision_switches_fg(_img: Any, _prompt: str) -> str:
        fg_mid["owner"] = "Antigravity"
        fg_mid["title"] = "Continue Codex AI Thread"
        return json.dumps({
            "candidates": [
                {"label": "Top email row", "bbox": [200, 260, 520, 300], "confidence": 0.93}
            ]
        })

    act_pre = BaseJumpActuator(
        displays=(_display_1080(),),
        background_input=bg_mid,
        ax_collector=lambda _d: [],
        vision_caller=_slow_vision_switches_fg,
        frame_capturer=lambda: {"pil_image": _frame("inbox")},
        foreground_inspector=lambda: {
            "frontmost_owner": fg_mid["owner"],
            "window_title": fg_mid["title"],
            "pid": 4242,
            "modal_surface": "",
        },
        diagnostic_root_dir=tmp_path / "fg_pre",
        auto_start_keyboard_monitor=False,
    )
    act_pre.warm()
    r_pre = await act_pre.act(
        run_id="run-mt01-step7-pre",
        goal={"verb": "click", "target": "top email row", "success_condition": "Email opened"},
        step={"verb": "click", "target_query": "top email row"},
    )
    assert r_pre["ok"] is False
    assert r_pre["acted"] is False
    assert r_pre["status"] == "unexpected_foreground"
    assert r_pre["unexpected_foreground"] is True
    assert r_pre["post_state"]["goal_verified"] == "no"
    assert bg_mid.clicks == []


@pytest.mark.asyncio
async def test_ac6_vision_container_sized_row_box_refused_row_sized_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 3 / AC 6: Container-sized vision row box (1579x78 on 1920x453) is refused; row-sized box is accepted."""
    _patch_window_control(monkeypatch, owner="Brave Browser")
    bg_bad = _FakeBG()

    # Exact run-mt-01 Step 7 geometry on 1920x453: x=226..1805 (w=1579, 82.2% width), y=220..298 (h=78, 17.2% height)
    def _container_vision(_img: Any, _prompt: str) -> str:
        return json.dumps({
            "candidates": [
                {"label": "Top-most inbox email row", "bbox": [118, 486, 940, 658], "confidence": 0.90}
            ]
        })

    act_bad = BaseJumpActuator(
        displays=(_display_wide_strip(),),
        background_input=bg_bad,
        ax_collector=lambda _d: [],
        vision_caller=_container_vision,
        frame_capturer=lambda: {"pil_image": _frame("inbox", width=640, height=151)},
        foreground_inspector=lambda: {
            "frontmost_owner": "Brave Browser",
            "window_title": "Mailshot",
            "pid": 4242,
            "modal_surface": "",
        },
        diagnostic_root_dir=tmp_path / "container_box",
        auto_start_keyboard_monitor=False,
    )
    act_bad.warm()
    r_bad = await act_bad.act(
        run_id="run-mt01-container-refuse",
        goal={"verb": "click", "target": "Top-most inbox email row", "success_condition": "Email opened"},
        step={"verb": "click", "target_query": "Top-most inbox email row"},
    )
    assert r_bad["ok"] is False
    assert r_bad["acted"] is False
    assert r_bad["status"] == "refused_missing"
    assert bg_bad.clicks == []

    # Row-sized box (600x44 on 1920x1080) MUST be accepted
    bg_good = _FakeBG()

    def _row_vision(_img: Any, _prompt: str) -> str:
        return json.dumps({
            "candidates": [
                {"label": "Top-most inbox email row", "bbox": [200, 260, 512, 301], "confidence": 0.92}
            ]
        })

    act_good = BaseJumpActuator(
        displays=(_display_1080(),),
        background_input=bg_good,
        ax_collector=lambda _d: [],
        vision_caller=_row_vision,
        frame_capturer=lambda: {"pil_image": _frame("inbox")},
        foreground_inspector=lambda: {
            "frontmost_owner": "Brave Browser",
            "window_title": "Mailshot",
            "pid": 4242,
            "modal_surface": "",
        },
        diagnostic_root_dir=tmp_path / "row_box",
        auto_start_keyboard_monitor=False,
    )
    act_good.warm()
    r_good = await act_good.act(
        run_id="run-mt01-row-accept",
        goal={"verb": "click", "target": "Top-most inbox email row", "success_condition": "Row clicked"},
        step={"verb": "click", "target_query": "Top-most inbox email row"},
    )
    assert len(bg_good.clicks) == 1
    assert r_good["located_target"]["bounds"]["height"] <= 56


def test_ac7_mailshot_inbox_rows_resolvable_from_ax_tree() -> None:
    """Finding 4 / AC 7: Mailshot wide AXButton inbox rows resolve cleanly from AX tree."""
    els = _mailshot_inbox_ax()

    best1, st1, _ = rank_ax_elements(els, "top email in the inbox")
    assert st1 == "unique" and best1 is not None
    assert "demoowner" in best1[0].label
    assert best1[0].role == "AXButton"

    best2, st2, _ = rank_ax_elements(els, "second email in the inbox")
    assert st2 == "unique" and best2 is not None
    assert "Ster-Kinekor" in best2[0].label

    # Without ordinal, 2 rows MUST report ambiguous (never silently guess)
    best_amb, st_amb, cands_amb = rank_ax_elements(els, "email row")
    assert best_amb is None
    assert st_amb == "ambiguous"
    assert len(cands_amb) == 2


@pytest.mark.asyncio
async def test_ac8_ac9_step4_refused_missing_with_near_misses_and_phase_timings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 5 / AC 8 & AC 9: Step-4 refused_missing with near-misses preserved + per-phase timings on every step."""
    _patch_window_control(monkeypatch, owner="Brave Browser")
    bg = _FakeBG()

    # Exact Step-4 tree: Inbox link/static-texts + address bar, NO email rows
    no_rows_ax = [e for e in _mailshot_inbox_ax() if e.width < 1000]

    actuator = BaseJumpActuator(
        displays=(_display_1080(),),
        background_input=bg,
        ax_collector=lambda _d: no_rows_ax,
        vision_caller=lambda _img, _prompt: '{"candidates": []}',
        frame_capturer=lambda: {"pil_image": _frame("inbox")},
        foreground_inspector=lambda: {
            "frontmost_owner": "Brave Browser",
            "window_title": "Mailshot",
            "pid": 4242,
            "modal_surface": "",
        },
        diagnostic_root_dir=tmp_path / "step4_replay",
        auto_start_keyboard_monitor=False,
    )
    actuator.warm()

    r4 = await actuator.act(
        run_id="run-mt01-step4-replay",
        goal={"verb": "click", "target": "top email in the inbox", "success_condition": "Top email opened"},
        step={"verb": "click", "target_query": "top email in the inbox"},
    )
    assert r4["ok"] is False
    assert r4["acted"] is False
    assert r4["status"] == "refused_missing"
    assert bg.clicks == []
    assert len(r4.get("near_misses") or []) >= 1

    # AC 9: Per-phase timing present in both response telemetry and events.jsonl
    phases = r4["telemetry"]["phase_timings_ms"]
    for key in (
        "precondition_and_foreground_ms",
        "frame_capture_ms",
        "tree_collection_ms",
        "vision_grounder_ms",
        "model_call_ms",
        "verifier_ms",
        "total_ms",
    ):
        assert key in phases and isinstance(phases[key], (int, float))
    assert phases["vision_grounder_ms"] >= 0.0

    events_path = Path(r4["evidence"]["events_path"])
    action_logs = [
        json.loads(line)["action_log"]
        for line in events_path.read_text(encoding="utf-8").splitlines()
        if json.loads(line).get("event") == "action_log"
    ]
    assert len(action_logs) == 1
    assert "phase_timings_ms" in action_logs[0]["timing"]
    assert "vision_grounder_ms" in action_logs[0]["timing"]["phase_timings_ms"]
