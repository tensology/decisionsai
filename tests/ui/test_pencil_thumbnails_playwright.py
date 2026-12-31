"""Offline browser regression for Pencil thumbnails on sitemap cards (no dev server)."""
import base64
from pathlib import Path
from urllib.parse import urlparse

import pytest
from playwright.sync_api import Page

pytestmark = pytest.mark.e2e_playwright

ROOT = Path(__file__).resolve().parents[2]
FILES = ROOT / "distr/gui/web/static/development/planning"
SUPPORT = ROOT / "tests/ui/support"
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M/wHwAF/gL+X7n6WQAAAABJRU5ErkJggg=="
)
OVERVIEW = {
    "project": 2, "name": "Shop", "version": "v1", "stale": [],
    "pages": [{
        "id": "home", "route": "/", "aliases": [], "access": "public", "owner": None, "overlays": [],
        "variants": [
            {"role": "guest", "state": "default", "viewport": "desktop", "status": "verified",
             "capture": "desktop-cap", "pencil": "desktop-pen", "outline": "desktop-pen", "final": "/"},
            {"role": "guest", "state": "default", "viewport": "phone", "status": "verified",
             "capture": "phone-cap", "pencil": "phone-pen", "outline": "phone-pen", "final": "/"},
        ],
    }],
    "technical": [], "legacy": [], "links": [], "transitions": [], "unresolved": [],
}


def _route_assets(page: Page, html: str):
    def serve(route):
        path = urlparse(route.request.url).path
        if path.startswith("/static/development/planning/"):
            rel = path[len("/static/development/planning/"):]
            source = (SUPPORT if rel == "sitemap-overview.js" else FILES) / rel
            content_type = "text/javascript" if rel.endswith(".js") else ("text/css" if rel.endswith(".css") else "text/plain")
            route.fulfill(status=200, content_type=content_type, body=source.read_text(encoding="utf-8"))
        elif path == "/":
            route.fulfill(status=200, content_type="text/html", body=html)
        else:
            route.fulfill(status=200, content_type="image/png", body=PNG)
    page.route("**/*", serve)


@pytest.mark.parametrize("width,viewport", [(1440, "desktop"), (390, "phone")])
def test_sitemap_overview_shows_pencil_thumbnail_and_compare_capture(page: Page, width, viewport):
    page.set_viewport_size({"width": width, "height": 900})
    _route_assets(page, '<!doctype html><link rel="stylesheet" href="/static/development/planning/sitemap-overview.css"><main id="host" style="height:100vh"></main>')
    page.goto("https://local.test/")
    page.evaluate("""async (data) => {
        const { mountOverview } = await import('/static/development/planning/sitemap-overview.js');
        window.state = { id: 'home', compare: false, prefs: {} };
        mountOverview(document.querySelector('#host'), data, window.state, k => '/img/' + k);
    }""", OVERVIEW)
    imgs = page.locator(".sm-media img")
    assert imgs.count() == 1
    assert imgs.first.get_attribute("src") == f"/img/{viewport}-pen"
    assert imgs.first.get_attribute("alt") == "Home Pencil draft"
    page.locator('[data-key="compare"]').click()
    assert page.locator(".sm-media img").count() == 2
    assert sorted(page.locator(".sm-media img").evaluate_all("els => els.map(e => e.getAttribute('src'))")) == [
        f"/img/{viewport}-cap", f"/img/{viewport}-pen"
    ]


def test_canvas_keeps_live_capture_over_pencil_and_accepts_live_updates(page: Page):
    page.set_viewport_size({"width": 1280, "height": 800})
    _route_assets(page, '<!doctype html><div id="host" style="width:1200px;height:800px"></div>')
    page.goto("https://local.test/")
    result = page.evaluate("""async () => {
        const { buildIfaceModel } = await import('/static/development/planning/iface-model.js');
        const { createIfaceCanvas } = await import('/static/development/planning/iface-canvas.js');
        const model = buildIfaceModel({
            screens: [{ id: 'home', label: 'Home', attrs: { id: 'home', route: '/' }, children: [] }],
            captures: {
                pages: { home: { image: '/live-capture.png', thumb: '/live-thumb.png' } },
                pencil: { home: { src: '/pencil.svg', status: 'ready', key: 'k' } },
            },
            includeOrphans: true,
        });
        const canvas = createIfaceCanvas({ model });
        document.querySelector('#host').append(canvas.el);
        const before = canvas.el.querySelector('.iface-node img')?.getAttribute('src');
        canvas.setShot(model.nodes[0].key, { image: '/fresh-capture.png' });
        const after = canvas.el.querySelector('.iface-node img')?.getAttribute('src');
        return { before, after, pencil: model.nodes[0].pencil, label: Boolean(canvas.el.querySelector('.iface-pencil-label')) };
    }""")
    assert result["before"] == "/live-thumb.png"
    assert result["after"] == "/fresh-capture.png"
    assert result["pencil"]["src"] == "/pencil.svg"
    assert result["label"] is False
