"""Section 6 Phase 1: Selective evidence invalidation, event coalescing, staged removals, and rollback."""
from __future__ import annotations

from distr.core.planning.evidence_refresh import (
    apply_refresh_with_rollback,
    coalesce_change_events,
    compute_invalidation_plan,
)


def _sample_state() -> dict:
    return {
        "revision": 5,
        "pages": {
            "home": {"evidence_valid": True, "shared_components": ["SiteHeader", "SiteFooter"], "assets": ["/logo.svg"], "manual_edited": False},
            "orders": {"evidence_valid": True, "shared_components": ["SiteHeader", "SidePanel", "SiteFooter"], "assets": ["/logo.svg"], "manual_edited": True},
            "faq": {"evidence_valid": True, "shared_components": ["SiteHeader", "SiteFooter"], "assets": ["/logo.svg"], "manual_edited": False},
            "old-promo": {"evidence_valid": True, "shared_components": [], "assets": [], "manual_edited": False},
        },
    }


def test_orders_change_leaves_faq_intact_and_coalesces_duplicates():
    events = [
        {"kind": "content", "screen_id": "orders"},
        {"kind": "content", "screen_id": "orders"},  # duplicate
        {"kind": "permission", "screen_id": "orders"},
    ]
    coalesced = coalesce_change_events(events)
    assert len(coalesced) == 2

    res = apply_refresh_with_rollback(_sample_state(), events)
    assert res["status"] == "committed"
    assert res["revision"] == 6
    assert res["plan"]["invalidated"] == ["orders"]
    assert "faq" in res["plan"]["intact"]
    assert res["state"]["pages"]["faq"]["evidence_valid"] is True
    assert res["state"]["pages"]["orders"]["evidence_valid"] is False
    # Manual edits on Orders are preserved rather than blindly overwritten
    assert res["state"]["pages"]["orders"]["manual_preserved"] is True


def test_shared_navigation_refreshes_all_consumers_and_stages_removals():
    events = [
        {"kind": "shared_component", "target": "SiteHeader"},
        {"kind": "remove", "screen_id": "old-promo"},
    ]
    plan = compute_invalidation_plan(_sample_state()["pages"], events)
    assert plan["invalidated"] == ["faq", "home", "orders"]
    assert plan["staged_removals"] == ["old-promo"]
    assert plan["preserved_manual_edits"] == ["orders"]


def test_cancellation_rolls_back_to_one_consistent_revision():
    before = _sample_state()
    cancelled = apply_refresh_with_rollback(
        before,
        [{"kind": "shared_component", "target": "SiteHeader"}],
        cancel_at_step=2,
    )
    assert cancelled["status"] == "cancelled"
    assert cancelled["rolled_back"] is True
    assert cancelled["revision"] == 5
    assert cancelled["state"] == before
    assert all(p["evidence_valid"] is True for p in cancelled["state"]["pages"].values())
