"""Controls, flow map, source mapping, base style, dry-run page render and its scoring."""
from __future__ import annotations

import json
import re
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image

from distr.core.planning import base_style, control_map, controls, flow_map, render_score
from tests._support import page_render


# ---------------------------------------------------------------- controls

def test_route_of_classifies_every_link_kind():
    origin = "https://shop.test"
    assert controls._route_of("", origin, "") == ("empty", "")
    assert controls._route_of("#", origin, "") == ("empty", "")
    assert controls._route_of("javascript:void(0)", origin, "") == ("script", "")
    assert controls._route_of("mailto:a@b.c", origin, "")[0] == "mailto"
    assert controls._route_of("tel:+27", origin, "")[0] == "tel"
    assert controls._route_of("#top", origin, "") == ("anchor", "#top")
    assert controls._route_of("/cart?x=1", origin, origin + "/") == ("route", "/cart?…")
    assert controls._route_of("https://elsewhere.test/x", origin, origin + "/") == ("external", "elsewhere.test")
    assert controls._route_of("../basket", origin, origin + "/shop/item")[1] == "/basket"


class _Req:
    def __init__(self, url, status, previous=None):
        self.url, self._status, self.redirected_from = url, status, previous

    def response(self):
        return SimpleNamespace(status=self._status)


def test_nav_info_detects_a_login_gate_and_a_denied_page():
    first = _Req("https://s.test/admin/", 302)
    last = _Req("https://s.test/admin/login/?next=/admin/", 200, first)
    response = SimpleNamespace(request=last, status=200, headers={"content-type": "text/html; charset=utf-8"})
    page = SimpleNamespace(url="https://s.test/admin/login/?next=/admin/")
    info = controls.nav_info("https://s.test/admin/", page, response)
    assert info["gate"] == "login" and info["redirected"] and info["redirects"][0]["status"] == 302
    assert info["requested"] == "/admin/" and info["final"] == "/admin/login/"

    denied = controls.nav_info("https://s.test/api", SimpleNamespace(url="https://s.test/api"),
                               SimpleNamespace(request=_Req("https://s.test/api", 403), status=403, headers={}))
    assert denied["gate"] == "denied" and not denied["redirected"]

    plain = controls.nav_info("https://s.test/a", SimpleNamespace(url="https://s.test/a"),
                              SimpleNamespace(request=_Req("https://s.test/a", 200), status=200, headers={}))
    assert plain["gate"] == "" and not plain["redirected"]


def test_sanitize_keeps_only_the_known_shape_and_bounds_strings():
    dirty = {"title": "T\x00itle", "links": [{"text": "x" * 900, "kind": "route", "to": "/a", "evil": "<script>"}, "junk"],
             "forms": [{"method": "POST", "action": "/go", "fields": [{"name": "a"}], "extra": 1}], "unknown": {"a": 1}}
    clean = controls.sanitize(dirty)
    assert "\x00" not in clean["title"]
    assert len(clean["links"]) == 1 and len(clean["links"][0]["text"]) <= 200 and "evil" not in clean["links"][0]
    assert "extra" not in clean["forms"][0] and "unknown" not in clean
    assert controls.sanitize("nope") == {} and controls.sanitize(None) == {}


# ---------------------------------------------------------------- flow map

def _pages():
    chrome = [{"text": "Home", "kind": "route", "to": "/", "in": "header"}, {"text": "Cart", "kind": "route", "to": "/cart", "in": "header"}]
    def page(route, extra_links=(), forms=(), nav=None):
        return {"controls": {"links": [*chrome, *extra_links], "forms": list(forms), "nav": nav or {"requested": route, "final": route, "redirected": False}}, "style": {}}
    return {
        "/": page("/", [{"text": "Phone", "kind": "route", "to": "/p/phone", "in": "body"}]),
        "/p/phone": page("/p/phone", forms=[{"method": "POST", "action": "/cart/add", "kind": "route", "submit": ["Add to cart"]}]),
        "/cart": page("/cart"),
        "/account": page("/account", nav={"requested": "/account", "final": "/login", "redirected": True, "gate": "login", "redirects": [{"url": "/account", "status": 302}]}),
    }


