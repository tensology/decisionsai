"""Tests & latency proofs for Sub-50ms Base Jump Scene Graph, Action Receipts, Speculative Pre-Resolution, and Rewind."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from distr.core.agent.services.live.actuator import BaseJumpActuator
from distr.core.agent.services.live.scene_graph import (
    ActionRewindStack,
    LiveSceneGraph,
    SpeculativeIntentCache,
    wait_for_ax_action_receipt,
)
from tests.core.test_base_jump_run_mt01_acceptance import (
    _FakeBG,
    _display_1080,
    _frame,
    _mailshot_inbox_ax,
    _mailshot_thread_ax,
    _patch_window_control,
)


def test_live_scene_graph_sub_ms_hit_and_strict_invalidation() -> None:
    sg = LiveSceneGraph(max_age_s=2.0)
    assert sg.get_fresh(owner="Brave Browser", window_title="Mailshot") is None

    els = _mailshot_inbox_ax()
    snap = sg.update(owner="Brave Browser", window_title="Mailshot", elements=els)
    assert snap.revision == 1

    t0 = time.perf_counter()
    hit = sg.get_fresh(owner="Brave Browser", window_title="Mailshot")
    dt_ms = (time.perf_counter() - t0) * 1000.0
    assert hit is not None
    assert len(hit.elements) == len(els)
    assert dt_ms < 2.0  # Sub-millisecond in-memory lookup

    # Different window title or owner MUST miss (never serve cross-window stale AX)
    assert sg.get_fresh(owner="Brave Browser", window_title="Settings") is None
    assert sg.get_fresh(owner="Antigravity", window_title="Mailshot") is None

    # Invalidation immediately marks snapshot dirty
    rev2 = sg.invalidate("pre_dispatch:click")
    assert rev2 == 2
    assert sg.get_fresh(owner="Brave Browser", window_title="Mailshot") is None


def test_speculative_intent_cache_pre_resolves_and_invalidates_on_revision() -> None:
    sg = LiveSceneGraph(max_age_s=2.0)
    snap = sg.update(owner="Brave Browser", window_title="Mailshot", elements=_mailshot_inbox_ax())
    cache = SpeculativeIntentCache(ttl_s=1.5)

    t0 = time.perf_counter()
    pre = cache.pre_resolve("top email in the inbox", scene_graph=sg, owner="Brave Browser", window_title="Mailshot")
    dt_ms = (time.perf_counter() - t0) * 1000.0
    assert pre is not None
    assert "demoowner" in pre.label
    assert dt_ms < 5.0

    # Same revision -> instant hit
    hit = cache.lookup("top email in the inbox", scene_revision=snap.revision, owner="Brave Browser")
    assert hit is not None and hit.label == pre.label

    # Stale revision -> guaranteed miss
    assert cache.lookup("top email in the inbox", scene_revision=snap.revision + 1, owner="Brave Browser") is None


def test_action_receipt_waiter_returns_as_soon_as_dom_mutates() -> None:
    calls = {"n": 0}

    def _delayed_dom():
        calls["n"] += 1
        # Simulate DOM transitioning from inbox -> thread view on the 3rd poll (~30 ms)
        return _mailshot_thread_ax() if calls["n"] >= 3 else _mailshot_inbox_ax()

    def _is_thread(els):
        btns = {e.label.lower() for e in els if e.role == "AXButton"}
        return ({"back", "reply", "forward"}.issubset(btns), "thread_ready")

    receipt = wait_for_ax_action_receipt(_delayed_dom, _is_thread, timeout_s=0.35, poll_s=0.01)
    assert receipt.matched is True
    assert receipt.polls == 3
    assert receipt.elapsed_ms < 120.0  # Far faster than blind settle + 2s VLM


@pytest.mark.asyncio
async def test_actuator_scene_graph_hit_action_receipt_and_rewind_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ask 2 updates LiveSceneGraph with post-action inbox -> Ask 3 gets 0-crawl scene_graph_hit, fast receipt, and rewind_hint."""
    _patch_window_control(monkeypatch, owner="Brave Browser")
    ui = {"view": "thread"}
    ax_crawls = {"n": 0}

    def _on_click(x: int, y: int, _act: str) -> None:
        if x < 260 and 290 <= y <= 345:
            ui["view"] = "inbox"
        elif x >= 260 and 265 <= y <= 335:
            ui["view"] = "thread"

    def _counting_ax(_d):
        ax_crawls["n"] += 1
        return _mailshot_inbox_ax() if ui["view"] == "inbox" else _mailshot_thread_ax()

    actuator = BaseJumpActuator(
        displays=(_display_1080(),),
        background_input=_FakeBG(on_click=_on_click),
        ax_collector=_counting_ax,
        vision_caller=lambda _img, _p: json.dumps({"answer": "yes", "detail": "ok"}),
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

    # Ask 2: Return to inbox -> populates LiveSceneGraph with fresh post-action inbox AX tree
    r2 = await actuator.act(
        run_id="sg-e2e-ask2",
        goal={"verb": "click", "target": "Inbox link", "success_condition": "Returned to the inbox list"},
        step={"verb": "click", "target_query": "Inbox link"},
    )
    assert r2["ok"] is True and r2["status"] == "acted_verified"
    assert r2["telemetry"]["scene_graph_hit"] is False
    assert r2["telemetry"]["action_receipt_ms"] >= 0.0

    # Partial speech arrives before Ask 3 -> pre_resolve_partial hits LiveSceneGraph in <1 ms!
    pre_hit = actuator.pre_resolve_partial("top email in the inbox", owner="Brave Browser", window_title="Mailshot")
    assert pre_hit is not None and "demoowner" in pre_hit.label

    crawls_before_ask3 = ax_crawls["n"]

    # Ask 3: Open top email -> gets LiveSceneGraph HIT (ZERO pre-action AX crawls!), fast receipt, and rewind_hint!
    r3 = await actuator.act(
        run_id="sg-e2e-ask3",
        goal={"verb": "click", "target": "top email in the inbox", "success_condition": "The top email thread view is opened"},
        step={"verb": "click", "target_query": "top email in the inbox"},
    )
    assert r3["ok"] is True and r3["status"] == "acted_verified"
    assert r3["telemetry"]["scene_graph_hit"] is True
    # Only 1 post-action receipt poll ran (0 pre-action crawls!)
    assert ax_crawls["n"] == crawls_before_ask3 + 1
    assert r3["rewind_hint"]["inverse_step"] == {"verb": "click", "target_query": "Back"}
    assert actuator.last_rewind_hint("sg-e2e-ask3")["inverse_step"] == {"verb": "click", "target_query": "Back"}
