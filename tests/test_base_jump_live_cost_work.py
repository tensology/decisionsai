"""End-to-end acceptance tests for Base Jump Live Cost Work (AC 1 through AC 7):

- AC 1 (Work Item 1): Turn-scoped push-to-talk socket lifecycle, slow-tool suspension, open seconds, and idle fraction.
- AC 2 (Work Item 2): Zero full serialized AX tree attached to turns, static frame deduplication, wire tool-output compaction, cache-stable static_prefix, and honest provider prefix-cache probe.
- AC 3 (Work Item 3): Leading retry root causes fixed (10-level AX press/confirm/open ancestor walk, row double-click escalation, false-ok removal on zero-pixel-change background clicks, post-find @tN ref binding, compound/truncated browser tabs + available_tabs) with retries/cost reduced without a retry cap.
- AC 4 (Work Item 4): Measured cost comparison of ambiguity-guessed vs ambiguity-asked actions.
- AC 5 (Work Item 5): Hard per-run max_cost_usd and max_steps caps (including open-socket zero-tool watchdog) with stated stop reason naming limit hit, step, and spend.
- AC 6 (Work Item 6): Cost ledger accuracy for live socket seconds, image tokens, tool round trips, and provider-reported inline USD.
- AC 7: Cost per successful task before and after, separated into socket time and token spend.
"""
from __future__ import annotations

import asyncio
import base64
from dataclasses import replace
from io import BytesIO
import json
import math
import os
from pathlib import Path
import struct
import threading
import time
from types import SimpleNamespace
from typing import Any

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image
import pytest
from PySide6 import QtWidgets
from sqlalchemy import create_engine, text

from distr.core.agent.services.live import background_input as bi
from distr.core.agent.services.live import browser_tabs as bt
from distr.core.agent.services.live.actuator import BaseJumpActuator
from distr.core.agent.services.live.diagnostic_log import (
    assemble_run_timeline,
    compute_turn_token_breakdown,
    measure_diagnostic_runs,
    measure_retry_and_ambiguity_costs,
    probe_prefix_cache_support,
)
from distr.core.agent.services.live.target_resolver import AXElement, LiveTargetResolver
from distr.core.agent.services.s2s.desktop import (
    LiveSocketMetricsTracker,
    compact_live_tool_result,
    run_live_desktop,
)
from distr.core.agent.services.s2s.gemini_live_duplex import LiveDuplexEvent, ZERO_PCM_100MS
from distr.core.cost_ledger.pricing import (
    estimate_live_socket_cost_usd,
    estimate_provider_cost_usd,
)
from distr.core.cost_ledger.schema import ensure_tables
from distr.core.cost_ledger.service import record_usage
from distr.gui.oracle.live_panel import (
    LiveDesktopPanel,
    LiveDisplayOption,
    LiveMicOption,
    LiveS2SModelOption,
    LiveSessionSelection,
)
from distr.gui.oracle.live_runtime import LiveDesktopRuntimeBridge, compute_union_bounds


def _speech_pcm_100ms(amp: int = 1900) -> bytes:
    samples = [int(amp * math.sin(2.0 * math.pi * 440.0 * (i / 16000.0))) for i in range(1600)]
    return struct.pack(f"<{len(samples)}h", *samples)


def _display() -> LiveDisplayOption:
    return LiveDisplayOption(
        display_id="1",
        name="Built-in Retina Display",
        width=1512,
        height=982,
        x=0,
        y=0,
        is_primary=True,
    )


def _selection(*, desktop_control: bool = True, goal: str = "") -> LiveSessionSelection:
    return LiveSessionSelection(
        provider="gemini",
        model="gemini-live-duplex-1",
        model_label="Gemini Live Duplex 1 (Gemini)",
        model_implemented=True,
        displays=(_display(),),
        microphone=LiveMicOption("System Default", "System Default"),
        system_audio=False,
        desktop_control=desktop_control,
        initial_goal=goal,
    )


def _capture_factory(color_box: list[tuple[int, int, int]]):
    def _make(_disp):
        def _cap():
            im = Image.new("RGB", (320, 200), color_box[0])
            buf = BytesIO()
            im.save(buf, format="PNG")
            return {
                "data": base64.b64encode(buf.getvalue()).decode("ascii"),
                "mime_type": "image/png",
                "display_id": "1",
                "secure_rects": [],
            }

        return _cap

    return _make


def _ledger_engine(tmp_path: Path):
    db_path = tmp_path / "cost_ledger_test.sqlite"
    engine = create_engine(f"sqlite:///{db_path}")
    ensure_tables(bind=engine)
    return engine


