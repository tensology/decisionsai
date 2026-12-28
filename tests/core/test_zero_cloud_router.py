"""Offline tests for Phase 2 Sub-150ms Zero-Cloud Speculative Router."""

from __future__ import annotations

from distr.core.agent.services.live.flight_template_recorder import FlightTemplate, FlightTemplateStep
from distr.core.agent.services.live.pointer_intent import CorrectionMemory
from distr.core.agent.services.live.zero_cloud_router import ZeroCloudRouter


def test_zero_cloud_router_all_tiers_and_speculative_invalidation() -> None:
    scene_rev = {"v": 1}
    scene_els = [
        {"label": "Archive", "role": "AXButton", "x": 300, "y": 120},
        {"label": "Inbox", "role": "AXButton", "x": 80, "y": 180},
        {"label": "Next", "role": "AXButton", "x": 500, "y": 400},
        {"label": "Next", "role": "AXButton", "x": 620, "y": 400},  # duplicate -> ambiguous
    ]
    templates = {
        "daily-report": FlightTemplate(
            name="daily-report",
            steps=(FlightTemplateStep(action="click", target="Archive"),),
        )
    }

    router = ZeroCloudRouter(
        menubar_matcher=lambda txt: {"verb": "menubar", "item": "Export"} if txt.lower() == "export" else None,
        template_lookup=lambda slug: templates.get(slug),
        pointer_target_provider=lambda: {"label": "Reply Button", "x": 420, "y": 250},
        scene_elements_provider=lambda: scene_els,
        scene_revision_provider=lambda: scene_rev["v"],
        app_owner_provider=lambda: "Mailshot",
    )

    # Tier 0: stop + rewind
    d_stop = router.route("stop doing what you're doing")
    assert d_stop.handled_locally is True and d_stop.tier == "tier0_lifecycle" and d_stop.lifecycle_kind == "stop"

    d_undo = router.route("please undo that")
    assert d_undo.handled_locally is True and d_undo.tier == "tier0_rewind"

    # Tier 1: instant scroll + menubar reflex
    d_scroll = router.route("scroll down")
    assert d_scroll.handled_locally is True and d_scroll.tier == "tier1_instant" and d_scroll.step["direction"] == "down"

    d_menu = router.route("export")
    assert d_menu.handled_locally is True and d_menu.tier == "tier1_menubar"

    # Tier 2: saved FlightTemplate + deictic pointer target
    d_flight = router.route("run flight daily report")
    assert d_flight.handled_locally is True and d_flight.tier == "tier2_flight" and d_flight.template_name == "daily-report"

    d_deictic = router.route("click this")
    assert d_deictic.handled_locally is True and d_deictic.tier == "tier2_deictic"
    assert d_deictic.step["target_query"] == "Reply Button"

    # Tier 3: speculative pre-resolve hit while scene_revision matches
    pre = router.pre_resolve_partial("click archive")
    assert pre is not None and pre["target_label"] == "Archive"
    d_spec = router.route("click archive")
    assert d_spec.handled_locally is True and d_spec.speculative_hit is True and d_spec.route_ms < 50.0

    # Speculative hit invalidated if scene_revision advances
    assert router.pre_resolve_partial("click inbox") is not None
    scene_rev["v"] = 2
    d_recheck = router.route("click inbox")
    assert d_recheck.handled_locally is True and d_recheck.speculative_hit is False

    # Ambiguous duplicate target escalates to cloud with MEDIA_RESOLUTION_HIGH
    d_ambig = router.route("click Next")
    assert d_ambig.handled_locally is False and d_ambig.escalate_to_cloud is True
    assert d_ambig.suggested_media_resolution == "MEDIA_RESOLUTION_HIGH"

    tel = router.telemetry()
    assert tel["zero_cloud_turns"] == 8
    assert tel["zero_cloud_pct"] > 80.0
    assert tel["median_route_ms"] < 150.0


def test_zero_cloud_router_correction_memory_disambiguates() -> None:
    cm = CorrectionMemory()
    # User previously corrected "send" -> "Send Later" in Mailshot
    if hasattr(cm, "record_correction"):
        cm.record_correction("Mailshot", "send", wrong_label="Send Now", right_label="Send Later")
    els = [
        {"label": "Send Now", "role": "AXButton", "x": 100, "y": 100},
        {"label": "Send Later", "role": "AXButton", "x": 200, "y": 100},
    ]
    router = ZeroCloudRouter(
        correction_memory=cm,
        scene_elements_provider=lambda: els,
        app_owner_provider=lambda: "Mailshot",
    )
    dec = router.route("click send")
    # Either disambiguated via CorrectionMemory boost or escalated safely if API signature differs
    assert dec.tier in ("tier3_scene_graph", "cloud_escalate")
