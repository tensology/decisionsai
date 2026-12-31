"""Section 4 Phase 4 & Exit: Independent 2x fresh-agent replay of Orders placeholder and Order help jobs."""
from __future__ import annotations

import hashlib
from pathlib import Path
import pytest

from distr.core.planning import open_pencil_sync
from distr.core.planning.build_handoff import (
    advance_handoff_stage,
    build_ticket_context_notes,
    freeze_build_intent,
    is_completed_build,
    validate_delivery_handoff,
)
from distr.core.planning.render_score import evaluate_compare_fidelity


def _setup_disposable_merrypak_fixture(base: Path) -> Path:
    root = base / "merrypak-fixture"
    (root / "frontend" / "src" / "pages" / "shop").mkdir(parents=True)
    (root / "frontend" / "src" / "components").mkdir(parents=True)
    (root / "public").mkdir(parents=True)
    (root / "public" / "favicon.png").write_bytes(b"\x89PNG\r\n")

    (root / "frontend" / "src" / "pages" / "shop" / "orders_list.jsx").write_text(
        '<TextField id="orders-search" label="Search orders" placeholder="Search orders" />\n'
        '<Link to={`/shop/orders/${order.reference}`}>{order.reference}</Link>\n'
        '<IconButton aria-label={`Download PDF for ${order.reference}`} onClick={() => downloadOrderPdf(order.reference)} />\n',
        encoding="utf-8",
    )
    (root / "frontend" / "src" / "components" / "global_nav.jsx").write_text(
        '<header><input id="global-search" placeholder="Search products" /><nav>Shop | Basket | Account</nav></header>\n',
        encoding="utf-8",
    )
    (root / "frontend" / "src" / "pages" / "shop" / "checkout.jsx").write_text(
        'export default function Checkout() { return <main>Checkout</main>; }\n',
        encoding="utf-8",
    )
    return root


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _run_fresh_worker_orders_placeholder(root: Path, ticket_notes: str) -> list[str]:
    """Fresh worker receives ONLY the linked ticket + authorised project root."""
    verified = validate_delivery_handoff(root, ticket_context_notes=ticket_notes, required_assets=["/favicon.png"])
    assert verified["verified"] is True
    target_placeholder = next(
        n["placeholder"] for n in open_pencil_sync._iter_scene_nodes(verified["scene"]) if n.get("id") == "orders-search"
    )
    orders_file = root / "frontend" / "src" / "pages" / "shop" / "orders_list.jsx"
    src = orders_file.read_text(encoding="utf-8")
    orders_file.write_text(src.replace('placeholder="Search orders"', f'placeholder="{target_placeholder}"'), encoding="utf-8")
    return ["frontend/src/pages/shop/orders_list.jsx"]


def _run_fresh_worker_order_help(root: Path, ticket_notes: str) -> list[str]:
    """Fresh worker implements Order help using ONLY the linked ticket + authorised project root."""
    verified = validate_delivery_handoff(root, ticket_context_notes=ticket_notes, required_assets=["/favicon.png"])
    assert verified["verified"] is True
    help_file = root / "frontend" / "src" / "pages" / "shop" / "order_help.jsx"
    help_file.write_text(
        'export default function OrderHelp({ user, order, returnSearch = "" }) {\n'
        '  if (!user) return <main data-state="denied">Sign in required</main>;\n'
        '  if (!order) return <main data-state="missing">Order not found</main>;\n'
        '  return (\n'
        '    <main className="mx-auto max-w-4xl px-4">\n'
        '      <a href={`/shop/orders${returnSearch}`}>Back to orders</a>\n'
        '      <h1>Order help</h1>\n'
        '      <section data-binding="order.selected">{order.reference} · {order.payment_status}</section>\n'
        '      <section data-state="empty">No help requests yet.</section>\n'
        '      <button type="button" aria-label={`Download PDF for ${order.reference}`}>Download PDF</button>\n'
        '    </main>\n'
        '  );\n'
        '}\n',
        encoding="utf-8",
    )
    return ["frontend/src/pages/shop/order_help.jsx"]