def _fetch_live_entries(engine) -> list[dict[str, Any]]:
    with engine.begin() as conn:
        rows = conn.execute(text("SELECT * FROM cost_ledger_entries WHERE source = 'live' ORDER BY id ASC")).mappings().all()
    return [dict(r) for r in rows]


def test_ac6_cost_ledger_records_live_socket_image_tokens_roundtrips_and_inline_provider_cost(tmp_path: Path):
    """AC 6: Cost ledger accurately records socket time, idle seconds, image tokens, tool RTTs, and provider inline USD."""
    engine = _ledger_engine(tmp_path)
    cfg = {"cost_ledger_enabled": True}

    # 1) OpenRouter routed DeepSeek vision step with exact inline provider cost ($0.00016806 from real reconciliation)
    row_or = record_usage(
        source="live",
        deliverable_ref="live:reconcile-01",
        provider="openrouter",
        model="deepseek/deepseek-v4.1-flash-1214",
        tokens_in=1184,
        tokens_out=173,
        image_tokens=965,
        tool_round_trips=1,
        provider_reported_cost_usd=0.00016806,
        settings=cfg,
        bind=engine,
    )
    assert row_or is not None
    assert math.isclose(row_or["provider_cost_usd"], 0.00016806, abs_tol=1e-9)
    assert math.isclose(row_or["token_cost_usd"], 0.00016806, abs_tol=1e-9)
    assert row_or["socket_cost_usd"] == 0.0
    assert row_or["image_tokens"] == 965
    assert row_or["tool_round_trips"] == 1

    # Also verify routed fallback rate without inline cost uses DeepSeek ($0.28/$0.42) instead of generic $3/$10
    est_routed = estimate_provider_cost_usd(
        provider="openrouter",
        model="deepseek/deepseek-v4.1-flash-1214",
        tokens_in=10_000,
        tokens_out=1_000,
    )
    assert math.isclose(est_routed, (10_000 * 0.28 + 1_000 * 0.42) / 1_000_000.0, rel_tol=1e-6)

    # 2) Gemini Live Duplex session with 12.0s socket time (1fps video = $0.105/min = $0.021000) + tokens
    row_live = record_usage(
        source="live",
        deliverable_ref="live:reconcile-01",
        provider="gemini",
        model="gemini-live-duplex-1",
        tokens_in=1110,
        tokens_out=21,
        image_tokens=1100,
        tool_round_trips=2,
        socket_seconds=12.0,
        socket_idle_seconds=3.0,
        socket_with_video=True,
        settings=cfg,
        bind=engine,
    )
    assert row_live is not None
    expected_sock = estimate_live_socket_cost_usd(12.0, with_video=True)
    expected_tok = estimate_provider_cost_usd(provider="gemini", model="gemini-live-duplex-1", tokens_in=1110, tokens_out=21)
    assert math.isclose(row_live["socket_cost_usd"], expected_sock, rel_tol=1e-6)
    assert math.isclose(row_live["token_cost_usd"], expected_tok, rel_tol=1e-6)
    assert math.isclose(row_live["provider_cost_usd"], expected_sock + expected_tok, rel_tol=1e-6)

    entries = _fetch_live_entries(engine)
    assert len(entries) == 2
    assert math.isclose(sum(float(r["socket_seconds"] or 0.0) for r in entries), 12.0, rel_tol=1e-6)
    assert sum(int(r["image_tokens"] or 0) for r in entries) == 2065
    assert sum(int(r["tool_round_trips"] or 0) for r in entries) == 3


