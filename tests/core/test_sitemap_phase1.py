"""Phase 1 tests for sitemap truth, endpoint filtering, auth zones, sample-ID capture, health, and orphans."""
from __future__ import annotations

import json
from pathlib import Path

from distr.core.planning import iface_shots, interface_rebuild, project_scan
from distr.core.planning.project_scan_sitemap import build_html_sitemap


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_endpoint_vs_page_filtering_and_parent_action_attachment(tmp_path: Path) -> None:
    """Action/POST/mutation endpoints and *ReverseView are filtered out as endpoints and attached to parent pages."""
    _write(
        tmp_path / "app" / "urls.py",
        """
from django.urls import path
from . import views

urlpatterns = [
    path("passports/", views.passport_list, name="passport_list"),
    path("passports/<int:pk>/", views.passport_detail, name="passport_detail"),
    path("passports/<int:pk>/parse", views.passport_parse, name="passport_parse"),
    path("passports/<int:pk>/confirm", views.passport_confirm, name="passport_confirm"),
    path("holds/<int:hold_id>/", views.hold_detail, name="hold_detail"),
    path("holds/<int:hold_id>/extend", views.hold_extend, name="hold_extend"),
    path("trips/<int:pk>/", views.trip_detail, name="trip_detail"),
    path("trips/<int:pk>/clearance", views.trip_clearance, name="trip_clearance"),
    path("ledger/<int:pk>/reverse", views.MoneyReverseView.as_view(), name="money_reverse"),
    path("htmx/ping", views.htmx_toggle, name="htmx_toggle"),
]
""".lstrip(),
    )
    _write(
        tmp_path / "app" / "views.py",
        """
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.views import View
from django.views.decorators.http import require_POST


@login_required
def passport_list(request):
    return render(request, "passports/list.html")


@login_required
def passport_detail(request, pk):
    return render(request, "passports/detail.html")


@require_POST
def passport_parse(request, pk):
    return JsonResponse({"ok": True})


@require_POST
def passport_confirm(request, pk):
    return HttpResponse(status=204)


@login_required
def hold_detail(request, hold_id):
    return render(request, "holds/detail.html")


def hold_extend(request, hold_id):
    return JsonResponse({"extended": True})


@login_required
def trip_detail(request, pk):
    return render(request, "trips/detail.html")


def trip_clearance(request, pk):
    return JsonResponse({"cleared": True})


class MoneyReverseView(View):
    def post(self, request, pk):
        return JsonResponse({"reversed": True})


def htmx_toggle(request):
    resp = HttpResponse(status=204)
    resp["HX-Trigger"] = "refreshed"
    return resp
""".lstrip(),
    )
    for rel in ("passports/list.html", "passports/detail.html", "holds/detail.html", "trips/detail.html"):
        _write(tmp_path / "app" / "templates" / rel, "<h1>Page</h1>\n")

    sitemap = build_html_sitemap(tmp_path)
    page_routes = {n["route"] for n in sitemap["nodes"] if n.get("kind") == "page"}
    endpoint_routes = {e["route"] for e in sitemap["endpoints"]}
    endpoint_views = {e["view"] for e in sitemap["endpoints"]}

    # Real HTML pages remain in nodes.
    assert "/passports" in page_routes
    assert "/passports/:pk" in page_routes
    assert "/holds/:hold_id" in page_routes
    assert "/trips/:pk" in page_routes

    # Backend action/mutation routes and *ReverseView are NOT pages.
    for blocked in (
        "/passports/:pk/parse",
        "/passports/:pk/confirm",
        "/holds/:hold_id/extend",
        "/trips/:pk/clearance",
        "/ledger/:pk/reverse",
        "/htmx/ping",
    ):
        assert blocked not in page_routes
        assert blocked in endpoint_routes
    assert "MoneyReverseView" in endpoint_views

    # Direct helper checks.
    assert project_scan._looks_like_endpoint("passport_parse", "/passports/<int:pk>/parse")
    assert project_scan._looks_like_endpoint("passport_confirm", "/passports/<int:pk>/confirm")
    assert project_scan._looks_like_endpoint("hold_extend", "/holds/<int:hold_id>/extend")
    assert project_scan._looks_like_endpoint("trip_clearance", "/trips/<int:pk>/clearance")
    assert project_scan._looks_like_endpoint("MoneyReverseView", "/ledger/12/reverse")
    assert project_scan._looks_like_endpoint("some_handler", "/items/1", methods=["POST"])
    assert not project_scan._looks_like_endpoint("passport_detail", "/passports/:pk", methods=["GET"])

    # Endpoints are attached as action metadata on their parent page where possible.
    passport_detail_node = next(n for n in sitemap["nodes"] if n["route"] == "/passports/:pk")
    attached_routes = {a["route"] for a in passport_detail_node["actions"]}
    assert "/passports/:pk/parse" in attached_routes
    assert "/passports/:pk/confirm" in attached_routes
    assert passport_detail_node["source_file"] == "app/views.py"
    assert isinstance(passport_detail_node["source_line"], int) and passport_detail_node["source_line"] > 0


