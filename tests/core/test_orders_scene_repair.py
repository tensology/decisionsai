"""Section 3 Phase 2: Merrypak Orders multi-state (populated/empty/denied/loading/failure)
dual-viewport (1280/390px) scene compilation, metadata exclusion, and repair states."""
from __future__ import annotations

from pathlib import Path

from distr.core.planning import open_pencil_sync


def _orders_variant_map(state: str, width: int) -> dict:
    is_phone = width <= 420
    header_h = 64 if is_phone else 72
    footer_y = 920 if is_phone else 820
    elements = [
        # Synthetic route metadata that MUST be excluded from artwork
        {
            "id": "meta-route-banner",
            "tag": "div",
            "route_metadata": True,
            "text": "Route: /shop/orders",
            "rect": {"x": 0, "y": 0, "w": width, "h": 24},
            "styles": {},
        },
        # Shared branded header + global search (distinct from orders-search)
        {
            "id": "site-header",
            "tag": "header",
            "role": "banner",
            "sharedComponent": "SiteHeader",
            "text": "Merrypak",
            "rect": {"x": 0, "y": 0, "w": width, "h": header_h},
            "styles": {"bg": "#00adef", "color": "#ffffff"},
        },
        {
            "id": "global-search",
            "tag": "input",
            "role": "searchbox",
            "placeholder": "Search products",
            "ariaLabel": "Search products",
            "icon": "SearchIcon",
            "binding": "catalogue.global_search",
            "rect": {"x": 16 if is_phone else 240, "y": 14, "w": width - 32 if is_phone else 420, "h": 40},
            "styles": {"bg": "#ffffff", "color": "#082f49", "radius": "6px"},
        },
    ]

    if state == "denied":
        elements.extend([
            {
                "id": "denied-heading",
                "tag": "h1",
                "text": "Sign in required",
                "rect": {"x": 24, "y": header_h + 32, "w": width - 48, "h": 36},
                "styles": {"color": "#082f49", "fontSize": "24px", "fontWeight": "700"},
            },
            {
                "id": "denied-cta",
                "tag": "a",
                "href": "/login?next=/shop/orders",
                "text": "Sign in to view your orders",
                "rect": {"x": 24, "y": header_h + 84, "w": 240, "h": 44},
                "styles": {"bg": "#00adef", "color": "#ffffff", "radius": "6px"},
            },
        ])
    else:
        elements.extend([
            {
                "id": "orders-heading",
                "tag": "h1",
                "text": "My Orders",
                "rect": {"x": 16 if is_phone else 32, "y": header_h + 24, "w": 240, "h": 36},
                "styles": {"color": "#082f49", "fontSize": "24px", "fontWeight": "700"},
            },
            {
                "id": "orders-search",
                "tag": "input",
                "role": "searchbox",
                "placeholder": "Search orders",
                "ariaLabel": "Search orders",
                "binding": "orders.search_query",
                "rect": {"x": 16 if is_phone else 32, "y": header_h + 72, "w": width - 32 if is_phone else 320, "h": 44},
                "styles": {"bg": "#ffffff", "color": "#082f49", "radius": "6px"},
            },
        ])
        if state == "populated":
            if is_phone:
                elements.extend([
                    {
                        "id": "orders-mobile-row-1",
                        "tag": "div",
                        "repeat": "orders[]",
                        "binding": "orders[0]",
                        "rect": {"x": 16, "y": header_h + 132, "w": width - 32, "h": 116},
                        "styles": {"bg": "#ffffff", "radius": "8px"},
                    },
                    {
                        "id": "order-ref-1",
                        "tag": "a",
                        "href": "/shop/orders/MP-10421",
                        "text": "MP-10421",
                        "binding": "orders[0].reference",
                        "rect": {"x": 28, "y": header_h + 144, "w": 120, "h": 24},
                        "styles": {"color": "#075985", "fontWeight": "600"},
                    },
                    {
                        "id": "order-pdf-1",
                        "tag": "button",
                        "role": "button",
                        "icon": "DownloadIcon",
                        "ariaLabel": "Download PDF for MP-10421",
                        "text": "PDF",
                        "rect": {"x": width - 72, "y": header_h + 188, "w": 44, "h": 44},
                        "styles": {"color": "#075985"},
                    },
                ])
            else:
                cols = ["Reference", "Payment", "Placed", "Items", "Total", "PDF"]
                for idx, col in enumerate(cols):
                    elements.append({
                        "id": f"orders-col-{idx + 1}",
                        "tag": "th",
                        "text": col,
                        "rect": {"x": 32 + idx * 195, "y": header_h + 132, "w": 190, "h": 36},
                        "styles": {"color": "#082f49", "fontWeight": "600"},
                    })
                elements.extend([
                    {
                        "id": "orders-row-1",
                        "tag": "div",
                        "repeat": "orders[]",
                        "binding": "orders[0]",
                        "rect": {"x": 32, "y": header_h + 172, "w": 1170, "h": 52},
                        "styles": {"bg": "#ffffff"},
                    },
                    {
                        "id": "order-ref-1",
                        "tag": "a",
                        "href": "/shop/orders/MP-10421",
                        "text": "MP-10421",
                        "binding": "orders[0].reference",
                        "rect": {"x": 40, "y": header_h + 184, "w": 160, "h": 24},
                        "styles": {"color": "#075985", "fontWeight": "600"},
                    },
                    {
                        "id": "order-status-1",
                        "tag": "span",
                        "sharedComponent": "OrderStatusBadge",
                        "text": "Paid",
                        "binding": "orders[0].payment_status",
                        "rect": {"x": 230, "y": header_h + 184, "w": 84, "h": 24},
                        "styles": {"bg": "#f0fdf4", "color": "#14532d", "radius": "6px"},
                    },
                    {
                        "id": "order-pdf-1",
                        "tag": "button",
                        "role": "button",
                        "icon": "DownloadIcon",
                        "ariaLabel": "Download PDF for MP-10421",
                        "text": "Download PDF",
                        "rect": {"x": 1030, "y": header_h + 176, "w": 44, "h": 44},
                        "styles": {"color": "#075985"},
                    },
                    {
                        "id": "orders-pagination",
                        "tag": "nav",
                        "role": "navigation",
                        "sharedComponent": "TablePagination",
                        "text": "1-10 of 24",
                        "binding": "orders.pagination",
                        "rect": {"x": 32, "y": header_h + 236, "w": 1170, "h": 48},
                        "styles": {"color": "#082f49"},
                    },
                ])
        elif state == "empty":
            elements.extend([
                {
                    "id": "orders-empty-title",
                    "tag": "h2",
                    "text": "No orders yet",
                    "rect": {"x": 32, "y": header_h + 140, "w": 300, "h": 28},
                    "styles": {"color": "#082f49", "fontWeight": "600"},
                },
                {
                    "id": "orders-empty-cta",
                    "tag": "a",
                    "href": "/",
                    "text": "Browse products",
                    "rect": {"x": 32, "y": header_h + 180, "w": 160, "h": 44},
                    "styles": {"color": "#075985"},
                },
            ])
        elif state == "loading":
            elements.append({
                "id": "orders-loading-status",
                "tag": "p",
                "role": "status",
                "text": "Loading orders...",
                "rect": {"x": 32, "y": header_h + 140, "w": 240, "h": 28},
                "styles": {"color": "#082f49"},
            })
        elif state == "failure":
            elements.extend([
                {
                    "id": "orders-error-alert",
                    "tag": "div",
                    "role": "alert",
                    "text": "Orders could not be loaded.",
                    "rect": {"x": 32, "y": header_h + 140, "w": width - 64, "h": 56},
                    "styles": {"bg": "#fef2f2", "color": "#991b1b"},
                },
                {
                    "id": "orders-retry-btn",
                    "tag": "button",
                    "role": "button",
                    "text": "Try again",
                    "rect": {"x": 32, "y": header_h + 208, "w": 120, "h": 44},
                    "styles": {"color": "#075985"},
                },
            ])

    # Shared branded footer at the bottom of every state and viewport
    elements.append({
        "id": "site-footer",
        "tag": "footer",
        "role": "contentinfo",
        "sharedComponent": "SiteFooter",
        "text": "Merrypak Packaging Solutions",
        "rect": {"x": 0, "y": footer_y, "w": width, "h": 80},
        "styles": {"bg": "#082f49", "color": "#ffffff"},
    })
    return {"viewport": {"width": width, "height": footer_y + 80}, "elements": elements}


