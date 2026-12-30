"""Phase 4 tests: React routes become pages; hierarchy comes from navigation and journeys, not URL prefixes."""
from __future__ import annotations

from pathlib import Path

from distr.core.planning import journeys
from distr.core.planning.project_scan_sitemap import build_html_sitemap


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _pages(model: dict) -> dict[str, dict]:
    return {n["route"]: n for n in model["nodes"] if n.get("kind") == "page"}


def test_nested_react_routes_all_become_pages(tmp_path: Path) -> None:
    _write(
        tmp_path / "src" / "App.jsx",
        """
export default function App() {
  return (
    <Routes>
      <Route path="/" element={<Home />} />
      <Route path="/docs" element={<Docs />}>
        <Route path="intro" element={<Intro />} />
        <Route path="api" element={<Api />} />
      </Route>
    </Routes>
  );
}
""",
    )
    _write(
        tmp_path / "src" / "router.jsx",
        """
import { createBrowserRouter } from 'react-router-dom';
export const router = createBrowserRouter([
  { path: '/', element: <Home /> },
  { path: '/account', element: <Account />, children: [
    { path: 'profile', element: <Profile /> },
  ] },
]);
""",
    )
    model = build_html_sitemap(tmp_path)
    routes = set(_pages(model))
    assert {"/", "/docs", "/docs/intro", "/docs/api", "/account", "/account/profile"} <= routes
    assert all(not node["template"] and node["view"] for node in _pages(model).values())


def test_mixed_django_and_react_project_yields_both(tmp_path: Path) -> None:
    _write(
        tmp_path / "app" / "urls.py",
        """
from django.urls import path
from . import views
urlpatterns = [
    path("", views.home, name="home"),
    path("about/", views.about, name="about"),
]
""",
    )
    _write(
        tmp_path / "app" / "views.py",
        """
from django.shortcuts import render
def home(request):
    return render(request, "home.html")
def about(request):
    return render(request, "about.html")
""",
    )
    _write(tmp_path / "app" / "templates" / "home.html", '<a href="/about/">About</a>')
    _write(tmp_path / "app" / "templates" / "about.html", '<a href="/">Home</a>')
    _write(
        tmp_path / "src" / "routes.jsx",
        'export default () => (<Routes><Route path="/app/dashboard" element={<Dashboard />} /></Routes>);',
    )
    model = build_html_sitemap(tmp_path)
    pages = _pages(model)
    assert {"/", "/about", "/app/dashboard"} <= set(pages)
    assert pages["/about"]["template"] == "about.html"
    assert pages["/app/dashboard"]["view"] == "Dashboard"
    assert pages["/app/dashboard"]["source_file"] == "src/routes.jsx"


def test_navigation_and_journeys_choose_parents_even_when_url_prefixes_disagree(tmp_path: Path) -> None:
    _write(
        tmp_path / "app" / "urls.py",
        """
from django.urls import path
from . import views
urlpatterns = [
    path("", views.home, name="home"),
    path("catalog/", views.catalog, name="catalog"),
    path("catalog/item/", views.item, name="item"),
    path("account/settings/", views.settings, name="settings"),
]
""",
    )
    _write(
        tmp_path / "app" / "views.py",
        """
from django.shortcuts import render
def home(request):
    return render(request, "home.html")
def catalog(request):
    return render(request, "catalog.html")
def item(request):
    return render(request, "item.html")
def settings(request):
    return render(request, "settings.html")
""",
    )
    templates = tmp_path / "app" / "templates"
    _write(templates / "home.html", '<a href="/catalog/">Catalog</a>')
    _write(templates / "catalog.html", '<a href="/account/settings/">Settings</a><a href="/">Home</a>')
    _write(templates / "settings.html", '<a href="/catalog/">Back</a>')
    _write(templates / "item.html", "<h1>Item</h1>")

    model = build_html_sitemap(tmp_path)
    pages = _pages(model)
    parents = {
        (edge["from"], edge["to"])
        for edge in model["edges"]
        if edge["kind"] == "parent" and edge["label"] == "navigation hierarchy"
    }
    assert (pages["/"]["id"], pages["/catalog"]["id"]) in parents
    # /account/settings is under /catalog by navigation, despite its URL prefix.
    assert (pages["/catalog"]["id"], pages["/account/settings"]["id"]) in parents
    assert (pages["/account/settings"]["id"], pages["/catalog"]["id"]) not in parents
    # A URL-prefix sibling is never invented as a child of /catalog, and the cycle terminates.
    assert (pages["/catalog"]["id"], pages["/catalog/item"]["id"]) not in parents
    assert pages["/catalog/item"]["section"] == "Other pages"
    assert pages["/account/settings"]["section"] == "Catalog"
    assert pages["/"]["section"] == "Home"
    labels = [s["label"] for s in model["sections"]]
    assert labels[0] == "Home"
    assert "Catalog" in labels
    assert labels[-1] == "Other pages"


def test_compile_graph_keeps_hierarchy_out_of_journey_matrix_and_cycles_terminate() -> None:
    inv = {
        "project": "demo",
        "templates": [
            {"id": "home", "route": "/"},
            {"id": "catalog", "route": "/catalog"},
            {"id": "settings", "route": "/account/settings"},
            {"id": "orphan", "route": "/orphan"},
        ],
    }
    graph = journeys.compile_graph(inv, {"results": [], "inventory": {}}, [], [])
    assert not [row for row in graph["matrix"] if row.get("action") == "URL hierarchy"]
    assert not [row for row in graph["matrix"] if row.get("kind") == "parent"]

    cyclic = {
        "pages": ["/", "/catalog", "/account/settings", "/orphan"],
        "matrix": [
            {"id": "a", "origin": "/", "destination": "/catalog", "kind": "link", "result": "verified"},
            {"id": "b", "origin": "/catalog", "destination": "/account/settings", "kind": "link", "result": "verified"},
            {"id": "c", "origin": "/account/settings", "destination": "/catalog", "kind": "link", "result": "verified"},
        ],
    }
    edges = journeys.hierarchy_edges(cyclic)
    assert {(edge["from"], edge["to"], edge["kind"]) for edge in edges} == {
        ("/", "/catalog", "parent"),
        ("/catalog", "/account/settings", "parent"),
    }
    assert all(edge["label"] == "navigation hierarchy" for edge in edges)
    assert "/orphan" not in {edge["to"] for edge in edges}