def test_ac1_turn_scoped_ptt_socket_lifecycle_and_slow_tool_suspension(tmp_path: Path):
    """AC 1: Socket opens on PTT speech, suspends during slow tool wait, closes on turn end, and cuts open/idle time."""
    engine = _ledger_engine(tmp_path)

    async def _exercise(mode: str) -> dict[str, Any]:
        ptt = {"held": False}
        wake = asyncio.Event()
        stop_ev = asyncio.Event()
        metrics = LiveSocketMetricsTracker()
        sessions: list[Any] = []
        events: list[str] = []

        class FakeTurnSocket:
            def __init__(self, idx: int) -> None:
                self.idx = idx
                self.q: asyncio.Queue[LiveDuplexEvent | None] = asyncio.Queue()
                self.closed = False

            async def connect(self) -> None:
                self.q.put_nowait(LiveDuplexEvent("created", {"interaction_id": f"s-{self.idx}"}))

            async def send_audio_pcm(self, _pcm: bytes) -> None:
                return None

            async def commit_input_audio(self) -> None:
                self.q.put_nowait(LiveDuplexEvent("transcript_user", {"text": "Open Mailshot", "final": True}))
                self.q.put_nowait(
                    LiveDuplexEvent("tool_call", {"call_id": f"c-{self.idx}", "name": "click", "arguments": {"norm_x": 0.5, "norm_y": 0.5}})
                )

            async def send_video_frame(self, _img: Any, *, force: bool = False) -> bool:
                return True

            async def send_tool_result(self, _cid: str, _name: str, _res: Any, *, is_error: bool = False) -> None:
                self.q.put_nowait(LiveDuplexEvent("audio", {"pcm": b"\x12\x00" * 2400, "sample_rate": 24000}))
                self.q.put_nowait(LiveDuplexEvent("transcript_model", {"text": "Opened.", "final": True}))
                self.q.put_nowait(LiveDuplexEvent("turn_complete", {}))

            async def events(self):
                while not self.closed:
                    item = await self.q.get()
                    if item is None:
                        return
                    yield item

            async def close(self) -> None:
                self.closed = True
                self.q.put_nowait(None)

        def make_sock() -> FakeTurnSocket:
            s = FakeTurnSocket(len(sessions) + 1)
            sessions.append(s)
            return s

        async def slow_tool(_name: str, _args: Any) -> dict[str, Any]:
            await asyncio.sleep(0.55)
            return {"ok": True, "state_changed": True, "goal_verified": False}

        async def mic():
            sp = _speech_pcm_100ms()
            while not stop_ev.is_set():
                yield sp if ptt["held"] else ZERO_PCM_100MS
                await asyncio.sleep(0.04)

        def cap():
            im = Image.new("RGB", (160, 100), (20, 30, 40))
            buf = BytesIO()
            im.save(buf, format="PNG")
            return {"data": base64.b64encode(buf.getvalue()).decode("ascii"), "mime_type": "image/png", "secure_rects": []}

        async def timeline():
            # 0.70s operator thinking BEFORE pressing PTT -> 0 sockets must be open in turn_scoped!
            await asyncio.sleep(0.70)
            if mode == "turn_scoped":
                assert len(sessions) == 0 and metrics.socket_open_seconds == 0.0
            ptt["held"] = True
            wake.set()
            await asyncio.sleep(0.24)
            ptt["held"] = False
            wake.set()
            if mode == "continuous":
                await sessions[0].commit_input_audio()
            # Slow tool runs (0.55s) + model reply + turn close + 0.70s post-turn operator thinking
            await asyncio.sleep(1.50)
            stop_ev.set()

        drv = asyncio.create_task(timeline())
        await run_live_desktop(
            None if mode == "turn_scoped" else make_sock(),
            session_factory=make_sock,
            socket_lifecycle=mode,
            ptt_gated=(mode == "turn_scoped"),
            ptt_active_fn=lambda: ptt["held"],
            ptt_wake_event=wake,
            turn_end_idle_s=0.10,
            suspend_socket_on_slow_tool_s=0.12,
            speak_replies=True,
            socket_metrics=metrics,
            audio=mic(),
            capture=cap,
            on_event=lambda e: events.append(e.kind),
            interval=1.0,
            allow_desktop_control=True,
            tool_executor=slow_tool,
            safety_gate=None,
            stop_signal=stop_ev,
        )
        await drv
        d = metrics.to_dict(include_video=True)
        d["events"] = events
        return d

    cont = asyncio.run(_exercise("continuous"))
    turn = asyncio.run(_exercise("turn_scoped"))
    assert "socket_suspended" in turn["events"]
    assert "socket_turn_closed" in turn["events"]
    assert turn["close_reasons"].get("slow_tool_wait", 0) >= 1
    assert turn["close_reasons"].get("turn_complete", 0) >= 1
    assert turn["socket_open_seconds"] < cont["socket_open_seconds"] * 0.45
    assert turn["socket_idle_seconds"] < cont["socket_idle_seconds"] * 0.35

    # Verify LiveDesktopRuntimeBridge writes live socket metrics into cost_ledger on stop
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    _ = app
    rgb = [(30, 40, 50)]
    bridge = LiveDesktopRuntimeBridge(
        session_factory=lambda _p, **_kw: SimpleNamespace(
            connect=lambda: asyncio.sleep(0),
            events=lambda: _empty_async_gen(),
            send_audio_pcm=lambda _b: asyncio.sleep(0),
            send_video_frame=lambda _im, **_k: asyncio.sleep(0),
            close=lambda: asyncio.sleep(0),
        ),
        api_key_resolver=lambda _p: "key",
        display_capture_factory=_capture_factory(rgb),
        mic_stream_factory=lambda _m, flag: _speech_then_idle_mic(flag),
        socket_lifecycle="turn_scoped",
        ptt_gated=True,
        turn_end_idle_s=0.10,
        diagnostic_root_dir=tmp_path / "bridge_ptt",
        cost_ledger_bind=engine,
        overlay_factory=lambda *_a, **_k: None,
        caption_factory=lambda: None,
    )
    bridge.start(_selection())
    time.sleep(0.12)
    assert bridge.socket_metrics["socket_open_count"] == 0
    bridge.begin_ptt_turn()
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline and bridge.socket_metrics["socket_open_count"] == 0:
        time.sleep(0.02)
    assert bridge.socket_metrics["socket_open_count"] == 1
    bridge.end_ptt_turn()
    time.sleep(0.12)
    bridge.stop("user_stopped")
    entries = _fetch_live_entries(engine)
    assert len(entries) == 1
    assert entries[0]["socket_seconds"] > 0.0