def test_orders_multi_state_dual_viewport_preserves_structure_and_excludes_route_metadata():
    states = ["populated", "empty", "denied", "loading", "failure"]
    viewports = [1280, 390]
    variants = [
        {"state": st, "element_map": _orders_variant_map(st, vp)}
        for st in states
        for vp in viewports
    ]
    scene = open_pencil_sync.compile_multi_state_pen_scene(
        variants,
        screen_id="orders",
        label="My Orders",
        route="/shop/orders",
        source_file="frontend/src/pages/shop/orders_list.jsx",
        permissions={"roles": ["customer"], "access": "authenticated", "denied_behavior": "redirect_login"},
    )
    doc = scene["document"]
    assert doc["states"] == states
    assert doc["viewports"] == viewports
    assert len(doc["pages"]) == 10
    assert doc["permissions"]["roles"] == ["customer"]
    assert doc["repair_items"] == []

    # Route metadata must never appear inside artwork nodes
    all_nodes = open_pencil_sync._iter_scene_nodes(scene)
    assert all("Route: /shop/orders" not in str(n.get("characters") or n.get("name") or "") for n in all_nodes)

    # Desktop populated HTML preserves distinct global vs order search, 6 columns, linked order, PDF icon, pagination, footer
    desktop_html = open_pencil_sync.render_scene_to_html(
        scene,
        project_root=Path("/Users/paul/development/WORK/CRYSTALLOGIC/www.merrypak.co.za"),
        state="populated",
        viewport=1280,
    )
    assert 'placeholder="Search products"' in desktop_html
    assert 'placeholder="Search orders"' in desktop_html
    for col in ("Reference", "Payment", "Placed", "Items", "Total", "PDF"):
        assert col in desktop_html
    assert 'href="/shop/orders/MP-10421"' in desktop_html
    assert 'data-icon="DownloadIcon"' in desktop_html
    assert 'data-shared-component="SiteHeader"' in desktop_html
    assert 'data-shared-component="SiteFooter"' in desktop_html
    assert 'data-binding="orders.search_query"' in desktop_html
    assert "1-10 of 24" in desktop_html

    # Phone populated & all secondary states render cleanly through footer
    phone_html = open_pencil_sync.render_scene_to_html(scene, state="populated", viewport=390)
    assert 'href="/shop/orders/MP-10421"' in phone_html
    assert "<footer " in phone_html
    assert "No orders yet" in open_pencil_sync.render_scene_to_html(scene, state="empty", viewport=1280)
    assert "Sign in required" in open_pencil_sync.render_scene_to_html(scene, state="denied", viewport=1280)
    assert "Loading orders..." in open_pencil_sync.render_scene_to_html(scene, state="loading", viewport=390)
    assert "Orders could not be loaded." in open_pencil_sync.render_scene_to_html(scene, state="failure", viewport=390)