def test_auth_zone_classification_and_reality_metadata(tmp_path: Path) -> None:
    """Pages are classified into public, workspace, share, and admin zones with reality metadata."""
    assert project_scan.classify_auth_zone("/") == "public"
    assert project_scan.classify_auth_zone("/pricing") == "public"
    assert project_scan.classify_auth_zone("/charters", auth=True) == "workspace"
    assert project_scan.classify_auth_zone("/dashboard") == "workspace"
    assert project_scan.classify_auth_zone("/preview/:token") == "share"
    assert project_scan.classify_auth_zone("/share/abc123") == "share"
    assert project_scan.classify_auth_zone("/charters/brochure/:share_token") == "share"
    assert project_scan.classify_auth_zone("/admin/users") == "admin"
    assert project_scan.classify_auth_zone("/staff/ops") == "admin"
    assert project_scan.classify_auth_zone("/ops-panel", view_meta={"admin_auth": True}) == "admin"

    _write(
        tmp_path / "site_app" / "urls.py",
        """
from django.urls import path
from . import views

urlpatterns = [
    path("", views.home, name="home"),
    path("charters/", views.charter_list, name="charter_list"),
    path("preview/<str:token>/", views.client_preview, name="client_preview"),
    path("staff/audit/", views.staff_audit, name="staff_audit"),
]
""".lstrip(),
    )
    _write(
        tmp_path / "site_app" / "views.py",
        """
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth.decorators import login_required
from django.shortcuts import render


def home(request):
    return render(request, "home.html")


@login_required
def charter_list(request):
    return render(request, "charters.html")


def client_preview(request, token):
    return render(request, "preview.html")


@staff_member_required
def staff_audit(request):
    return render(request, "staff_audit.html")
""".lstrip(),
    )
    for tmpl in ("home.html", "charters.html", "preview.html", "staff_audit.html"):
        _write(tmp_path / "site_app" / "templates" / tmpl, "<h1>Ok</h1>\n")

    # Save a live capture for "/" and capture-config sample_params for ":token".
    _write(
        tmp_path / ".planning" / "home.json",
        json.dumps({"url": "http://127.0.0.1:8000/", "captured_at": "2026-12-27T00:00:00Z", "health": {"status_code": 200}}),
    )
    _write(
        tmp_path / ".planning" / "capture-config.json",
        json.dumps({"v": 1, "personas": [], "sample_params": {"token": "demo-tok"}, "harvested_routes": {}}),
    )

    sitemap = build_html_sitemap(tmp_path)
    by_route = {n["route"]: n for n in sitemap["nodes"] if n.get("kind") == "page"}
    assert by_route["/"]["auth_zone"] == "public"
    assert by_route["/"]["reality"] == "live"
    assert by_route["/charters"]["auth_zone"] == "workspace"
    assert by_route["/charters"]["reality"] == "code"
    assert by_route["/preview/:token"]["auth_zone"] == "share"
    assert by_route["/preview/:token"]["sample_route"] == "/preview/demo-tok"
    assert by_route["/staff/audit"]["auth_zone"] == "admin"


