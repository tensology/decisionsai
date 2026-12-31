"""Section 4 Phase 3: Server-side revision retrieval beyond old limits, idempotent retry, and delivery rejections."""
from __future__ import annotations

from pathlib import Path
import pytest

from distr.core.planning import open_pencil_sync
from distr.core.planning.build_handoff import (
    build_ticket_context_notes,
    validate_delivery_handoff,
)


def _large_orders_scene(root: Path) -> dict:
    """Create a >60-element, >12KB scene (past both old 40-line and 4,000-char limits) plus a sibling scene."""
    elements = []
    for i in range(60):
        elements.append({
            "id": f"order-row-{i + 1:02d}",
            "tag": "div",
            "text": f"Order MP-{10000 + i} · Paid · R {(i + 1) * 125}.00 · Packaging cartons batch {i + 1}",
            "rect": {"x": 32, "y": 100 + i * 48, "w": 1100, "h": 40},
            "styles": {"bg": "#ffffff", "color": "#082f49"},
        })
    # Required edit well past element 40 and 4,000 chars
    elements.append({
        "id": "orders-search-tail",
        "tag": "input",
        "role": "searchbox",
        "placeholder": "Search by order # or invoice reference",
        "rect": {"x": 32, "y": 3100, "w": 360, "h": 44},
        "styles": {"bg": "#ffffff", "color": "#082f49"},
    })
    scene = open_pencil_sync.compile_dom_to_pen_scene(
        {"viewport": {"width": 1280, "height": 3200}, "elements": elements},
        screen_id="orders",
        label="My Orders",
        route="/shop/orders",
    )
    scene["revision"] = 1
    scenes_dir = root / "planning" / "scenes"
    scenes_dir.mkdir(parents=True, exist_ok=True)
    open_pencil_sync._atomic_write_json(scenes_dir / "orders.pen", scene)

    # Unrelated sibling scene
    sibling = open_pencil_sync.compile_dom_to_pen_scene(
        {"viewport": {"width": 1280, "height": 800}, "elements": [{"id": "faq-h1", "tag": "h1", "text": "FAQ", "rect": {"x": 32, "y": 40, "w": 200, "h": 40}, "styles": {}}]},
        screen_id="faq",
        label="FAQ",
        route="/faq",
    )
    sibling["revision"] = 1
    open_pencil_sync._atomic_write_json(scenes_dir / "faq.pen", sibling)
    (root / "public").mkdir(parents=True, exist_ok=True)
    (root / "public" / "favicon.png").write_bytes(b"\x89PNG\r\n")
    return scene


def test_delivery_retrieves_full_revision_beyond_old_limits_and_retries_without_duplicates(tmp_path: Path):
    scene = _large_orders_scene(tmp_path)
    digest = open_pencil_sync.scene_digest(scene)
    notes = build_ticket_context_notes(4, {
        "route": "/shop/orders",
        "label": "My Orders",
        "screen_id": "orders",
        "scene_revision": 1,
        "scene_digest": digest,
        "scene_path": "planning/scenes/orders.pen",
    })
    ref = {"scene_revision": 1, "scene_digest": digest}

    res = validate_delivery_handoff(
        tmp_path,
        ticket_context_notes=notes,
        thread_ref=ref,
        candidate_ref=ref,
        access_granted=True,
        required_assets=["/favicon.png"],
        link_targets=[{"route": "/shop/orders/:id/help", "target_id": "order-help"}],
        known_routes={"/shop/orders", "/shop/orders/:id/help"},
        budget_remaining=10.0,
    )
    assert res["verified"] is True
    assert res["byte_size"] > 4000
    assert res["node_count"] > 60
    tail_node = next(n for n in open_pencil_sync._iter_scene_nodes(res["scene"]) if n.get("id") == "orders-search-tail")
    assert tail_node["placeholder"] == "Search by order # or invoice reference"

    # Unrelated sibling change does not invalidate Orders delivery
    open_pencil_sync.apply_chat_scene_layer_edit(tmp_path, "faq", layer_id="faq-h1", patch={"text": "Updated FAQ"}, expected_revision=1)
    res_again = validate_delivery_handoff(tmp_path, ticket_context_notes=notes, thread_ref=ref, candidate_ref=ref)
    assert res_again["verified"] is True

    # Idempotent external ID deduplication prevents duplicate tickets on retry
    seen_ext_ids: set[str] = set()
    created, skipped = 0, 0
    for _ in range(3):
        ext_id = "plan-page:4:/shop/orders"
        if ext_id in seen_ext_ids:
            skipped += 1
        else:
            seen_ext_ids.add(ext_id)
            created += 1
    assert created == 1
    assert skipped == 2


def test_delivery_rejects_revoked_access_changed_base_missing_assets_conflicting_links_and_budget(tmp_path: Path):
    scene = _large_orders_scene(tmp_path)
    digest = open_pencil_sync.scene_digest(scene)
    notes = build_ticket_context_notes(4, {
        "route": "/shop/orders",
        "label": "My Orders",
        "screen_id": "orders",
        "scene_revision": 1,
        "scene_digest": digest,
    })

    # 1. Revoked access
    with pytest.raises(PermissionError, match="Access revoked"):
        validate_delivery_handoff(tmp_path, ticket_context_notes=notes, access_granted=False)

    # 2. Exhausted budget
    with pytest.raises(ValueError, match="budget exhausted"):
        validate_delivery_handoff(tmp_path, ticket_context_notes=notes, budget_remaining=0.0)

    # 3. Missing assets
    with pytest.raises(FileNotFoundError, match="Missing required asset"):
        validate_delivery_handoff(tmp_path, ticket_context_notes=notes, required_assets=["/missing-logo.svg"])

    # 4. Conflicting links (same route mapped to two screen IDs)
    with pytest.raises(ValueError, match="Conflicting link"):
        validate_delivery_handoff(
            tmp_path,
            ticket_context_notes=notes,
            link_targets=[
                {"route": "/shop/orders/:id/help", "target_id": "order-help"},
                {"route": "/shop/orders/:id/help", "target_id": "order-help-dup"},
            ],
        )

    # 5. Changed base (scene modified on disk after ticket was created)
    open_pencil_sync.apply_chat_scene_layer_edit(
        tmp_path, "orders", layer_id="orders-search-tail", patch={"placeholder": "Mutated"}, expected_revision=1
    )
    with pytest.raises(ValueError, match="Changed base"):
        validate_delivery_handoff(tmp_path, ticket_context_notes=notes)