def test_unsupported_content_and_flattened_image_emit_explicit_repair_state():
    # Unsupported canvas widget gets an explicit repair state instead of silent drop
    unsupported_scene = open_pencil_sync.compile_dom_to_pen_scene(
        {
            "viewport": {"width": 1280, "height": 800},
            "elements": [
                {"id": "webgl-chart", "tag": "canvas", "rect": {"x": 20, "y": 20, "w": 400, "h": 240}, "styles": {}},
            ],
        },
        screen_id="orders",
        label="Orders",
        route="/shop/orders",
    )
    repairs = unsupported_scene["document"]["repair_items"]
    assert len(repairs) == 1
    assert repairs[0]["status"] == "repair_required"
    assert repairs[0]["reason"] == "unsupported_canvas"
    html = open_pencil_sync.render_scene_to_html(unsupported_scene)
    assert 'data-repair-state="repair_required"' in html

    # Single full-viewport flattened image is rejected with explicit repair_required
    flat_scene = open_pencil_sync.compile_dom_to_pen_scene(
        {
            "viewport": {"width": 1280, "height": 800},
            "elements": [
                {"id": "flat-png", "tag": "img", "src": "/orders.png", "rect": {"x": 0, "y": 0, "w": 1280, "h": 800}, "styles": {}},
            ],
        },
        screen_id="orders",
        label="Orders",
        route="/shop/orders",
    )
    flat_repairs = flat_scene["document"]["repair_items"]
    assert any(r["reason"] == "flattened_screen_image_forbidden" for r in flat_repairs)


def test_orders_placeholder_edit_round_trip_updates_thumbnail_html_and_rejects_stale_revision(tmp_path: Path):
    import pytest
    from distr.core.planning import iface_shots

    root = tmp_path / "merrypak-edit"
    (root / "planning" / "scenes").mkdir(parents=True)
    scene = open_pencil_sync.compile_multi_state_pen_scene(
        [
            {"state": "populated", "element_map": _orders_variant_map("populated", 1280)},
            {"state": "populated", "element_map": _orders_variant_map("populated", 390)},
        ],
        screen_id="orders",
        label="My Orders",
        route="/shop/orders",
    )
    scene["revision"] = 1
    open_pencil_sync._atomic_write_json(root / "planning" / "scenes" / "orders.pen", scene)
    thumb_v1 = iface_shots.interface_thumbnails(4, str(root))["orders"]
    assert thumb_v1["revision"] == 1

    # Edit ONLY orders-search placeholder, leaving global-search untouched
    edited = open_pencil_sync.copy.deepcopy(scene)
    for node in open_pencil_sync._iter_scene_nodes(edited):
        if node.get("id") == "orders-search":
            node["placeholder"] = "Search by order # or reference"
            break
    saved = open_pencil_sync.save_screen_scene(root, "orders", edited, expected_revision=1)
    assert saved["revision"] == 2

    # Stale revision 1 is rejected
    with pytest.raises(open_pencil_sync.SceneRevisionConflict) as exc:
        open_pencil_sync.save_screen_scene(root, "orders", edited, expected_revision=1)
    assert exc.value.current_revision == 2

    # Reload from disk, verify thumbnail digest updated and rendered HTML reflects only the targeted edit
    reloaded = open_pencil_sync._read_pen_json(root / "planning" / "scenes" / "orders.pen")
    thumb_v2 = iface_shots.interface_thumbnails(4, str(root))["orders"]
    assert thumb_v2["revision"] == 2
    assert thumb_v2["digest"] == saved["digest"]
    assert thumb_v2["key"] != thumb_v1["key"]

    html = open_pencil_sync.render_scene_to_html(reloaded, state="populated", viewport=1280)
    assert 'placeholder="Search by order # or reference"' in html
    assert 'placeholder="Search products"' in html