def test_edges_collapse_site_chrome_and_classify_kinds():
    es, site_nav = flow_map.edges(_pages())
    kinds = {(e["from"], e["to"], e["kind"]) for e in es}
    assert ("/", "/p/phone", "link") in kinds
    assert ("/p/phone", "/cart/add", "form") in kinds
    assert ("/account", "/login", "gate") in kinds
    assert not any(e["kind"] == "nav" and e["to"] in ("/", "/cart") for e in es), "chrome links are drawn once, not per page"
    assert {n["to"] for n in site_nav} >= {"/", "/cart"}


def test_flow_wire_is_valid_and_mermaid_names_every_page():
    lines = flow_map.wire_lines(_pages(), "Shop")
    assert lines[0].startswith('screen "Flow map · Shop"') and all('"' in l or l.startswith("  ") for l in lines)
    assert any("sign-in gate" in l for l in lines)
    text = flow_map.mermaid(_pages(), "Shop")
    assert text.startswith("flowchart") and "/p/phone" in text and "/account" in text


def test_controls_markdown_lists_behaviour_and_mapping():
    pages = _pages()
    md = flow_map.controls_markdown("/p/phone", pages["/p/phone"]["controls"], {"page": {"view": "shop/views.py:12"}, "controls": {}})
    assert "## Controls" in md and "Add to cart" in md and "shop/views.py:12" in md
    gated = flow_map.controls_markdown("/account", pages["/account"]["controls"])
    assert "sign-in" in gated and "/login" in gated


def test_sitemap_edges_resolve_real_screens_and_reject_bad_edges():
    chrome = [{"text": "Home", "kind": "route", "to": "/", "in": "header"}]
    pages = {
        "/": {"controls": {"links": [
            *chrome,
            {"text": "Phone", "kind": "route", "to": "/p/phone", "in": "body"},
            {"text": "Phone again", "kind": "route", "to": "/p/phone", "in": "header"},
            {"text": "Ghost", "kind": "route", "to": "/ghost", "in": "body"},
        ], "forms": [], "nav": {"requested": "/", "final": "/", "redirected": False}}, "style": {}},
        "/p/phone": {"controls": {"links": [], "forms": [
            {"method": "POST", "action": "/p/phone", "kind": "route", "submit": ["Self post"]},
        ], "nav": {"requested": "/p/phone", "final": "/p/phone", "redirected": False}}, "style": {}},
        "/cart": {"controls": {"links": [], "forms": [
            {"method": "POST", "action": "/cart/add", "kind": "route", "submit": ["Add to cart"]},
        ], "nav": {"requested": "/cart", "final": "/cart", "redirected": False}}, "style": {}},
    }
    screens = [
        {"id": "home", "route": "/"},
        {"id": "phone", "route": "/p/phone"},
        {"id": "cart", "route": "/cart"},
    ]
    edges = flow_map.sitemap_edges(pages, screens)
    assert not any(e["to"] == "/ghost" for e in edges), "unknown route must not resolve"
    nav = [e for e in edges if e["from"] == "home" and e["to"] == "phone"]
    assert len(nav) == 1 and nav[0]["kind"] == "navigation" and nav[0]["label"] == "Phone"
    assert not any(e["from"] == "phone" and e["to"] == "phone" for e in edges), "self edge rejected"
    # /cart/add is not a screen; the valid home -> phone edge still survives.
    assert len(edges) == 1


def test_sitemap_edges_keep_form_kind_and_short_label():
    pages = {
        "/p/phone": {"controls": {"links": [], "forms": [
            {"method": "POST", "action": "/cart", "kind": "route", "submit": ["Add to cart " + "x" * 80]},
        ], "nav": {"requested": "/p/phone", "final": "/p/phone", "redirected": False}}, "style": {}},
        "/cart": {"controls": {"links": [], "forms": [], "nav": {"requested": "/cart", "final": "/cart", "redirected": False}}, "style": {}},
    }
    edges = flow_map.sitemap_edges(pages, {"/p/phone": "phone", "/cart": "cart"})
    assert edges == [{"from": "phone", "to": "cart", "kind": "form", "label": ("POST Add to cart " + "x" * 80)[:60]}]


