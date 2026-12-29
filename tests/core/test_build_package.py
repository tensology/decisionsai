"""Phase 6 tests for deterministic Send-to-Build packages (no 40-line/4k-char truncation, fail-closed validation)."""
from __future__ import annotations

from distr.core.planning.build_package import compile_build_package, validate_build_package


def test_compile_and_validate_large_untruncated_build_package() -> None:
    many_edits = [
        {"layer_id": f"row-{i}", "name": f"Order row {i}", "deltas": {"placeholder": {"before": "old", "after": f"new-{i}"}}}
        for i in range(60)
    ]
    pkg = compile_build_package(
        page_id="orders",
        route="/shop/orders",
        parent_route="/account",
        roles=["customer"],
        template_name="merrypak-storefront-shell",
        side_a_preserve=["header", "nav", "footer"],
        changes={"existing_preserved": ["table-orders", "btn-pdf"], "added": [], "edited": many_edits, "removed": []},
        design_tokens={"colors": {"primary": "#00adef", "surface": "#ffffff", "text": "#000000"}},
        erd_bindings=[{"layer": "search-orders", "erd": "orders.reference"}],
        element_notes=[{"layer": "search-orders", "spec": "Filter @table:orders.reference and keep @page:orders intact"}],
        source_revision="rev-abc123",
    )

    assert len(pkg["double_sided"]["side_b_changes"]["edited"]) == 60
    assert pkg["revision_digest"]
    check = validate_build_package(
        pkg,
        expected_digest=pkg["revision_digest"],
        current_source_revision="rev-abc123",
        known_erd_tables={"orders"},
        known_pages={"orders", "order-help"},
    )
    assert check["ok"] is True
    assert check["errors"] == []


def test_validate_build_package_fails_closed_on_tamper_stale_unsaved_or_broken_mention() -> None:
    pkg = compile_build_package(
        page_id="orders",
        route="/shop/orders",
        element_notes=[{"spec": "Lookup @table:ghost.id"}],
        source_revision="rev-old",
        unsaved_edits=True,
    )
    pkg["route"] = "/tampered"
    check = validate_build_package(
        pkg,
        current_source_revision="rev-new",
        known_erd_tables={"orders"},
    )
    assert check["ok"] is False
    joined = " ".join(check["errors"])
    assert "unsaved edits" in joined.lower()
    assert "digest mismatch" in joined.lower()
    assert "stale source revision" in joined.lower()
    assert "@table:ghost.id" in joined