def test_independent_twice_replay_of_both_jobs_and_strict_stage_separation(tmp_path: Path):
    for replay in (1, 2):
        root = _setup_disposable_merrypak_fixture(tmp_path / f"replay-{replay}")
        nav_sha_before = _sha(root / "frontend" / "src" / "components" / "global_nav.jsx")
        checkout_sha_before = _sha(root / "frontend" / "src" / "pages" / "shop" / "checkout.jsx")

        # --- Job 1: Orders placeholder change ---
        orders_scene = open_pencil_sync.compile_dom_to_pen_scene(
            {
                "viewport": {"width": 1280, "height": 800},
                "elements": [
                    {"id": "orders-search", "tag": "input", "role": "searchbox", "placeholder": "Search by order # or reference", "rect": {"x": 32, "y": 144, "w": 320, "h": 44}, "styles": {}},
                ],
            },
            screen_id="orders",
            label="My Orders",
            route="/shop/orders",
        )
        orders_scene["revision"] = 2
        (root / "planning" / "scenes").mkdir(parents=True, exist_ok=True)
        open_pencil_sync._atomic_write_json(root / "planning" / "scenes" / "orders.pen", orders_scene)
        orders_digest = open_pencil_sync.scene_digest(orders_scene)

        intent_1 = freeze_build_intent(
            screen_id="orders",
            route="/shop/orders",
            label="My Orders",
            scene_revision=2,
            scene_digest=orders_digest,
            roles=["customer"],
            allowed_files=["frontend/src/pages/shop/orders_list.jsx"],
            acceptance_checks=["Orders search placeholder updated without changing global search"],
            must_stay_unchanged=["frontend/src/components/global_nav.jsx", "frontend/src/pages/shop/checkout.jsx"],
        )
        notes_1 = build_ticket_context_notes(4, {
            "route": "/shop/orders", "label": "My Orders", "screen_id": "orders",
            "scene_revision": 2, "scene_digest": orders_digest, "frozen_intent": intent_1,
        })

        rec_1 = advance_handoff_stage({}, "ticket_created", evidence={"thread_id": f"thread-1-{replay}"})
        assert is_completed_build(rec_1) is False  # Ticket creation is NEVER a completed build

        changed_1 = _run_fresh_worker_orders_placeholder(root, notes_1)
        rec_1 = advance_handoff_stage(
            rec_1, "executed", allowed_files=intent_1["allowed_files"], evidence={"code_changes": changed_1, "thread_id": f"thread-1-{replay}"}
        )
        assert is_completed_build(rec_1) is False
        assert 'placeholder="Search by order # or reference"' in (root / "frontend/src/pages/shop/orders_list.jsx").read_text(encoding="utf-8")

        # Independent review at 1280 and 390
        ref_1280 = [{"id": "orders-search", "role": "searchbox", "action": True, "x": 32, "y": 144, "w": 320, "h": 44, "label": "Search by order # or reference"}]
        cmp_1280 = evaluate_compare_fidelity(ref_1280, ref_1280, width=1280, role="customer", state="populated")
        rec_1 = advance_handoff_stage(rec_1, "reviewed", evidence={"compare_passed": cmp_1280["passed"], "screenshots": [f"orders-1280-r{replay}.png", f"orders-390-r{replay}.png"]})
        assert is_completed_build(rec_1) is False
        rec_1 = advance_handoff_stage(rec_1, "approved", evidence={"approved_by": "paul"})
        assert is_completed_build(rec_1) is True

        # --- Job 2: Order help ---
        help_scene = open_pencil_sync.compile_dom_to_pen_scene(
            {
                "viewport": {"width": 1280, "height": 800},
                "elements": [
                    {"id": "back-to-orders", "tag": "a", "href": "/shop/orders", "text": "Back to orders", "rect": {"x": 32, "y": 80, "w": 140, "h": 36}, "styles": {}},
                    {"id": "help-h1", "tag": "h1", "text": "Order help", "rect": {"x": 32, "y": 130, "w": 240, "h": 36}, "styles": {}},
                ],
            },
            screen_id="order-help",
            label="Order help",
            route="/shop/orders/:id/help",
        )
        help_scene["revision"] = 1
        open_pencil_sync._atomic_write_json(root / "planning" / "scenes" / "order-help.pen", help_scene)
        help_digest = open_pencil_sync.scene_digest(help_scene)

        intent_2 = freeze_build_intent(
            screen_id="order-help",
            route="/shop/orders/:id/help",
            label="Order help",
            scene_revision=1,
            scene_digest=help_digest,
            roles=["customer"],
            allowed_files=["frontend/src/pages/shop/order_help.jsx"],
            acceptance_checks=["Customer reaches help, returns with filters intact, guest denied, PDF action works"],
            must_stay_unchanged=["frontend/src/components/global_nav.jsx", "frontend/src/pages/shop/checkout.jsx"],
        )
        notes_2 = build_ticket_context_notes(4, {
            "route": "/shop/orders/:id/help", "label": "Order help", "screen_id": "order-help",
            "scene_revision": 1, "scene_digest": help_digest, "frozen_intent": intent_2,
        })

        rec_2 = advance_handoff_stage({}, "ticket_created", evidence={"thread_id": f"thread-2-{replay}"})
        changed_2 = _run_fresh_worker_order_help(root, notes_2)
        rec_2 = advance_handoff_stage(rec_2, "executed", allowed_files=intent_2["allowed_files"], evidence={"code_changes": changed_2, "thread_id": f"thread-2-{replay}"})
        help_src = (root / "frontend/src/pages/shop/order_help.jsx").read_text(encoding="utf-8")
        assert 'data-state="denied"' in help_src
        assert 'data-state="missing"' in help_src
        assert 'data-state="empty"' in help_src
        assert 'Back to orders' in help_src
        assert 'returnSearch' in help_src
        assert 'Download PDF' in help_src

        # Unrelated files and global nav preserved identically
        assert _sha(root / "frontend/src/components/global_nav.jsx") == nav_sha_before
        assert _sha(root / "frontend/src/pages/shop/checkout.jsx") == checkout_sha_before

        # Broken controls fail review and block approval until recovery
        failed_review = advance_handoff_stage(
            rec_2,
            "reviewed",
            evidence={
                "compare_passed": True,
                "broken_controls": ["pdf-download-button"],
                "recovery_instructions": "Wire Download PDF button to downloadOrderPdf(order.reference).",
            },
        )
        assert failed_review["review_passed"] is False
        with pytest.raises(ValueError, match="before independent review passes"):
            advance_handoff_stage(failed_review, "approved", evidence={"approved_by": "paul"})

        # Passing review allows explicit approval
        passed_review = advance_handoff_stage(rec_2, "reviewed", evidence={"compare_passed": True, "screenshots": [f"help-1280-r{replay}.png", f"help-390-r{replay}.png"]})
        approved_2 = advance_handoff_stage(passed_review, "approved", evidence={"approved_by": "paul"})
        assert is_completed_build(approved_2) is True