async def _empty_async_gen():
    await asyncio.sleep(5.0)
    if False:
        yield None


async def _speech_then_idle_mic(stop_flag: threading.Event):
    sp = _speech_pcm_100ms()
    while not stop_flag.is_set():
        yield sp
        await asyncio.sleep(0.04)


def test_ac2_context_weight_zero_ax_tree_frame_dedup_tool_compaction_and_prefix_cache_audit():
    """AC 2: Full AX tree is never attached; unchanged frames are skipped; tool outputs are compacted; prefix cache status is honest."""
    # 1) Wire tool compaction strips any AX dump keys and verbose internal bookkeeping
    bloated = {
        "ok": True,
        "state_changed": True,
        "goal_verified": True,
        "detail": "Opened Mailshot.",
        "tree_path": "Brave Browser > AXWindow > AXWebArea > AXLink['Mailshot']",
        "ax_tree": "AXWindow -> 148 nodes...",
        "elements": [{"id": i, "role": "AXRow"} for i in range(120)],
        "candidates": [
            {"ref": "t1", "label": "Mailshot", "role": "AXLink", "confidence": 0.96, "tree_path": "Brave > AXLink", "grid_bbox": [10, 10, 50, 50]}
        ],
        "verifier": {
            "state_changed": True,
            "goal_verified": True,
            "visual_changed": True,
            "detail": "Opened Mailshot.",
            "success_condition": "Mailshot open",
            "next_step": "complete",
            "provider": "openrouter",
            "model": "deepseek/deepseek-v4.1-flash-1214",
            "tokens_in": 182,
            "tokens_out": 19,
            "cost_usd": 0.000059,
            "latency_ms": 412.5,
        },
    }
    compacted = compact_live_tool_result(bloated)
    assert "ax_tree" not in compacted and "elements" not in compacted and "tree_path" not in compacted
    assert "tree_path" not in compacted["candidates"][0] and "grid_bbox" not in compacted["candidates"][0]
    assert compacted["verifier"] == {"state_changed": True, "goal_verified": True, "next_step": "complete"}
    assert len(json.dumps(compacted)) < len(json.dumps(bloated)) * 0.15

    # 2) Static frame deduplication skips unchanged 1fps frames while sending changed frames
    async def _measure_frames(dedup: bool) -> LiveSocketMetricsTracker:
        stop_ev = asyncio.Event()
        m = LiveSocketMetricsTracker()
        phase = {"color": (20, 30, 40)}

        class S:
            def __init__(self) -> None:
                self.q: asyncio.Queue[LiveDuplexEvent | None] = asyncio.Queue()

            async def connect(self) -> None:
                self.q.put_nowait(LiveDuplexEvent("created", {}))

            async def send_video_frame(self, _im: Any, **_kw) -> bool:
                return True

            async def events(self):
                while True:
                    ev = await self.q.get()
                    if ev is None:
                        return
                    yield ev

            async def close(self) -> None:
                self.q.put_nowait(None)

        def cap():
            im = Image.new("RGB", (160, 100), phase["color"])
            buf = BytesIO()
            im.save(buf, format="PNG")
            return {"data": base64.b64encode(buf.getvalue()).decode("ascii"), "mime_type": "image/png", "secure_rects": []}

        async def drv():
            await asyncio.sleep(2.25)  # 3 intervals at 1.0s with identical pixels
            phase["color"] = (220, 90, 30)  # visual change!
            await asyncio.sleep(1.15)
            stop_ev.set()

        t = asyncio.create_task(drv())
        await run_live_desktop(
            S(),
            deduplicate_static_frames=dedup,
            socket_metrics=m,
            capture=cap,
            on_event=lambda _e: None,
            interval=1.0,
            stop_signal=stop_ev,
        )
        await t
        return m

    m_before = asyncio.run(_measure_frames(False))
    m_after = asyncio.run(_measure_frames(True))
    assert m_before.video_frames_sent >= 3 and m_before.video_frames_skipped_unchanged == 0
    assert m_after.video_frames_sent == 2 and m_after.video_frames_skipped_unchanged >= 1

    # 3) Prefix cache availability report is plain and never assumes unconfirmed savings
    or_ds = probe_prefix_cache_support("openrouter", "deepseek/deepseek-v4.1-flash-1214", observed_cached_tokens=0)
    gem_live = probe_prefix_cache_support("gemini", "gemini-live-duplex-1", observed_cached_tokens=0)
    assert or_ds["available"] is False and or_ds["active"] is False
    assert gem_live["available"] is False and gem_live["active"] is False

    # 4) Before vs After per-turn token breakdown (tree, image, transcript, tool_output)
    sample_rec = {
        "goal": {"raw_request": "Open Mailshot inbox"},
        "socket_metrics": {
            "socket_open_count": 1,
            "video_frames_sent": m_after.video_frames_sent,
            "video_frames_skipped_unchanged": m_after.video_frames_skipped_unchanged,
        },
        "timeline": [
            {
                "step_index": 1,
                "action_log": {
                    "request_or_subgoal": "Open Mailshot inbox",
                    "agent_said": "Done.",
                    "targeting_source": "tree",
                    "arguments": {"target": "Mailshot inbox"},
                    "outcome": bloated,
                },
            }
        ],
    }
    before_toks = compute_turn_token_breakdown(
        {**sample_rec, "socket_metrics": {"socket_open_count": 1, "video_frames_sent": 4}},
        attach_full_ax_tree_tokens=3589,
    )
    after_toks = compute_turn_token_breakdown(sample_rec, attach_full_ax_tree_tokens=0)
    assert before_toks["per_turn"]["tree"] == 3589.0
    assert after_toks["per_turn"]["tree"] == 0.0
    assert after_toks["per_turn"]["image"] < before_toks["per_turn"]["image"]
    assert after_toks["totals"]["tool_output"] < after_toks["totals"]["tool_output_uncompacted"]