def test_captured_pages_reads_scratch_metas_only(tmp_path):
    folder = tmp_path / "planning"
    folder.mkdir()
    (folder / "a.json").write_text(json.dumps({"url": "https://s.test/shop/", "controls": {"links": [{"text": "x", "kind": "route", "to": "/y"}]}}))
    (folder / "bad.json").write_text("{not json")
    (folder / "nocontrols.json").write_text(json.dumps({"url": "https://s.test/z"}))
    assert set(flow_map.captured_pages(tmp_path)) == {"/shop"}


# ---------------------------------------------------------------- source mapping

def test_django_mapping_finds_view_and_form(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "urls.py").write_text("from django.urls import path\nfrom . import views\nurlpatterns = [path('login/', views.login_view, name='login')]\n")
    (tmp_path / "app" / "views.py").write_text("def login_view(request):\n    return render(request, 'login.html')\n")
    (tmp_path / "app" / "forms.py").write_text("from django import forms\nclass LoginForm(forms.Form):\n    email = forms.EmailField()\n    password = forms.CharField()\n")
    (tmp_path / "app" / "templates").mkdir()
    (tmp_path / "app" / "templates" / "login.html").write_text('<form method="post"><a href="/register/">Register</a>{{ form.email }}</form>')
    pages = {"/login": {"controls": {"framework": "django", "nav": {"requested": "/login", "final": "/login/"},
                                     "links": [{"text": "Register", "kind": "route", "to": "/register/", "in": "body"}],
                                     "forms": [{"method": "POST", "action": "/login/", "kind": "route",
                                                "fields": [{"name": "email"}, {"name": "password"}], "submit": ["Log in"]}]}, "style": {}}}
    mapped = control_map.map_project(tmp_path, pages)
    page = mapped.get("/login", {}).get("page", {})
    assert "login_view" in json.dumps(page) and "LoginForm" in json.dumps(mapped["/login"])


def test_mapping_is_silent_when_the_source_has_nothing(tmp_path):
    pages = {"/x": {"controls": {"framework": "django", "links": [{"text": "A", "kind": "route", "to": "/a/"}], "forms": [], "nav": {}}, "style": {}}}
    assert not control_map.map_project(tmp_path, pages).get("/x", {}).get("page")


# ---------------------------------------------------------------- base style

def _raw(button_bg=(213, 0, 50)):
    rec = lambda k, t, box, **x: {"k": k, "t": t, "r": box, "d": "block", **x}
    white, ink = [255, 255, 255, 1], [17, 17, 17, 1]
    return {"desktop": {"records": [
        rec(1, "body", [0, 0, 1440, 900], bg=white, ff="Inter"),
        rec(2, "p", [0, 0, 600, 24], tb=True, fz=16, fg2=ink, ff="Inter"),
        rec(3, "button", [0, 100, 120, 40], bg=[*button_bg, 1], fg2=white, fz=14, rad=5, fw=600, ff="Inter", tb=True),
        rec(4, "input", [0, 200, 300, 38], bg=white, fz=16, rad=6, bdw=[1, 1, 1, 1], ff="Inter"),
    ]}}


def test_style_summary_reads_button_and_font():
    s = base_style.summarise(_raw())
    assert s["font"] == "Inter" and s["size"] == 16
    assert s["button"]["bg"].lower() == "#d50032" and s["button"]["radius"] == 5
    assert base_style.summarise({}) == {}


def test_style_aggregate_takes_the_modal_value_and_css_uses_it():
    agg = base_style.aggregate([base_style.summarise(_raw()), base_style.summarise(_raw()), base_style.summarise(_raw((0, 0, 0)))])
    assert agg["button"]["bg"].lower() == "#d50032"
    css = base_style.to_css(agg)
    assert "#d50032" in css and "Inter" in css
    assert base_style.stencil_lines(agg, "Shop")[0].startswith('screen "Base template · Shop"')


# ---------------------------------------------------------------- dry-run page render

