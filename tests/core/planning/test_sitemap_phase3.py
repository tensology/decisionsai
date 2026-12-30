"""Phase 3 tests: deduplicate sitemap page nodes, remap references, filter partial/endpoint junk."""
from __future__ import annotations

import json
from pathlib import Path

from distr.core.planning import project_scan as scan
from distr.core.planning.project_scan_sitemap import build_html_sitemap


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _django_site(root: Path, *, urls: str, views: str, templates: dict[str, str]) -> None:
    _write(root / "app" / "urls.py", urls.lstrip())
    _write(root / "app" / "views.py", views.lstrip())
    for rel, body in templates.items():
        _write(root / "app" / "templates" / rel, body)


def test_duplicate_page_rows_collapse_to_one_canonical_survivor(tmp_path: Path) -> None:
    """Same normalized route + identity yields one page node with a deterministic page-<slug> id."""
    _django_site(
        tmp_path,
        urls="""
from django.urls import path
from . import views

urlpatterns = [
    path("about/", views.about, name="about"),
    path("about/", views.about, name="about_alias"),
    path("about/", views.about, name="about_alias_two"),
    path("", views.home, name="home"),
]
""",
        views="""
from django.shortcuts import render


def home(request):
    return render(request, "home.html")


def about(request):
    return render(request, "about.html")
""",
        templates={
            "home.html": '<a href="/about">About</a>',
            "about.html": '<h1>About</h1><a href="/">Home</a>',
        },
    )
    model = build_html_sitemap(tmp_path)
    pages = [n for n in model["nodes"] if n["kind"] == "page"]
    assert [n["route"] for n in pages].count("/about") == 1
    about = next(n for n in pages if n["route"] == "/about")
    assert about["id"] == "page-about"
    assert len({n["id"] for n in model["nodes"]}) == len(model["nodes"])
    assert model["omitted_node_count"] == 0
    assert model["coverage"] == "verified"
    # Deterministic across rebuilds.
    again = build_html_sitemap(tmp_path)
    assert next(n["id"] for n in again["nodes"] if n["route"] == "/about") == "page-about"


def test_edges_actions_and_aliases_remap_to_the_survivor(tmp_path: Path) -> None:
    """Edges, endpoint parent actions and alias tokens all resolve to the survivor id."""
    _django_site(
        tmp_path,
        urls="""
from django.urls import path
from . import views

urlpatterns = [
    path("", views.home, name="home"),
    path("about/", views.about, name="about"),
    path("about/", views.about, name="about_alias"),
    path("about/save", views.about_save, name="about_save"),
]
""",
        views="""
from django.shortcuts import render
from django.views.decorators.http import require_POST
from django.http import JsonResponse


def home(request):
    return render(request, "home.html")


def about(request):
    return render(request, "about.html")


@require_POST
def about_save(request):
    return JsonResponse({"ok": True})
""",
        templates={
            "home.html": '{% load url %}<a href="/about">About</a>',
            "about.html": '{% url "about" %}{% url "about_alias" %}<a href="/">Home</a>',
        },
    )
    model = build_html_sitemap(tmp_path)
    page_ids = {n["id"] for n in model["nodes"] if n["kind"] == "page"}
    assert "page-about" in page_ids
    assert all(edge["from"] in page_ids and edge["to"] in page_ids for edge in model["edges"])
    assert any(e["from"] == "page-about" for e in model["edges"])
    about = next(n for n in model["nodes"] if n["id"] == "page-about")
    assert any(a["route"] == "/about/save" for a in about["actions"])
    ep = next(e for e in model["endpoints"] if e["route"] == "/about/save")
    assert ep["parent_node_id"] == "page-about"
    assert "page-about-alias" not in json.dumps(model)


def test_endpoints_partials_and_unused_includes_are_not_page_nodes(tmp_path: Path) -> None:
    """API endpoints, partial templates and unused includes stay out of the page-node graph."""
    _django_site(
        tmp_path,
        urls="""
from django.urls import path
from . import views

urlpatterns = [
    path("", views.home, name="home"),
    path("api/items", views.api_items, name="api_items"),
    path("items/save", views.item_save, name="item_save"),
    path("partials/card/", views.card_fragment, name="card_fragment"),
]
""",
        views="""
from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_POST


def home(request):
    return render(request, "home.html")


def api_items(request):
    return JsonResponse({"items": []})


def card_fragment(request):
    return render(request, "partials/card.html")


@require_POST
def item_save(request):
    return JsonResponse({"saved": True})
""",
        templates={
            "home.html": '{% include "partials/_widget.html" %}{% include "includes/unused.html" %}<h1>Home</h1>',
            "partials/card.html": "<div>card</div>",
            "partials/_widget.html": "<div>widget</div>",
            "includes/unused.html": "<div>unused</div>",
        },
    )
    model = build_html_sitemap(tmp_path)
    routes = {n["route"] for n in model["nodes"] if n["kind"] == "page"}
    assert routes == {"/"}
    assert "/api/items" not in routes
    assert "/items/save" in {e["route"] for e in model["endpoints"]}
    assert "/partials/card" not in routes
    node_text = json.dumps(model["nodes"])
    assert "partials/_widget.html" not in node_text
    assert "includes/unused.html" not in node_text
    assert "card.html" not in node_text
    assert all("partials" not in str(n.get("template") or "") for n in model["nodes"])