def test_sample_id_resolution_link_harvesting_and_health_serialization(tmp_path: Path) -> None:
    """Parameterized routes resolve via capture-config or harvested links, secrets are stripped, and health serializes."""
    # Sample params resolution (Django <int:pk>, Express :id, FastAPI {id}).
    assert iface_shots.resolve_concrete_route(
        "/charters/<int:pk>/itinerary",
        sample_params={"pk": "7"},
    ) == "/charters/7/itinerary"
    assert iface_shots.resolve_concrete_route(
        "/charters/:id/brochure",
        sample_params={"id": "42"},
    ) == "/charters/42/brochure"
    # Harvested routes take precedence over generic sample_params.
    assert iface_shots.resolve_concrete_route(
        "/charters/:id/brochure",
        sample_params={"id": "1"},
        harvested_routes={"/charters/:id/brochure": "/charters/99/brochure"},
    ) == "/charters/99/brochure"

    # capture_plan uses sample_params / harvested_routes to grab parameterized pages.
    targets = {"terminals_up": True, "frontend_url": "http://127.0.0.1:3000", "backend_url": "", "production_url": ""}
    plan = iface_shots.capture_plan(
        targets,
        lane="workspace",
        route="/charters/:id/brochure",
        saved=False,
        sample_params={"id": "15"},
    )
    assert plan["action"] == "grab"
    assert plan["url"] == "http://127.0.0.1:3000/charters/15/brochure"

    # Link harvesting skips declared static routes like /charters/new and captures real detail links.
    harvested = iface_shots.harvest_concrete_links(
        hrefs=[
            "/charters/new",
            "/charters/12",
            "/charters/12/brochure",
            "http://127.0.0.1:8000/charters/12/itinerary?print=1",
            "mailto:ops@example.com",
        ],
        parameterized_routes=["/charters/:id", "/charters/:id/brochure", "/charters/<int:pk>/itinerary"],
        static_routes={"/charters", "/charters/new"},
    )
    assert harvested == {
        "/charters/:id": "/charters/12",
        "/charters/:id/brochure": "/charters/12/brochure",
        "/charters/:pk/itinerary": "/charters/12/itinerary",
    }

    # save_capture_config strips secrets before writing to planning/capture-config.json.
    saved_cfg = iface_shots.save_capture_config(
        str(tmp_path),
        {
            "personas": [
                {
                    "name": "Broker",
                    "role": "workspace",
                    "login_route": "/login",
                    "password": "super-secret-password",
                    "cookie": "sessionid=abc",
                    "headers": {"Authorization": "Bearer secret", "X-Theme": "dark"},
                }
            ],
            "sample_params": {"id": "12", "pk": "12"},
            "harvested_routes": harvested,
        },
    )
    raw_disk = (tmp_path / ".planning" / "capture-config.json").read_text(encoding="utf-8")
    assert "super-secret-password" not in raw_disk
    assert "sessionid=abc" not in raw_disk
    assert "Bearer secret" not in raw_disk
    assert saved_cfg["personas"][0]["has_credentials"] is True
    assert saved_cfg["personas"][0]["headers"] == {"X-Theme": "dark"}
    reloaded = iface_shots.load_capture_config(str(tmp_path))
    assert reloaded["sample_params"] == {"id": "12", "pk": "12"}
    assert reloaded["harvested_routes"]["/charters/:id/brochure"] == "/charters/12/brochure"

    # Runtime health metadata serialization in shot_payload and _shot_records.
    cue = {
        "headings": ["Charter Brochure"],
        "_harvested_hrefs": ["/charters/12/itinerary"],
        "_health": {
            "status_code": 200,
            "redirected_to_login": False,
            "console_errors": {"count": 1, "messages": ["TypeError: x is undefined"]},
            "failed_requests": 2,
            "mobile_overflow": True,
            "concrete_url": "http://127.0.0.1:8000/charters/12/brochure",
        },
    }
    payload = iface_shots.shot_payload(
        cue,
        url="http://127.0.0.1:8000/charters/12/brochure",
        screen_id="charter-brochure",
        wire_hash="abcd1234",
        stamp="2026-12-27T21:00:00Z",
    )
    assert "_harvested_hrefs" not in payload.get("cues", {})
    assert payload["health"] == {
        "role": "unknown",
        "source": "local",
        "state": "default",
        "viewport": {"width": 1440, "height": 900},
        "status_code": 200,
        "redirected_to_login": False,
        "console_errors": {"count": 1, "messages": ["TypeError: x is undefined"]},
        "failed_requests": 2,
        "mobile_overflow": True,
        "concrete_url": "http://127.0.0.1:8000/charters/12/brochure",
        "captured_at": "2026-12-27T21:00:00Z",
    }
    img_path = tmp_path / ".planning" / "charter-brochure.png"
    img_path.write_bytes(b"\x89PNG\r\n\x1a\n")
    iface_shots._write_meta(img_path, payload)
    records = iface_shots._shot_records(str(tmp_path))
    assert records["charter-brochure"]["health"]["console_errors"]["count"] == 1
    assert records["charter-brochure"]["health"]["mobile_overflow"] is True
    assert records["charter-brochure"]["concrete_url"] == "http://127.0.0.1:8000/charters/12/brochure"


def test_stale_and_orphan_separation_restore_and_prune() -> None:
    """Stale screens are cleanly partitioned from active screens, and can be restored or pruned."""
    wire_doc = (
        '# @generated scan:/home hash:11111111\n'
        'screen "Home" id=home route=/home\n'
        '  heading "Home"\n'
        '\n'
        '# @stale scan:/old-promo hash:22222222 label:33333333\n'
        'screen "Old Promo (stale)" id=old-promo route=/old-promo\n'
        '  heading "Old Promo"\n'
        '\n'
        'screen "Legacy Page (stale)" id=legacy route=/legacy\n'
        '  heading "Legacy"\n'
        '# decisions-flow: {"nodes":{},"v":1}\n'
    )
    parts = interface_rebuild.partition_screens(wire_doc)
    assert parts["counts"] == {"active": 1, "stale": 2}
    assert [s["id"] for s in parts["active"]] == ["home"]
    assert [s["id"] for s in parts["stale"]] == ["old-promo", "legacy"]
    assert all(s["reality"] == "stale" for s in parts["stale"])

    restored = interface_rebuild.restore_stale_screen(wire_doc, "old-promo")
    restored_parts = interface_rebuild.partition_screens(restored)
    assert restored_parts["counts"] == {"active": 2, "stale": 1}
    assert 'screen "Old Promo" id=old-promo route=/old-promo' in restored

    pruned_text, pruned_count = interface_rebuild.prune_stale_screens(wire_doc)
    assert pruned_count == 2
    pruned_parts = interface_rebuild.partition_screens(pruned_text)
    assert pruned_parts["counts"] == {"active": 1, "stale": 0}
    assert '# decisions-flow: {"nodes":{},"v":1}' in pruned_text