def test_sanitise_html_removes_scripts_handlers_and_remote_resources():
    dirty = ('<!doctype html><html><head><script>alert(1)</script><link rel="stylesheet" href="https://x.test/a.css">'
             '<style>@import "https://x.test/b.css";.a{background:url(https://x.test/i.png)}</style></head>'
             '<body onload="x()"><img src="https://x.test/p.png"><a href="javascript:go()" onclick="y()">hi</a></body></html>')
    clean = page_render.sanitise_html(dirty)
    for bad in ("<script", "onload", "onclick", "x.test", "javascript:", "<link", "@import"):
        assert bad not in clean
    assert "<a " in clean and "hi" in clean


def test_parse_reply_takes_json_or_a_bare_document_and_refuses_prose():
    doc = "<!doctype html><html><body><p>x</p></body></html>"
    assert "<p>x</p>" in page_render.parse_reply(json.dumps({"html": doc}))
    assert "<p>x</p>" in page_render.parse_reply("```json\n" + json.dumps({"html": doc}) + "\n```")
    assert "<p>x</p>" in page_render.parse_reply("here you go\n" + doc)
    with pytest.raises(ValueError):
        page_render.parse_reply("I cannot do that.")


def test_dry_run_refuses_to_write_inside_a_project_folder(tmp_path):
    project = tmp_path / "client"
    project.mkdir()
    with pytest.raises(ValueError):
        page_render.check_output_dir(project / "out", extra_forbidden=[project.resolve()])
    scratch = tmp_path / "scratch"
    assert page_render.check_output_dir(scratch, extra_forbidden=[project.resolve()]) == scratch.resolve()


def test_prompt_carries_stencil_style_and_controls_but_no_secrets():
    msgs = page_render.build_messages(route="/login", stencil=['screen "x" device=desktop layout=v2', "  stack"],
                                      style={"font": "Inter", "size": 16, "button": {"bg": "#d50032"}}, controls={"links": [], "forms": []})
    text = json.dumps(msgs)
    assert "layout=v2" in text and "#d50032" in text and msgs[0]["role"] == "system"


# ---------------------------------------------------------------- scoring

def _png(path, bars, size=(400, 300), bg=255, ink=0):
    arr = np.full((size[1], size[0], 3), bg, dtype=np.uint8)
    for x, y, w, h in bars:
        arr[y:y + h, x:x + w] = ink
    Image.fromarray(arr).save(path)
    return str(path)


def test_scores_reward_matching_layout_and_ignore_polarity(tmp_path):
    bars = [(20, 20, 200, 20), (20, 80, 300, 40), (20, 160, 100, 20)]
    a = _png(tmp_path / "a.png", bars)
    same = _png(tmp_path / "same.png", bars)
    moved = _png(tmp_path / "moved.png", [(200, 220, 150, 40)])
    dark = _png(tmp_path / "dark.png", bars, bg=20, ink=235)
    read = {"ph": 300, "pw": 400, "records": []}
    assert render_score.score(read, read, a, same, stencil=True)["layout"] > 0.95
    assert render_score.score(read, read, a, moved, stencil=True)["layout"] < 0.6
    assert render_score.structure_score(a, dark) > 0.9
    assert render_score.ink_score(a, a) == (1.0, 1.0)
    short = {"ph": 150, "pw": 400, "records": []}
    assert render_score.score(read, short, a, same, stencil=True)["height"] == 0.5


def test_independent_scoring_modes(tmp_path):
    real = {"pw": 400, "ph": 300, "records": [{"t": "img", "r": [20, 20, 160, 80], "media": True}]}
    same = {"pw": 400, "ph": 300, "records": [{"t": "i", "r": [20, 20, 160, 80]}]}
    moved = {"pw": 400, "ph": 300, "records": [{"t": "i", "r": [220, 20, 160, 80]}]}
    missing = str(tmp_path / "no-screenshot.png")
    assert render_score.score(real, same, missing, missing, True, mode="layout-only") == {"layout_only": 1.0}
    assert render_score.score(real, moved, missing, missing, True, mode="layout-only") == {"layout_only": 0.0}

    original = _png(tmp_path / "original.png", [(20, 20, 160, 80)])
    modified = _png(tmp_path / "modified.png", [(20, 20, 160, 80)], ink=40)
    combined = render_score.score(real, same, original, modified, stencil=True)
    assert render_score.score(real, same, original, modified, True, mode="structure-only") == {
        "structure_only": combined["structure"],
    }