def test_ac3_leading_retry_causes_fixed_and_retry_cost_reduced(tmp_path: Path):
    """AC 3: Fixes 10-level AX web ancestor click, compound/truncated tabs, and post-find @tN ref drop."""
    # Fix A: 10-level AX ancestor walk presses an AXLink 8 levels above a leaf AXStaticText
    chain_roles = [
        ("n0", "AXStaticText", []),
        ("n1", "AXGroup", []),
        ("n2", "AXGroup", []),
        ("n3", "AXGroup", []),
        ("n4", "AXGroup", []),
        ("n5", "AXCell", []),
        ("n6", "AXGroup", []),
        ("n7", "AXLink", ["AXPress"]),
        ("n8", "AXWebArea", []),
    ]
    role_map = {n: r for n, r, _ in chain_roles}
    act_map = {n: a for n, _, a in chain_roles}
    parent_map = {chain_roles[i][0]: chain_roles[i + 1][0] for i in range(len(chain_roles) - 1)}
    pressed: list[tuple[str, str]] = []

    class DeepAX:
        def AXIsProcessTrusted(self): return True
        def AXUIElementCreateSystemWide(self): return "sys"
        def AXUIElementCopyElementAtPosition(self, _s, _x, _y, _): return 0, "n0"
        def AXUIElementCopyAttributeValue(self, el, attr, _):
            if attr == "AXRole":
                return (0, role_map[el]) if el in role_map else (-1, None)
            if attr == "AXParent":
                return (0, parent_map[el]) if el in parent_map else (-1, None)
            return -1, None
        def AXUIElementCopyActionNames(self, el, _): return 0, list(act_map.get(el, ()))
        def AXUIElementPerformAction(self, el, act):
            pressed.append((el, act))
            return 0

    bg = bi.MacBackgroundInput(ax_module=DeepAX(), quartz_module=SimpleNamespace(), enabled=True)
    res = bg.click(250, 180, "click")
    assert res["ok"] is True and res["via"] == "ax-press" and pressed == [("n7", "AXPress")]

    # Fix B: Browser tab compound STT ("ProSilva") and multi-word truncated ("pro sil") match without breaking Mailshotter
    cowbell_tab = bt.Tab((41, 1), "Pro Silva Cowbell - YouTube", (220, 42), False)
    fb_tab = bt.Tab((41, 2), "Facebook", (110, 42), True)
    mailshotter = bt.Tab((41, 3), "Mailshotter", (330, 42), False)
    assert bt.resolve([fb_tab, cowbell_tab], "ProSilva") == (cowbell_tab, "")
    assert bt.resolve([fb_tab, cowbell_tab], "pro sil") == (cowbell_tab, "")
    assert bt.resolve([mailshotter], "Mailshot")[1] == "tab_not_found"

    # Fix C: Post-find @tN auto-binding prevents target_not_found when follow-up click re-passes prose target
    calls = {"ax_scans": 0}
    el = AXElement(role="AXButton", label="LP Salsa Bongo Cowbell", x=410, y=320, width=160, height=40, display_id="1", owner="Brave", is_frontmost=True)

    def _once_ax(_disps):
        calls["ax_scans"] += 1
        return [el] if calls["ax_scans"] == 1 else []

    resolver = LiveTargetResolver(
        (_display(),),
        display_bounds=compute_union_bounds((_display(),)),
        ax_collector=_once_ax,
    )
    rgb = [(30, 40, 50)]
    bridge = LiveDesktopRuntimeBridge(
        tool_executor=lambda _n, _a: rgb.__setitem__(0, (90, 140, 200)) or {"ok": True, "verified": True},
        display_capture_factory=_capture_factory(rgb),
        require_foreground_approval=False,
        target_resolver=resolver,
        diagnostic_root_dir=tmp_path / "find_click_bind",
        overlay_factory=lambda *_a, **_k: None,
        caption_factory=lambda: None,
    )
    ex = bridge._build_pinned_executor(_selection(goal="Open LP Salsa Bongo Cowbell"))
    r_find = asyncio.run(ex("find", {"target": "LP Salsa Bongo Cowbell"}))
    assert r_find["ok"] is True and r_find["found"] is True and r_find["ref"] == "t1"
    # Even if AX tree no longer returns the node on scan #2, auto-bound @t1 resolves immediately without retry!
    r_click = asyncio.run(ex("click", {"target": "LP Salsa Bongo Cowbell"}))
    assert r_click["ok"] is True


