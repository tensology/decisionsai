"""Section 4 Phase 2: Freeze build intent contract and worker-context sanitization."""
from __future__ import annotations

import json
import pytest

from distr.core.planning.build_handoff import (
    build_ticket_context_notes,
    freeze_build_intent,
    sanitize_worker_context,
)


def test_freeze_build_intent_rejects_pending_edits_and_reports_only_genuine_missing_decisions():
    with pytest.raises(ValueError, match="pending edits"):
        freeze_build_intent(
            screen_id="order-help",
            route="/shop/orders/:id/help",
            label="Order help",
            scene_revision=2,
            scene_digest="abc123",
            has_pending_edits=True,
        )

    incomplete = freeze_build_intent(
        screen_id="order-help",
        route="/shop/orders/:id/help",
        label="Order help",
        scene_revision=2,
        scene_digest="abc123",
    )
    assert len(incomplete["missing_decisions"]) == 3  # roles, acceptance_checks, allowed_files

    complete = freeze_build_intent(
        screen_id="order-help",
        route="/shop/orders/:id/help",
        label="Order help",
        scene_revision=2,
        scene_digest="abc123",
        scene_path="planning/scenes/order-help.pen",
        layer_ids=["site-header", "help-heading", "order-summary", "back-to-orders", "site-footer"],
        roles=["customer"],
        entry_links=[{"from": "/shop/orders", "label": "Order help"}],
        exit_links=[{"to": "/shop/orders", "label": "Back to orders"}],
        responsive_layouts=[1280, 390],
        components=["SiteHeader", "SidePanel", "OrderSummary", "SiteFooter"],
        assets=["/favicon.png"],
        events=[{"name": "click:back-to-orders", "target": "/shop/orders"}],
        bindings=["order.selected.reference", "order.selected.payment_status"],
        validation=["Order ID must belong to signed-in customer"],
        requirements=["FRAC-ORDERS-HELP-1"],
        allowed_files=["frontend/src/pages/shop/order_help.jsx", "frontend/src/App.jsx"],
        acceptance_checks=["Customer can open Order help from My Orders and return with filters intact"],
        must_stay_unchanged=["Global header search", "Checkout flow"],
    )
    assert complete["missing_decisions"] == []
    assert complete["intent_digest"]
    assert complete["responsive_layouts"] == [1280, 390]
    assert complete["must_stay_unchanged"] == ["Global header search", "Checkout flow"]


def test_sanitize_worker_context_strips_credentials_and_independent_review_answers():
    dirty = {
        "screen_id": "orders",
        "password": "super-secret-password",
        "api_key": "sk-1234567890abcdef123456",
        "review_answers": {"expected": "PASS", "hidden_check": "check-42"},
        "expected_review_verdict": "fail_if_missing_pdf",
        "oracle_answers": ["secret-rubric"],
        "nested": {
            "note": "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTYifQ.sig",
            "bot_token": "999999:AAFakeToken",
            "keep": "Orders placeholder update",
        },
    }
    clean = sanitize_worker_context(dirty)
    assert "password" not in clean
    assert "api_key" not in clean
    assert "review_answers" not in clean
    assert "expected_review_verdict" not in clean
    assert "oracle_answers" not in clean
    assert "bot_token" not in clean["nested"]
    assert "eyJhbGci" not in clean["nested"]["note"]
    assert "[REDACTED]" in clean["nested"]["note"]
    assert clean["nested"]["keep"] == "Orders placeholder update"

    notes = json.loads(build_ticket_context_notes(4, {
        "route": "/shop/orders",
        "label": "My Orders",
        "screen_id": "orders",
        "scene_revision": 2,
        "scene_digest": "dig-2",
        "scene_path": "planning/scenes/orders.pen",
        "frozen_intent": dirty,
    }))
    assert notes["plan_handoff"]["scene_revision"] == 2
    assert notes["plan_handoff"]["scene_digest"] == "dig-2"
    assert "password" not in notes["plan_handoff"]["frozen_intent"]
    assert "review_answers" not in notes["plan_handoff"]["frozen_intent"]