def test_partial_template_tokens_filtered_only_for_template_paths_not_url_routes(tmp_path: Path) -> None:
    """A legitimate /partials URL route stays a page while partial template tokens are dropped."""
    assert scan._is_partial_template("partials/_card.html")
    assert scan._is_partial_template("_nav.html")
    assert scan._is_partial_template("includes/unused.html")
    assert not scan._is_partial_template("/partials")
    assert not scan._is_partial_template("/components/button")
    assert not scan._is_junk_page("/partials", "Partials")
    assert scan._is_junk_page("", "partials/_card.html")

    _django_site(
        tmp_path,
        urls="""
from django.urls import path
from . import views

urlpatterns = [
    path("", views.home, name="home"),
    path("partials/", views.partials_page, name="partials_page"),
]
""",
        views="""
from django.shortcuts import render


def home(request):
    return render(request, "home.html")


def partials_page(request):
    return render(request, "partials_page.html")
""",
        templates={
            "home.html": '{% url "partials/_card.html" %}<h1>Home</h1>',
            "partials_page.html": "<h1>Partials route</h1>",
        },
    )
    model = build_html_sitemap(tmp_path)
    routes = {n["route"] for n in model["nodes"] if n["kind"] == "page"}
    assert "/partials" in routes
    assert all("_card" not in str(n.get("route") or "") for n in model["nodes"])
    assert all("_card" not in str(n.get("label") or "") for n in model["nodes"])


def test_missing_targets_coverage_and_omitted_counts_stay_consistent(tmp_path: Path) -> None:
    """Missing link targets stay honest in coverage and duplicate rows do not inflate omitted counts."""
    _django_site(
        tmp_path,
        urls="""
from django.urls import path
from . import views

urlpatterns = [
    path("", views.home, name="home"),
    path("about/", views.about, name="about"),
    path("about/", views.about, name="about_alias"),
]
""",
        views="""
from django.shortcuts import render


def home(request):
    return render(request, "home.html")


def about(request):
    return render(request, "about.html")
""",
        templates={
            "home.html": '<a href="/missing-page">Missing</a>',
            "about.html": "<h1>About</h1>",
        },
    )
    model = build_html_sitemap(tmp_path)
    missing = [n for n in model["nodes"] if n["route"] == "/missing-page"]
    assert len(missing) == 1 and missing[0]["status"] == "missing"
    assert model["coverage"] == "incomplete"
    assert model["omitted_node_count"] == 0
    assert len([n for n in model["nodes"] if n["route"] == "/about"]) == 1


def test_sitemap_cache_version_bump_and_round_trip(tmp_path: Path) -> None:
    """Cache round-trips the deduped model, rejects the old version, and keeps versioned behavior."""
    _django_site(
        tmp_path,
        urls="""
from django.urls import path
from . import views

urlpatterns = [
    path("", views.home, name="home"),
    path("about/", views.about, name="about"),
    path("about/", views.about, name="about_alias"),
]
""",
        views="""
from django.shortcuts import render


def home(request):
    return render(request, "home.html")


def about(request):
    return render(request, "about.html")
""",
        templates={"home.html": "<h1>Home</h1>", "about.html": "<h1>About</h1>"},
    )
    assert scan._SITEMAP_VERSION == 9
    cache = tmp_path / "cache.json"
    model = scan.rebuild_sitemap_cache(tmp_path, cache_path=cache)
    payload = json.loads(cache.read_text(encoding="utf-8"))
    assert payload["version"] == scan._SITEMAP_VERSION
    assert payload["model"]["version"] == scan._SITEMAP_VERSION
    round_tripped = scan.ensure_sitemap_cache(tmp_path, cache_path=cache)
    assert [n["id"] for n in round_tripped["nodes"]] == [n["id"] for n in model["nodes"]]
    assert round_tripped["edges"] == model["edges"]

    # A stale v6 cache is rejected and rebuilt even when the fingerprint matches.
    stale = json.loads(cache.read_text(encoding="utf-8"))
    stale["version"] = 6
    stale["model"]["version"] = 6
    cache.write_text(json.dumps(stale), encoding="utf-8")
    rebuilt = scan.ensure_sitemap_cache(tmp_path, cache_path=cache)
    assert json.loads(cache.read_text(encoding="utf-8"))["version"] == scan._SITEMAP_VERSION
    assert next(n["id"] for n in rebuilt["nodes"] if n["route"] == "/about") == "page-about"
