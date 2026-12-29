"""Phase 4 tests for Sketch-to-Pencil AI composition."""
from __future__ import annotations

from distr.core.planning.sketch_to_pencil import compose_sketch_to_pencil


def test_compose_sketch_to_pencil_with_template_and_erd_bindings() -> None:
    result = compose_sketch_to_pencil(
        title="Order Help",
        route="/shop/orders/help",
        template_name="merrypak-storefront-shell",
        regions=[
            {"type": "heading", "label": "Order Help"},
            {"type": "input", "label": "Order reference", "spec": "Lookup @table:orders.reference"},
            {"type": "table", "label": "Orders summary"},
            {"type": "button", "label": "Submit help request", "variant": "primary"},
        ],
        design_tokens={"colors": {"primary": "#00adef"}},
        erd_tables={"orders": ["reference", "total", "status"]},
        sketch_ref="upload://order-help-sketch.png",
    )

    assert result["template"] == "merrypak-storefront-shell"
    assert 'uses="merrypak-storefront-shell"' in result["dsl"]
    assert 'content "main"' in result["dsl"]
    assert 'erd="orders.reference"' in result["dsl"]
    assert 'state=empty change=add' in result["dsl"]
    assert all(n["change"] == "add" and n["owner"] == "page" for n in result["side_b_nodes"])
    assert any(b["erd"] == "orders.reference" for b in result["proposed_bindings"])


def test_compose_sketch_to_pencil_standalone_uses_none() -> None:
    result = compose_sketch_to_pencil(
        title="Promo Landing",
        template_name="none",
        regions=[{"type": "heading", "label": "Packaging Sale"}],
    )
    assert result["template"] == "none"
    assert "uses=none" in result["dsl"]
    assert 'content "main"' not in result["dsl"]
