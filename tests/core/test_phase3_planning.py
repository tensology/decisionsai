"""Phase 3 (ALTITUDE Axis): Unified Planning Quality Gate (DESIGN.md + A11y + Anti-Slop) & Capture API."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from distr.core.design.capture import capture_chain
from distr.core.design.quality import audit_planning_html
from distr.gui.web.routes.development import planning_designs
from distr.gui.web.security import require_internal_token_dependency

CLEAN_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>DecisionsAI Planning</title>
</head>
<body>
  <main>
    <h1>Project Sitemap</h1>
    <h2>Interface Blueprints</h2>
    <img src="preview.png" alt="Homepage layout preview">
    <label for="page-name">Page Name</label>
    <input id="page-name" type="text">
    <button type="button">Save Blueprint</button>
  </main>
</body>
</html>
"""

SLOPPY_HTML = """<!doctype html>
<html>
<head><title></title></head>
<body>
  <h1>First</h1>
  <h3>Skipped Heading</h3>
  <p>Lorem ipsum dolor sit amet</p>
  <img src="hero.png">
  <input type="text">
  <div onclick="save()" style="color: #ff00ff;">Click me</div>
  <button></button>
</body>
</html>
"""


def _client() -> TestClient:
    app = FastAPI()
    router = APIRouter()
    planning_designs.register_routes(router, None)
    app.include_router(router)
    app.dependency_overrides[require_internal_token_dependency] = lambda: None
    return TestClient(app)


def test_clean_planning_page_passes_all_three_gates():
    report = audit_planning_html(CLEAN_HTML)
    assert report["ok"] is True, report
    assert report["score"] == 100
    assert report["design_gate"]["ok"] is True
    assert report["a11y"]["ok"] is True
    assert report["anti_slop"]["ok"] is True


def test_sloppy_page_fails_design_a11y_and_anti_slop_gates():
    report = audit_planning_html(SLOPPY_HTML)
    assert report["ok"] is False
    assert report["score"] < 50
    a11y_codes = {f["code"] for f in report["a11y"]["findings"]}
    slop_codes = {f["code"] for f in report["anti_slop"]["findings"]}
    gate_codes = {f["code"] for f in report["design_gate"]["findings"]}
    assert {"html_missing_lang", "missing_title", "img_missing_alt", "input_missing_label", "clickable_non_interactive", "button_missing_name", "skipped_heading_level"} <= a11y_codes
    assert "placeholder_copy" in slop_codes
    assert "off_contract_color" in gate_codes


def test_capture_chain_to_audit_roundtrip(tmp_path):
    src = tmp_path / "reference.html"
    src.write_text(
        """<!doctype html><html lang="en"><head><meta name="viewport" content="width=device-width,initial-scale=1"><title>Ref</title>
        <style>:root { --studio-bg: #111827; } body { color: #f8fafc; background: #111827; font-family: Inter, sans-serif; }</style></head>
        <body><main><h1>Brand Home</h1><button>Start</button></main></body></html>""",
        encoding="utf-8",
    )
    out = tmp_path / "captured"
    cap = capture_chain(str(src), name="Brand Ref", out_dir=out)
    design_md = Path(cap["design_md_path"])
    assert design_md.is_file()
    report = audit_planning_html(src.read_text(encoding="utf-8"), design_md_path=design_md, project_root=tmp_path)
    assert report["a11y"]["ok"] is True
    assert report["anti_slop"]["ok"] is True


def test_planning_design_audit_and_capture_http_routes(tmp_path):
    client = _client()
    r_ok = client.post("/workflows/studio/planning/designs/audit", json={"html": CLEAN_HTML})
    assert r_ok.status_code == 200
    assert r_ok.json()["ok"] is True

    r_bad = client.post("/workflows/studio/planning/designs/audit", json={"html": SLOPPY_HTML})
    assert r_bad.status_code == 200
    assert r_bad.json()["ok"] is False

    src = tmp_path / "sample.html"
    src.write_text(CLEAN_HTML, encoding="utf-8")
    r_cap = client.post(
        "/workflows/studio/planning/designs/capture",
        json={"target": str(src), "name": "Sample", "out_dir": str(tmp_path / "out")},
    )
    assert r_cap.status_code == 200
    assert Path(r_cap.json()["design_md_path"]).is_file()
