"""Phase 2 tests for DOM element map, source provenance, live-preview SSRF guard, and visual pins."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from distr.core.planning import dom_inspector
from distr.gui.web.routes.development.planning import register_routes


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_element_map_sanitization_and_bounds() -> None:
    """Element maps clamp bounding boxes, strip invalid rects, and cap at 200 elements."""
    raw_elements = [
        {
            "id": "el-bad-zero",
            "selector": ".empty",
            "tag": "div",
            "rect": {"x": 10, "y": 10, "w": 0, "h": 20},
        },
        {
            "id": "el-neg",
            "selector": "#hero",
            "tag": "SECTION",
            "role": "Banner",
            "text": "  Welcome   to   Studio  ",
            "rect": {"x": -40, "y": 999_999, "w": 500, "h": 300},
            "styles": {"display": "flex", "gap": "16px", "fontSize": "24px", "color": "rgb(15, 23, 42)"},
        },
    ]
    for i in range(250):
        raw_elements.append({
            "id": f"el-{i}",
            "selector": f".item-{i}",
            "tag": "div",
            "rect": {"x": i, "y": i * 2, "w": 100, "h": 40},
        })

    cleaned = dom_inspector.normalize_element_map(
        {
            "viewport": {"width": 1440, "height": 2200},
            "concrete_url": "http://127.0.0.1:5173/dashboard",
            "elements": raw_elements,
        },
        source_file="templates/dashboard.html",
    )

    assert cleaned["viewport"] == {"width": 1440, "height": 2200}
    assert cleaned["source_file"] == "templates/dashboard.html"
    assert len(cleaned["elements"]) == 200
    first = cleaned["elements"][0]
    assert first["id"] == "el-neg"
    assert first["tag"] == "section"
    assert first["role"] == "banner"
    assert first["text"] == "Welcome to Studio"
    assert first["rect"]["x"] == 0.0
    assert first["rect"]["y"] == 100_000.0
    assert first["styles"]["display"] == "flex"
    assert first["styles"]["gap"] == "16px"


def test_match_element_source_html_django_and_jsx(tmp_path: Path) -> None:
    """match_element_source resolves exact file:line across Django HTML and React TSX templates."""
    _write(
        tmp_path / "templates" / "trips" / "detail.html",
        "\n".join([
            "{% extends 'base.html' %}",
            "{% block content %}",
            '<header id="trip-header" class="trip-banner">',
            '  <h1>Charter Itinerary</h1>',
            '  <button data-testid="approve-trip-btn" class="btn-primary">Approve Trip</button>',
            "</header>",
            "{% endblock %}",
        ]) + "\n",
    )
    _write(
        tmp_path / "src" / "components" / "PricingCard.tsx",
        "\n".join([
            "export function PricingCard() {",
            "  return (",
            '    <section className="pricing-summary-card">',
            "      <h2>Transparent Charter Pricing</h2>",
            "      <CheckoutButton />",
            "    </section>",
            "  );",
            "}",
        ]) + "\n",
    )

    # 1. data-testid match in Django template
    hit_testid = dom_inspector.match_element_source(
        tmp_path,
        "templates/trips/detail.html",
        {"selector": '[data-testid="approve-trip-btn"]', "tag": "button", "text": "Approve Trip"},
    )
    assert hit_testid == {"file": "templates/trips/detail.html", "line": 5, "match_kind": "testid"}

    # 2. id match in Django template
    hit_id = dom_inspector.match_element_source(
        tmp_path,
        "templates/trips/detail.html",
        {"selector": "#trip-header", "tag": "header", "text": ""},
    )
    assert hit_id == {"file": "templates/trips/detail.html", "line": 3, "match_kind": "id"}

    # 3. text match in JSX/TSX component
    hit_jsx_text = dom_inspector.match_element_source(
        tmp_path,
        "",
        {"selector": "section > h2", "tag": "h2", "text": "Transparent Charter Pricing"},
    )
    assert hit_jsx_text == {"file": "src/components/PricingCard.tsx", "line": 4, "match_kind": "text"}

    # 4. class match in JSX/TSX component
    hit_jsx_class = dom_inspector.match_element_source(
        tmp_path,
        "",
        {"selector": "section.pricing-summary-card", "tag": "section", "text": ""},
    )
    assert hit_jsx_class == {"file": "src/components/PricingCard.tsx", "line": 3, "match_kind": "class"}


def test_live_preview_ssrf_and_origin_guard() -> None:
    """Live preview rejects external URLs, path traversal, and non-local hosts; allows local targets."""
    local_targets = {"terminals_up": True, "frontend_url": "http://127.0.0.1:5173", "backend_url": "http://localhost:8000"}

    # Valid local routes
    url, origin = dom_inspector.resolve_live_preview_target(local_targets, "/trips/42?tab=crew")
    assert url == "http://127.0.0.1:5173/trips/42?tab=crew"
    assert origin == "http://127.0.0.1:5173"

    admin_url, admin_origin = dom_inspector.resolve_live_preview_target(local_targets, "/admin/", lane="backend")
    assert admin_url == "http://localhost:8000/admin/"
    assert admin_origin == "http://localhost:8000"

    # External URLs and path traversal rejected with ValueError (HTTP 400)
    for bad_route in (
        "https://evil.example.com/steal",
        "//evil.example.com/steal",
        "/../etc/passwd",
        "/trips/../../secret",
        "/bad\r\nHeader: inject",
        "javascript:alert(1)",
    ):
        with pytest.raises(ValueError):
            dom_inspector.resolve_live_preview_target(local_targets, bad_route)

    # Non-local host in targets rejected with PermissionError (HTTP 403)
    with pytest.raises(PermissionError):
        dom_inspector.resolve_live_preview_target(
            {"terminals_up": True, "frontend_url": "https://production.example.com"},
            "/",
        )

    # Production-only targets (no local dev server) fail closed with LookupError (HTTP 503)
    with pytest.raises(LookupError):
        dom_inspector.resolve_live_preview_target(
            {"terminals_up": False, "frontend_url": "", "backend_url": "", "production_url": "https://app.example.com"},
            "/",
        )


def test_rewrite_live_html_injects_base_and_bridge() -> None:
    """rewrite_live_html injects <base href="..."> and live-inspector-bridge.js cleanly."""
    raw = "<!doctype html><html><head><title>App</title></head><body><h1>Hello</h1></body></html>"
    rewritten = dom_inspector.rewrite_live_html(
        raw,
        "http://127.0.0.1:5173",
        "/static/development/planning/live-inspector-bridge.js",
    )
    assert '<base href="http://127.0.0.1:5173/">' in rewritten
    assert '<script src="/static/development/planning/live-inspector-bridge.js" data-decisions-inspector-bridge="1" defer></script>' in rewritten
    assert rewritten.index("<base ") < rewritten.index("<title>")
    assert rewritten.index("live-inspector-bridge.js") < rewritten.index("</body>")


def test_elements_and_pins_persistence_and_routes(tmp_path: Path) -> None:
    """Element maps, visual pins, and live-preview route handlers round-trip cleanly."""
    _write(
        tmp_path / "templates" / "home.html",
        '<main><h1 id="hero-title">Plan My Charter</h1></main>\n',
    )
    planning_dir = tmp_path / ".planning"
    planning_dir.mkdir(parents=True, exist_ok=True)

    saved_map = dom_inspector.save_element_map(
        str(tmp_path),
        "home",
        {
            "viewport": {"width": 1440, "height": 900},
            "concrete_url": "http://127.0.0.1:5173/",
            "elements": [
                {
                    "id": "el-1",
                    "selector": "#hero-title",
                    "tag": "h1",
                    "text": "Plan My Charter",
                    "rect": {"x": 80, "y": 40, "w": 420, "h": 48},
                    "styles": {"display": "block", "fontSize": "32px"},
                }
            ],
        },
        str(planning_dir),
        source_file="templates/home.html",
    )
    assert len(saved_map["elements"]) == 1

    # Build a minimal FastAPI app with planning routes registered
    app = FastAPI()
    router = APIRouter()
    register_routes(router, templates=None)
    app.include_router(router)
    client = TestClient(app)

    fake_ws = {
        "id": 7,
        "project_id": 3,
        "root_path": str(planning_dir),
        "sitemap": {"nodes": [{"id": "home", "source_file": "templates/home.html"}]},
    }
    fake_proj = SimpleNamespace(id=3, folder_location=str(tmp_path), startup_instructions="")

    with patch("distr.core.planning.iface_shots._load", return_value=(fake_ws, fake_proj)):
        # GET /elements returns map with resolved source_hint
        res_el = client.get("/workflows/studio/plan-workspaces/7/interface-shots/home/elements")
        assert res_el.status_code == 200
        body_el = res_el.json()
        assert body_el["has_elements"] is True
        assert body_el["elements"][0]["source_hint"] == {
            "file": "templates/home.html",
            "line": 1,
            "match_kind": "id",
        }

        # PUT + GET /pins round-trip
        put_res = client.put(
            "/workflows/studio/plan-workspaces/7/interface-shots/home/pins",
            json={
                "pins": [
                    {
                        "id": "pin-1",
                        "selector": "#hero-title",
                        "x_pct": 24.5,
                        "y_pct": 12.25,
                        "rect": {"x": 80, "y": 40, "w": 420, "h": 48},
                        "intent": "copy",
                        "note": "Shorten headline to 3 words",
                        "source_hint": {"file": "templates/home.html", "line": 1, "match_kind": "id"},
                    },
                    {
                        "id": "pin-2",
                        "selector": ".cta",
                        "x_pct": 150,  # clamped to 100
                        "y_pct": -5,   # clamped to 0
                        "intent": "unknown_intent",  # normalized to note
                        "note": "Align button",
                    },
                ]
            },
        )
        assert put_res.status_code == 200
        saved_pins = put_res.json()["pins"]
        assert len(saved_pins) == 2
        assert saved_pins[0]["intent"] == "copy"
        assert saved_pins[1]["x_pct"] == 100.0
        assert saved_pins[1]["y_pct"] == 0.0
        assert saved_pins[1]["intent"] == "note"

        get_res = client.get("/workflows/studio/plan-workspaces/7/interface-shots/home/pins")
        assert get_res.status_code == 200
        assert len(get_res.json()["pins"]) == 2
        assert get_res.json()["pins"][0]["note"] == "Shorten headline to 3 words"

        # Live-preview route SSRF guard checks
        with patch(
            "distr.core.planning.iface_shots._targets_for",
            return_value={"terminals_up": True, "frontend_url": "http://127.0.0.1:5173", "backend_url": ""},
        ):
            bad_route_res = client.get("/workflows/studio/plan-workspaces/7/live-preview?route=https://evil.com/")
            assert bad_route_res.status_code == 400

            trav_res = client.get("/workflows/studio/plan-workspaces/7/live-preview?route=/../secret")
            assert trav_res.status_code == 400

            fake_resp = SimpleNamespace(
                status_code=200,
                headers={"content-type": "text/html; charset=utf-8"},
                text="<html><head></head><body><h1>Local App</h1></body></html>",
            )
            import httpx
            orig_get = httpx.Client.get

            def _selective_get(self, url, *args, **kwargs):
                if str(url).startswith("http://127.0.0.1:5173"):
                    return fake_resp
                return orig_get(self, url, *args, **kwargs)

            with patch.object(httpx.Client, "get", _selective_get):
                ok_res = client.get("/workflows/studio/plan-workspaces/7/live-preview?route=/")
                assert ok_res.status_code == 200
                assert '<base href="http://127.0.0.1:5173/">' in ok_res.text
                assert "live-inspector-bridge.js" in ok_res.text
                assert ok_res.headers.get("x-live-origin") == "http://127.0.0.1:5173"

        with patch(
            "distr.core.planning.iface_shots._targets_for",
            return_value={"terminals_up": True, "frontend_url": "https://external.example.com", "backend_url": ""},
        ):
            ext_res = client.get("/workflows/studio/plan-workspaces/7/live-preview?route=/")
            assert ext_res.status_code == 403
