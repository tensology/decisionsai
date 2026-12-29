"""Phase 8 End-to-End Merrypak Pilot Verification (Jobs 1 & 2, run twice for determinism)."""
from __future__ import annotations

import copy
import json
from pathlib import Path

from distr.core.planning.build_package import compile_build_package, validate_build_package
from distr.core.planning.design_contract import (
    emit_design_md,
    extract_tokens_from_layout,
    split_template_and_content,
    validate_design_contract,
)
from distr.core.planning.open_pencil_sync import compile_double_sided_scene, diff_double_sided_scenes
from distr.core.planning.sketch_to_pencil import compose_sketch_to_pencil


def _load_merrypak_orders_layout(viewport: str = "desktop") -> dict | None:
    candidates = [
        Path.home() / ".decisions/evidence/pencil-phase4/2",
        Path("/Users/paul/.decisions/evidence/pencil-phase4/2"),
    ]
    folder = next((c for c in candidates if c.is_dir()), None)
    if folder is None:
        return None
    for path in sorted(folder.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        job = data.get("job") or {}
        if (
            job.get("page_id") == "1d03c8bf47a4914ebac52960"
            and job.get("state") == "orders-filled"
            and job.get("viewport") == viewport
        ):
            return data.get("layout")
    return None


def _run_pilot_once() -> tuple[str, str]:
    layout_desktop = _load_merrypak_orders_layout("desktop")
    layout_phone = _load_merrypak_orders_layout("phone")
    assert layout_desktop is not None and layout_phone is not None, "Merrypak Orders evidence must exist"

    # 1. Extract and validate Merrypak DESIGN.md contract at both widths
    tokens_desktop = extract_tokens_from_layout(layout_desktop)
    tokens_phone = extract_tokens_from_layout(layout_phone)
    assert validate_design_contract(tokens_desktop)["ok"] is True
    assert validate_design_contract(tokens_phone)["ok"] is True
    design_md = emit_design_md(
        "Merrypak",
        tokens_desktop,
        template_name="merrypak-storefront-shell",
        reference_route="/shop/orders",
    )
    assert 'primary: "#00adef"' in design_md

    # 2. Verify Double-Sided Side A (shell) vs Side B (content) split on real Merrypak DOM
    split_d = split_template_and_content(layout_desktop, template_name="merrypak-storefront-shell")
    split_p = split_template_and_content(layout_phone, template_name="merrypak-storefront-shell")
    assert split_d["side_a_count"] > 100 and split_d["side_b_count"] > 20
    assert split_p["side_a_count"] > 80 and split_p["side_b_count"] > 20

    # 3. Pilot Job 1: Edit ONLY Search orders placeholder in Side B, preserve Side A global search
    element_map = {
        "v": 1,
        "viewport": {"width": 1280, "height": 800},
        "source_file": "frontend/src/pages/OrdersPage.tsx",
        "elements": [
            {
                "id": "hdr-shell",
                "selector": "header.site-header",
                "tag": "header",
                "role": "banner",
                "text": "",
                "rect": {"x": 0, "y": 0, "w": 1280, "h": 138},
                "styles": {"bg": "#00adef", "display": "flex"},
            },
            {
                "id": "global-search",
                "selector": "input.global-search",
                "tag": "input",
                "role": "searchbox",
                "text": "Search for products",
                "rect": {"x": 384, "y": 67, "w": 596, "h": 52},
                "styles": {"bg": "#ffffff"},
            },
            {
                "id": "orders-main",
                "selector": "main.orders-content",
                "tag": "main",
                "role": "main",
                "text": "",
                "rect": {"x": 64, "y": 178, "w": 1152, "h": 300},
                "styles": {"bg": "#ffffff"},
            },
            {
                "id": "search-orders",
                "selector": "input.search-orders",
                "tag": "input",
                "role": "searchbox",
                "text": "Search orders",
                "rect": {"x": 81, "y": 253, "w": 320, "h": 40},
                "styles": {"bg": "#ffffff"},
            },
        ],
    }
    baseline = compile_double_sided_scene(
        element_map,
        screen_id="merrypak_orders",
        label="My Orders",
        route="/shop/orders",
        template_name="merrypak-storefront-shell",
        design_tokens=tokens_desktop,
    )
    edited = copy.deepcopy(baseline)
    search_node = edited["double_sided"]["side_b"]["children"][0]["children"][0]
    search_node["characters"] = "Search by order reference"
    search_node["change"] = "edit"

    diff = diff_double_sided_scenes(baseline, edited)
    assert diff["template_blast_radius"] is False
    assert len(diff["side_b"]["edited"]) == 1
    assert len(diff["side_a"]["existing_preserved"]) >= 2

    pkg_job1 = compile_build_package(
        page_id="merrypak_orders",
        route="/shop/orders",
        parent_route="/account",
        roles=["customer"],
        template_name="merrypak-storefront-shell",
        side_a_preserve=diff["side_a"]["existing_preserved"],
        changes=diff["side_b"],
        design_tokens=tokens_desktop,
        erd_bindings=[{"layer": "search-orders", "erd": "orders.reference"}],
        element_notes=[{"layer": "search-orders", "spec": "Update placeholder for @table:orders.reference"}],
        source_revision="merrypak-rev-1",
    )
    check1 = validate_build_package(
        pkg_job1,
        expected_digest=pkg_job1["revision_digest"],
        current_source_revision="merrypak-rev-1",
        known_erd_tables={"orders"},
        known_pages={"merrypak_orders", "order-help"},
    )
    assert check1["ok"] is True

    # 4. Pilot Job 2: Compose new Order Help page via Sketch-to-Pencil + Value/Workflow chain
    composed = compose_sketch_to_pencil(
        title="Order Help",
        route="/shop/orders/help",
        template_name="merrypak-storefront-shell",
        regions=[
            {"type": "heading", "label": "Order Help"},
            {"type": "input", "label": "Order reference"},
            {"type": "button", "label": "Submit help request", "variant": "primary"},
            {"type": "link", "label": "Back to orders"},
        ],
        design_tokens=tokens_desktop,
        erd_tables={"orders": ["reference", "status", "total"]},
    )
    pkg_job2 = compile_build_package(
        page_id=composed["page_id"],
        route=composed["route"],
        parent_route="/shop/orders",
        roles=["customer"],
        template_name=composed["template"],
        side_a_preserve=["header", "nav", "footer"],
        changes={"existing_preserved": [], "added": composed["side_b_nodes"], "edited": [], "removed": []},
        design_tokens=tokens_desktop,
        erd_bindings=composed["proposed_bindings"],
        value_flow={
            "nodes": [
                {"id": "trig_help", "kind": "trigger", "title": "Submit Help Request"},
                {"id": "rule_owner", "kind": "value_rule", "title": "Verify Order Ownership"},
                {"id": "erd_ticket", "kind": "data_erd", "title": "Create Support Ticket"},
                {"id": "out_done", "kind": "outcome", "title": "Show Confirmation"},
            ],
            "wires": [
                {"from": "trig_help", "to": "rule_owner", "port": "record"},
                {"from": "rule_owner", "to": "erd_ticket", "port": "pass"},
                {"from": "erd_ticket", "to": "out_done", "port": "record"},
            ],
        },
        element_notes=[{"layer": "btn-submit", "spec": "Validate @table:orders.reference before creating ticket"}],
        source_revision="merrypak-rev-1",
    )
    check2 = validate_build_package(
        pkg_job2,
        expected_digest=pkg_job2["revision_digest"],
        current_source_revision="merrypak-rev-1",
        known_erd_tables={"orders"},
        known_pages={"merrypak_orders", "order-help"},
    )
    assert check2["ok"] is True
    return pkg_job1["revision_digest"], pkg_job2["revision_digest"]


def test_merrypak_pilot_jobs_1_and_2_pass_twice_deterministically() -> None:
    run1 = _run_pilot_once()
    run2 = _run_pilot_once()
    assert run1 == run2, "Both pilot jobs must produce identical deterministic revision digests across two independent runs"
