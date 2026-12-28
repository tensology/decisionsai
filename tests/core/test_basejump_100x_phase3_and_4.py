"""Offline tests for BaseJump 100x Phases 3 & 4: Ghost HUD, schema, Shadow & self-healing templates."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from distr.core.agent.services.live.flight_template_recorder import (
    FlightTemplate,
    FlightTemplateReplayer,
    FlightTemplateStep,
    NativeControlSnapshot,
    NativeDesktopSnapshot,
    ShadowTemplateObserver,
    load_template_json,
    save_template_json,
)
from distr.core.agent.services.live.ghost_hud import (
    GhostLockOnPreview,
    format_hud_telemetry_pill,
)
from distr.core.agent.tools.input.base_jump_act import BaseJumpActInput, BaseJumpGoalInput, BaseJumpStepInput
from distr.core.safety.window_only_pin import WindowPin, WindowRect


def test_base_jump_act_schema_supports_zoom_window_only_and_declared_effect() -> None:
    inp = BaseJumpActInput(
        run_id="r-100x",
        goal=BaseJumpGoalInput(verb="zoom", target="toolbar", success_condition="Inspect close-up"),
        step=BaseJumpStepInput(
            verb="zoom",
            x=400,
            y=300,
            w=200,
            h=150,
            quality=92,
            is_stepper=False,
            declared_effect="none",
        ),
        window_only=True,
    )
    assert inp.window_only is True
    assert inp.step is not None and inp.step.w == 200 and inp.step.quality == 92


def test_ghost_lock_on_preview_and_hud_telemetry_pill() -> None:
    shown: list[str] = []
    cleared: list[str] = []
    hud = GhostLockOnPreview(
        show_overlay_fn=lambda c: shown.append(c.prompt_text),
        clear_overlay_fn=lambda rid: cleared.append(rid),
    )
    card = hud.present(
        request_id="req-1",
        target_label="Pay $49",
        cost_category="pay",
        x=500,
        y=300,
        window_owner="Brave Browser",
    )
    assert "[PAY]" in card.prompt_text
    assert shown == ["[PAY] Click 'Pay $49'?"]

    # Window switch during approval fails closed
    ok, reason = hud.resolve("req-1", approved=True, current_window_owner="Finder", target_still_unique=True)
    assert ok is False and "window_changed_during_approval" in reason
    assert cleared == ["req-1"]

    # Clean approval passes
    hud.present(request_id="req-2", target_label="Send", cost_category="send", x=100, y=100, window_owner="Mailshot")
    ok2, reason2 = hud.resolve("req-2", approved=True, current_window_owner="Mailshot", target_still_unique=True)
    assert ok2 is True and reason2 == "approved_once"

    pin = WindowPin(pid=42, window_id="777", token="t", frame=WindowRect(0, 0, 800, 600), display_id="d1")
    pill = format_hud_telemetry_pill(
        {"zero_cloud_pct": 85.0, "median_route_ms": 1.4, "estimated_saved_usd": 0.45},
        window_pin=pin,
    )
    assert "Local 85%" in pill and "1.4ms" in pill and "Saved $0.45" in pill and "Pinned #777" in pill


def test_shadow_template_observer_persistence_and_self_healing_replay(tmp_path: Path) -> None:
    # 1. Watch-once shadowing strips coordinates and typed secrets
    obs = ShadowTemplateObserver(min_mutating_steps=2)
    obs.begin_run("Export Daily Report")
    obs.observe_verified_step({"verb": "click", "target": "Export", "x": 120, "y": 80})
    obs.observe_verified_step({"verb": "type", "text": "super-secret-client-name"})
    obs.observe_verified_step({"verb": "click", "target": "Save Draft", "x": 300, "y": 400})
    tpl = obs.finalize_candidate()
    assert tpl is not None
    assert tpl.required_placeholders() == ("control", "text", "control2")

    # 2. Zero-secret JSON persistence round-trip
    saved_path = save_template_json(tpl, tmp_path)
    raw_txt = saved_path.read_text(encoding="utf-8")
    assert "super-secret-client-name" not in raw_txt
    assert "120" not in raw_txt
    reloaded = load_template_json(saved_path)
    assert reloaded == tpl

    # 3. Single-step self-healing fallback when a button was renamed ("Export" -> "Export CSV")
    clicks: list[str] = []
    snap = NativeDesktopSnapshot(
        generation=1,
        app_owner="ReportApp",
        window_id="w1",
        controls=(
            NativeControlSnapshot(label="Export CSV", role="button", x=120, y=80),
            NativeControlSnapshot(label="Save Draft", role="button", x=300, y=400),
        ),
    )

    def _heal(missing_name: str, cur_snap: NativeDesktopSnapshot) -> Optional[NativeControlSnapshot]:
        for c in cur_snap.controls:
            if missing_name.lower() in c.label.lower():
                return c
        return None

    replayer = FlightTemplateReplayer(
        snapshot_fn=lambda: snap,
        latest_generation_fn=lambda: 1,
        approve_fn=lambda _l, _c: True,
        dispatch_fn=lambda act, ctrl, _txt: (clicks.append(ctrl.label) if ctrl else None) or True,
        heal_step_fn=_heal,
    )
    res = replayer.replay(
        reloaded,
        params={"control": "Export", "text": "Q4 Report", "control2": "Save Draft"},
    )
    assert res.ok is True
    assert clicks == ["Export CSV", "Save Draft"]
    assert res.healed_steps == ("{{control}}->Export CSV",)