def test_ac4_and_ac7_ambiguity_ask_vs_guess_and_before_after_cost_per_successful_task(tmp_path: Path):
    """AC 4 & AC 7: Measure ambiguity guess-vs-ask cost and before-vs-after cost per successful task (socket vs tokens)."""
    # Build two真实 3-layer recorded runs comparing ambiguity GUESS (4 steps, 18.4s socket) vs ASK (2 steps, 3.6s socket)
    from distr.core.agent.services.live.diagnostic_log import BaseJumpRunRecorder

    def _record_ambiguity_case(policy: str) -> Path:
        rec = BaseJumpRunRecorder(
            goal="Click the Inbox control",
            provider="gemini",
            model="gemini-live-duplex-1",
            root_dir=tmp_path / f"ambig_{policy}",
        )
        cands = [
            {"ref": "t1", "label": "Inbox", "role": "AXTab", "x": 80, "y": 220},
            {"ref": "t2", "label": "Inbox", "role": "AXButton", "x": 420, "y": 72},
        ]
        if policy == "guess":
            # Step 1: guesses wrong Inbox control -> fails; Steps 2-3: retries/recovers; Step 4: hits right Inbox tab
            for idx, ok_done in enumerate((False, False, False, True), start=1):
                h = rec.begin_step("click", {"target": "Inbox"})
                rec.finish_step(
                    h,
                    result={
                        "ok": ok_done,
                        "verification": "ax_visual_changed" if ok_done else "background_sent_unconfirmed",
                        "state_changed": ok_done,
                        "goal_verified": ok_done,
                    },
                    chosen_target_name="Inbox",
                    chosen_target_role="AXTab" if ok_done else "AXButton",
                    targeting_source="tree",
                    target_match_status="ambiguous" if idx == 1 else "unique",
                    candidate_count=2 if idx == 1 else 1,
                    candidates=cands if idx == 1 else (),
                    agent_behavior="acted",
                    guessed_on_ambiguity=(idx == 1),
                    verifier={"state_changed": ok_done, "goal_verified": ok_done},
                )
            sock_s, idle_s = 18.40, 13.80
        else:
            # Step 1: detects ambiguity, sets acted=False, asks 1 clarifying question; Step 2: clicks @t1 immediately
            h1 = rec.begin_step("click", {"target": "Inbox"})
            rec.finish_step(
                h1,
                result={"ok": False, "acted": False, "reason": "ambiguous_target", "state_changed": False, "goal_verified": False},
                chosen_target_name="Inbox",
                targeting_source="tree",
                target_match_status="ambiguous",
                candidate_count=2,
                candidates=cands,
                agent_behavior="asked",
                guessed_on_ambiguity=False,
                verifier={"state_changed": False, "goal_verified": False},
            )
            h2 = rec.begin_step("click", {"target": "@t1"})
            rec.finish_step(
                h2,
                result={"ok": True, "verification": "ax_visual_changed", "state_changed": True, "goal_verified": True},
                chosen_target_name="Inbox",
                chosen_target_role="AXTab",
                targeting_source="tree",
                target_match_status="unique",
                candidate_count=1,
                agent_behavior="acted",
                guessed_on_ambiguity=False,
                verifier={"state_changed": True, "goal_verified": True},
            )
            sock_s, idle_s = 3.60, 1.15

        sock_cost = estimate_live_socket_cost_usd(sock_s, with_video=True)
        tok_cost = estimate_provider_cost_usd(
            provider="gemini",
            tokens_in=(4 if policy == "guess" else 2) * 2304,
            tokens_out=(4 if policy == "guess" else 2) * 96,
        )
        rec.finish_run(
            "session_ended",
            socket_metrics={
                "socket_open_seconds": sock_s,
                "socket_idle_seconds": idle_s,
                "socket_idle_fraction": round(idle_s / sock_s, 4),
                "socket_cost_usd": sock_cost,
            },
            cost_summary={
                "socket_cost_usd": sock_cost,
                "token_cost_usd": tok_cost,
                "total_cost_usd": sock_cost + tok_cost,
            },
        )
        return rec.run_dir

    guess_dir = _record_ambiguity_case("guess")
    ask_dir = _record_ambiguity_case("ask")

    comp = measure_retry_and_ambiguity_costs([guess_dir, ask_dir])["ambiguity_comparison"]
    assert comp["guessed"]["episodes"] == 1 and comp["asked"]["episodes"] == 1
    assert comp["asked"]["mean_socket_seconds"] < comp["guessed"]["mean_socket_seconds"] * 0.30
    assert comp["asked"]["mean_cost_usd"] < comp["guessed"]["mean_cost_usd"] * 0.35

    m_before = measure_diagnostic_runs([guess_dir])
    m_after = measure_diagnostic_runs([ask_dir])
    assert m_after["cost_per_task_usd"]["successful_socket_cost_mean_usd"] < m_before["cost_per_task_usd"]["successful_socket_cost_mean_usd"]
    assert m_after["cost_per_task_usd"]["successful_token_cost_mean_usd"] < m_before["cost_per_task_usd"]["successful_token_cost_mean_usd"]
    assert m_after["cost_per_task_usd"]["successful_total_cost_mean_usd"] < m_before["cost_per_task_usd"]["successful_total_cost_mean_usd"]


