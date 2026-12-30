"""Phase 5 tests: typed sitemap flow edges keep their kind and label."""
from __future__ import annotations

import json
from pathlib import Path

from distr.core.planning.project_scan_sitemap import build_html_sitemap


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _site(root: Path) -> None:
    _write(
        root / "app" / "urls.py",
        """
from django.urls import path
from . import views
urlpatterns = [
    path("", views.home, name="home"),
    path("login/", views.login, name="login"),
    path("dashboard/", views.dashboard, name="dashboard"),
    path("old/", views.old, name="old"),
    path("new/", views.new, name="new"),
    path("private/", views.private, name="private"),
]
""".lstrip(),
    )
    _write(
        root / "app" / "views.py",
        """
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render


def home(request):
    return render(request, "home.html")


def login(request):
    return render(request, "login.html")


@login_required
def dashboard(request):
    if form.is_valid():
        return redirect("/")
    else:
        return redirect("/login")
    return render(request, "dashboard.html")


def old(request):
    return render(request, "old.html")


def new(request):
    return render(request, "new.html")


def private(request):
    return render(request, "private.html")
""".lstrip(),
    )
    templates = root / "app" / "templates"
    _write(templates / "home.html", '<a href="/dashboard/">Open dashboard</a>')
    _write(templates / "login.html", '<form method="post" action="/dashboard/">Sign in</form>')
    _write(templates / "dashboard.html", '<a href="/">Home</a>')
    _write(templates / "old.html", "<h1>Old</h1>")
    _write(templates / "new.html", "<h1>New</h1>")
    _write(templates / "private.html", "<h1>Private</h1>")
    planning = root / "planning"
    _write(planning / "login.json", json.dumps({
        "url": "http://example.test/login/",
        "controls": {
            "nav": {"requested": "/login", "final": "/login"},
            "links": [],
            "forms": [{"method": "POST", "action": "/dashboard/", "submit": ["Sign in"], "fields": [], "kind": "route", "in": "body"}],
        },
    }))
    _write(planning / "old.json", json.dumps({
        "url": "http://example.test/old/",
        "controls": {
            "nav": {"requested": "/old", "final": "/new", "redirected": True, "redirects": [{"status": 302}]},
            "links": [],
            "forms": [],
        },
    }))
    _write(planning / "private.json", json.dumps({
        "url": "http://example.test/private/",
        "controls": {
            "nav": {"requested": "/private", "final": "/login", "redirected": True, "gate": "login", "redirects": [{"status": 302}]},
            "links": [],
            "forms": [],
        },
    }))


def test_sitemap_emits_all_typed_flow_edges_with_labels(tmp_path: Path) -> None:
    _site(tmp_path)
    model = build_html_sitemap(tmp_path)
    pages = {n["route"]: n["id"] for n in model["nodes"] if n.get("kind") == "page"}
    by_kind = {}
    for edge in model["edges"]:
        by_kind.setdefault(edge["kind"], []).append(edge)

    assert any(e["from"] == pages["/"] and e["to"] == pages["/dashboard"] for e in by_kind["navigation"])
    form = next(e for e in by_kind["form"] if e["from"] == pages["/login"] and e["to"] == pages["/dashboard"])
    assert form["label"] == "POST Sign in"
    assert not any(e["from"] == pages["/login"] and e["to"] == pages["/dashboard"] for e in by_kind.get("journey", []))
    redirect = next(e for e in by_kind["redirect"] if e["from"] == pages["/old"] and e["to"] == pages["/new"])
    assert "302" in redirect["label"]
    gate = next(e for e in by_kind["auth"] if e["from"] == pages["/private"] and e["to"] == pages["/login"])
    assert "sign-in" in gate["label"] or "authentication" in gate["label"]
    assert any(e["from"] == pages["/login"] and e["to"] == pages["/dashboard"] for e in by_kind["auth"])
    assert any(e["from"] == pages["/dashboard"] and e["to"] == pages["/"] and e["label"] == "/" for e in by_kind["success"])
    assert any(e["from"] == pages["/dashboard"] and e["to"] == pages["/login"] for e in by_kind["failure"])