# ---------------------------------------------------------------- deterministic renderer (ticket 529)

def test_deterministic_render_composes_style_template_and_project_theme(tmp_path):
    project = tmp_path / "shop"
    project.mkdir()
    (project / "tokens.css").write_text(":root { --accent: #0a7f5a; --text: #102030; }\n", encoding="utf-8")
    style = {"font": "Inter", "size": 16, "button": {"bg": "#d50032", "radius": 5}}
    dsl = ['screen "Shop" device=desktop route=/shop layout=v2 vw=1440 ph=900 bg=white',
           '  stack pad="24 32" gap=16',
           '    heading "Overview" fs=32 fw=650 lh=40 at768="fs:24;fw:600;lh:32"',
           '    row gap=12',
           '      text "Menu" show=desktop',
           '      link "Basket" route=/cart',
           '      button "Buy" variant=primary route=/checkout']
    first = page_render.render_stencil_html(route="/shop", name="Shop", stencil=dsl, style=style, project_folder=project)
    second = page_render.render_stencil_html(route="/shop", name="Shop", stencil=dsl, style=style, project_folder=project)
    assert first == second
    for expected in ("--wf-color-accent: #0a7f5a", "--wf-color-ink: #102030", "#d50032", "Overview",
                     'href="/cart"', 'href="/checkout"', "@media(max-width:768px)", "justify-content"):
        assert expected in first
    assert "script-src" not in first and "<script" not in first.lower()


def test_render_page_never_calls_the_model_and_escapes_hostile_input(tmp_path, monkeypatch):
    from distr.core.planning import runtime
    monkeypatch.setattr(runtime, "create_stream", lambda *a, **k: (_ for _ in ()).throw(AssertionError("LLM called")))
    dsl = ['screen "Shop" layout=v2 vw=1440 ph=900',
           '  heading "<script>alert(1)</script>"',
           '  link "Evil" route="javascript:alert(1)"']
    result = page_render.render_page(route="/", name="Shop", stencil=dsl,
                                     style={"font": "Inter", "size": 16}, out_dir=tmp_path / "scratch")
    html = (tmp_path / "scratch" / "shop.html").read_text(encoding="utf-8")
    assert result["deterministic"] is True and result["chars"] == len(html)
    assert "<script>alert" not in html and "javascript:" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert 'href="#"' in html


def test_render_keeps_mobile_content_and_applies_at768_typography():
    dsl = ['screen "Shop" layout=v2 vw=1440 ph=900 bg=white',
           '  heading "Overview" fs=32 fw=650 lh=40 at768="fs:24;fw:600;lh:32"',
           '  text "Mobile only" show=mobile',
           '  link "Terms" route=/terms fs=16 at768="fs:14;ta:center"']
    html = page_render.render_stencil_html(route="/shop", name="Shop", stencil=dsl)
    assert "Mobile only" in html
    assert "@media(min-width:769px){.d2{display:none!important}}" in html
    assert re.search(r"\.d1-t\{[^}]*font-size:32px", html)
    assert re.search(r"@media\(max-width:768px\)\{\.d1-t\{[^}]*font-size:24px", html)
    assert re.search(r"@media\(max-width:768px\)\{\.d1-t\{[^}]*line-height:32px", html)
    assert re.search(r"@media\(max-width:768px\)\{\.d3-t\{[^}]*font-size:14px", html)