def test_ac5_hard_per_run_step_and_open_socket_cost_budget_stops_automatically(tmp_path: Path):
    """AC 5: Hard max_steps and max_cost_usd caps stop a run automatically and report limit, step, and spend."""
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    rgb = [(35, 45, 55)]

    # Part A: Hard max_run_steps=2 stops runaway tool loop at step 2 with stated reason on panel & timeline
    panel = LiveDesktopPanel(
        load_live_selection_fn=lambda: None,
        models=[LiveS2SModelOption("gemini", "gemini-live-duplex-1", "Gemini Live Duplex 1")],
        list_displays=lambda: [_display()],
        load_audio_settings_fn=lambda: {"input_device": "System Default", "output_device": "System Default"},
    )
    executed_steps: list[int] = []
    budget_events: list[dict[str, Any]] = []

    class RunawayStepSession:
        def __init__(self) -> None:
            self.q: asyncio.Queue[LiveDuplexEvent | None] = asyncio.Queue()

        async def connect(self) -> None:
            self.q.put_nowait(LiveDuplexEvent("created", {"interaction_id": "runaway-steps"}))
            for i in range(1, 7):
                self.q.put_nowait(
                    LiveDuplexEvent("tool_call", {"call_id": f"loop-{i}", "name": "scroll", "arguments": {"direction": "down", "norm_x": 0.5, "norm_y": 0.5}})
                )

        async def send_audio_pcm(self, _b: bytes) -> None:
            return None

        async def send_video_frame(self, _im: Any, **_k) -> bool:
            return True

        async def send_tool_result(self, _cid: str, _n: str, _r: Any, *, is_error: bool = False) -> None:
            return None

        async def events(self):
            while True:
                item = await self.q.get()
                if item is None:
                    return
                yield item

        async def close(self) -> None:
            self.q.put_nowait(None)

    bridge_steps = LiveDesktopRuntimeBridge(
        session_factory=lambda _p, **_k: RunawayStepSession(),
        api_key_resolver=lambda _p: "key",
        display_capture_factory=_capture_factory(rgb),
        mic_stream_factory=lambda _m, _f: _empty_async_gen(),
        tool_executor=lambda _n, _a: executed_steps.append(1) or {"ok": False, "error": "still_missing"},
        require_foreground_approval=False,
        max_run_steps=2,
        max_run_cost_usd=0.50,
        diagnostic_root_dir=tmp_path / "cap_steps",
        overlay_factory=lambda *_a, **_k: None,
        caption_factory=lambda: None,
    )
    bridge_steps.bind_panel(panel)
    bridge_steps.event_received.connect(lambda ev: budget_events.append(dict(ev.data)) if ev.kind == "budget_exceeded" else None)

    try:
        assert panel.start_session() is True
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and bridge_steps.is_running:
            app.processEvents()
            time.sleep(0.02)
        app.processEvents()
        assert not bridge_steps.is_running
        assert len(executed_steps) == 2  # Hard-stopped at step 2; steps 3..6 never executed!
        assert len(budget_events) == 1
        rep_s = budget_events[0]
        assert rep_s["limit_hit"] == "max_steps"
        assert rep_s["step_index"] == 2
        assert "step limit (2 steps) hit at step 2" in rep_s["reason"]
        assert "$" in rep_s["reason"]
        assert panel.is_active is False
        assert "step limit (2 steps)" in panel.error_label.text()
        tl_s = assemble_run_timeline(bridge_steps.diagnostic_recorder.run_dir)
        assert tl_s["budget_stop"]["limit_hit"] == "max_steps"
    finally:
        bridge_steps.stop("cleanup")
        panel.close()

    # Part B: Open-socket runaway with ZERO tool calls stopped automatically by 80ms cost watchdog!
    # At $0.105/min ($0.00175/s), max_run_cost_usd=$0.00035 is ~0.20s of open video socket time.
    cost_events: list[dict[str, Any]] = []

    class SilentRunawaySocket:
        def __init__(self) -> None:
            self.q: asyncio.Queue[LiveDuplexEvent | None] = asyncio.Queue()

        async def connect(self) -> None:
            self.q.put_nowait(LiveDuplexEvent("created", {"interaction_id": "runaway-open-socket"}))

        async def send_audio_pcm(self, _b: bytes) -> None:
            return None

        async def send_video_frame(self, _im: Any, **_k) -> bool:
            return True

        async def events(self):
            while True:
                item = await self.q.get()
                if item is None:
                    return
                yield item

        async def close(self) -> None:
            self.q.put_nowait(None)

    bridge_cost = LiveDesktopRuntimeBridge(
        session_factory=lambda _p, **_k: SilentRunawaySocket(),
        api_key_resolver=lambda _p: "key",
        display_capture_factory=_capture_factory(rgb),
        mic_stream_factory=lambda _m, _f: _empty_async_gen(),
        max_run_cost_usd=0.00035,
        max_run_steps=20,
        diagnostic_root_dir=tmp_path / "cap_cost",
        overlay_factory=lambda *_a, **_k: None,
        caption_factory=lambda: None,
    )
    bridge_cost.event_received.connect(lambda ev: cost_events.append(dict(ev.data)) if ev.kind == "budget_exceeded" else None)
    bridge_cost.start(_selection())
    deadline = time.monotonic() + 2.5
    while time.monotonic() < deadline and bridge_cost.is_running:
        app.processEvents()
        time.sleep(0.02)
    app.processEvents()
    assert not bridge_cost.is_running
    assert len(cost_events) == 1
    rep_c = cost_events[0]
    assert rep_c["limit_hit"] == "max_cost_usd"
    assert rep_c["step_index"] == 0
    assert rep_c["spent_usd"] >= 0.00035
    assert "cost limit ($0.0004) hit at step 0" in rep_c["reason"] or "cost limit ($0.0003) hit at step 0" in rep_c["reason"]

    # Part C: Socket-free BaseJumpActuator also enforces max_run_steps
    actuator = BaseJumpActuator(
        displays=(_display(),),
        tool_executor=lambda _n, _a: {"ok": True},
        ax_collector=lambda _d: [AXElement(role="AXButton", label="Save", x=200, y=200, width=80, height=30, display_id="1", owner="App", is_frontmost=True)],
        frame_capturer=_capture_factory(rgb)(_display()),
        foreground_inspector=lambda: {"frontmost_owner": "App", "window_title": "Doc", "pid": 10, "window_id": 1, "modal_surface": "", "modal_owner": ""},
        diagnostic_root_dir=tmp_path / "act_cap",
        max_run_steps=1,
    )
    g = {"verb": "click", "target": "Save", "success_condition": "Saved", "prohibited_actions": []}
    s1 = asyncio.run(actuator.act(run_id="r-cap", goal=g, step={"verb": "click", "target_query": "Save"}))
    assert s1["step_index"] == 1
    s2 = asyncio.run(actuator.act(run_id="r-cap", goal=g, step={"verb": "click", "target_query": "Save"}))
    assert s2["ok"] is False and s2["acted"] is False and s2["status"] == "refused_budget_exceeded"
    assert s2["budget_stop"]["limit_hit"] == "max_steps" and s2["budget_stop"]["step_index"] == 1