def test_render_uses_theme_tokens_for_fills_and_rejects_bad_layout_values():
    dsl = ['screen "Shop" layout=v2 vw=1440 ph=900 bg=white',
           '  card fill=dark pad="1;color:red" radius=8',
           '    text "On dark" tone=light']
    html = page_render.render_stencil_html(route="/shop", name="Shop", stencil=dsl,
                                           style={"font": "Inter", "button": {"bg": "#d50032"}})
    assert "var(--wf-color-ink)" in html and "var(--wf-color-accent)" in html
    assert "color:red" not in html and "pad:1;" not in html
    assert not re.search(r'background:\s*#0f172a|background:\s*#2563eb|background:\s*#e4e8ee', html)
    assert ".d1{box-sizing:border-box" in html and "background:var(--wf-color-ink)" in html


def test_render_selects_screen_by_page_id_and_reports_project_template(tmp_path):
    project = tmp_path / "shop"
    project.mkdir()
    (project / "tokens.css").write_text(":root { --accent: #0a7f5a; --text: #102030; }\n", encoding="utf-8")
    dsl = ['screen "Home" id=home layout=v2', '  heading "Home"',
           'screen "Cart" id=cart layout=v2', '  heading "Cart"']
    html = page_render.render_stencil_html(route="/cart", name="Cart", stencil=dsl, page_id="cart")
    assert "Cart" in html and "Home" not in html
    result = page_render.render_page(route="/cart", name="Cart", stencil=dsl, style={"font": "Inter"},
                                     out_dir=tmp_path / "scratch", project_folder=project, page_id="cart")
    assert result["template"] == "shop-base"


def test_render_defect_regressions_theme_shell_labels_buttons_and_limits():
    base = {
        "theme": {"font": "Inter", "displayFont": "Inter", "background": "#101010", "surface": "#202020",
                  "ink": "#f0f0f0", "muted": "#999999", "line": "#333333", "accent": "#ff0000",
                  "accentInk": "#ffffff", "header": "#111111", "headerInk": "#ffffff",
                  "footer": "#222222", "footerInk": "#ffffff"},
        "shell": 'header "Acme"\n  nav\n    link "Home" route=/',
    }
    dsl = ['screen "Shop" layout=v2 vw=1440 ph=900 bg=white',
           '  card fill=dark',
           '    text "Total = $5" tone=light',
           '  button "Buy" variant=primary route=/buy',
           '  button "More" variant=secondary',
           '  list rep=3 items="One|Two|Three"',
           '    text "One"']
    html = page_render.render_stencil_html(route="/shop", name="Shop", stencil=dsl, stencil_base=base)
    # CSP survives sanitise_html.
    assert '<meta http-equiv="Content-Security-Policy"' in html
    assert "default-src 'none'" in html
    # Quoted labels containing "=" are labels, not attributes.
    assert "Total = $5" in html
    # Text leaves are transparent, so a dark card + light tone stays readable.
    assert re.search(r'class="node plain text d\d+"', html)
    assert re.search(r'\.d\d+-t\{[^}]*color:var\(--wf-color-surface\)', html)
    # Project theme background overrides the inline canvas background.
    assert ".stencil-themed .canvas{background:var(--stencil-background)!important" in html
    # Shell descendants are marked and inherit header/footer ink and nav layout.
    assert html.count("data-project-shell") >= 3
    assert ".stencil-themed [data-project-shell] nav{" in html
    assert ".stencil-themed [data-project-shell] :is(.label,nav,a){color:inherit}" in html
    # Buttons carry the type class + variant metadata; colour comes from CSS, not inline.
    assert re.search(r'class="node plain button d\d+"', html)
    assert 'data-wf-variant="primary"' in html
    assert "color:var(--wf-color-ink)" not in re.search(r'<button[^>]*style="([^"]*)"', html).group(1)
    assert ".button[data-wf-variant=secondary]" in html
    # rep + items render distinct labels.
    assert ">Two<" in html and ">Three<" in html
    # Nested repetition and deep nesting fail closed instead of exploding.
    huge = ['screen "S" layout=v2', '  list rep=50', '    list rep=50', '      list rep=50']
    assert "too many elements" in page_render.render_stencil_html(route="/", stencil=huge)
    deep = 'screen "S" layout=v2\n' + "\n".join("  " * i + "stack" for i in range(1, 80))
    assert "too deep" in page_render.render_stencil_html(route="/", stencil=deep)
