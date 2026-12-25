"""P16 tests: harness panel view models, routes, confirmation-gated actions, page assets."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_TRUST_DIR", str(tmp_path / "trust"))
    monkeypatch.setenv("DECISIONS_PROPOSE_CONFIRM_PATH", str(tmp_path / "propose_confirm.json"))
    monkeypatch.setenv("DECISIONS_JUDGMENT_DIR", str(tmp_path / "judgment"))
    monkeypatch.setenv("DECISIONS_POLICY_STATE", str(tmp_path / "policy.json"))
    monkeypatch.setenv("DECISIONS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("DECISIONS_MW_RECEIPTS", str(tmp_path / "receipts.jsonl"))
    return tmp_path


def test_panel_data_real_evidence_and_empty_state(tmp_path):
    from distr.core.harness.panel import panel_data

    empty = panel_data(tmp_path)
    assert empty["suite"] == "harness_panel"
    assert set(empty["empty_sections"]) >= {"scorecard", "dhb", "recursion", "library", "timeline"}
    # profile/ops/packs can still resolve global product state in an evidence-less workspace
    assert "profile" in empty["sections"] and "ops" in empty["sections"]
    for section in ("scorecard", "dhb", "recursion", "library", "timeline"):
        assert empty["sections"][section]["available"] is False
        assert empty["sections"][section]["empty_state"]

    real = panel_data(ROOT)
    assert "profile" in real["available_sections"]
    assert real["sections"]["profile"]["profile"] in ("minimal", "standard", "full")
    assert "dhb" in real["available_sections"]
    lb = real["sections"]["dhb"]["leaderboard"]
    assert lb and "recursion_mode" in lb[0]
    assert {"proxy", "live", "sweep", "fleet"} <= set(real["sections"]["recursion"]["sources"])
    assert real["sections"]["library"]["available"] is True
    assert real["sections"]["library"]["domains"]
    assert "timeline" in real["available_sections"]
    assert real["sections"]["timeline"]["run_marks"] >= 0


def test_panel_data_api_via_app_route():
    from fastapi.testclient import TestClient

    from distr.gui.web.server import create_app

    client = TestClient(create_app())
    resp = client.get("/api/harness/panel")
    assert resp.status_code == 200
    data = resp.json()
    assert data["suite"] == "harness_panel" and "sections" in data
    page = client.get("/harness/")
    assert page.status_code == 200
    html = page.text
    assert 'id="harness-title"' in html and 'role="tablist"' in html
    assert 'aria-selected="true"' in html and 'id="harness-confirm-dialog"' in html
    assert "/static/harness/js/harness.js" in html
    assert "/static/harness/css/harness.css" in html


def test_panel_actions_dry_run_propose_execute_confirm_and_receipt(monkeypatch):
    from distr.core.harness import panel
    from distr.core.trust.propose_confirm import ProposeConfirmError

    plan = panel.action_plan("run_flywheel", {})
    assert plan["dry_run"] is True and "harvest_judgments" in plan["would_run"]
    with pytest.raises(ValueError):
        panel.action_plan("rm_rf", {})
    # propose creates a checksum-bound token bound to the action + params
    prop = panel.propose_panel_action("run_flywheel", {"x": 1})
    assert prop["ok"] and prop["token_id"].startswith("pc-") and prop["checksum"]
    assert "run_flywheel" in prop["readable"] or "harness:action:run_flywheel" in str(prop["items"])
    # execution uses the confirmed token and records a receipt
    monkeypatch.setattr(panel, "_execute_action",
                        lambda action, params, root: {"ok": True, "summary": {"stub": True}})
    res = panel.execute_panel_action("run_flywheel", {"x": 1}, prop["token_id"], root=ROOT)
    assert res["ok"] is True and res["receipt_id"]
    assert res["result"] == {"stub": True}
    assert res["confirmed_at"]
    # token is single-use: replay fails closed
    with pytest.raises(ProposeConfirmError) as exc:
        panel.execute_panel_action("run_flywheel", {"x": 1}, prop["token_id"], root=ROOT)
    assert exc.value.code in ("replay", "used")
    # params bound by checksum: different params fail
    prop2 = panel.propose_panel_action("run_flywheel", {"x": 2})
    with pytest.raises(ProposeConfirmError) as exc2:
        panel.execute_panel_action("run_flywheel", {"x": 3}, prop2["token_id"], root=ROOT)
    assert exc2.value.code == "args_mismatch"


def test_panel_action_routes_dry_run_and_confirmation_required(monkeypatch):
    from fastapi import HTTPException

    from distr.gui.web.routes import harness as route_mod

    body = route_mod.ActionRequest(params={"task_id": "noisy-code-review"}, dry_run=True)
    plan = asyncio.run(route_mod.harness_action_propose("run_recursion", body))
    assert plan["dry_run"] is True and "model_proposer" in plan["would_run"]

    body_exec = route_mod.ActionRequest(params={}, token=None)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(route_mod.harness_action_execute("run_flywheel", body_exec))
    assert exc.value.status_code == 409 and "confirmation_token_required" in str(exc.value.detail)

    body_dry = route_mod.ActionRequest(params={}, dry_run=True)
    out = asyncio.run(route_mod.harness_action_execute("run_flywheel", body_dry))
    assert out["dry_run"] is True and out["executed"] is False

    from distr.core.harness import panel

    monkeypatch.setattr(panel, "_execute_action",
                        lambda action, params, root: {"ok": True, "summary": {"stub": True}})
    prop = asyncio.run(route_mod.harness_action_propose("run_flywheel",
                                                        route_mod.ActionRequest(params={})))
    exec_body = route_mod.ActionRequest(params={}, token=prop["token_id"])
    result = asyncio.run(route_mod.harness_action_execute("run_flywheel", exec_body))
    assert result["ok"] is True and result["receipt_id"]
    # invalid token maps to 409 conflict
    bad = route_mod.ActionRequest(params={}, token="pc-doesnotexist")
    with pytest.raises(HTTPException) as exc_bad:
        asyncio.run(route_mod.harness_action_execute("run_flywheel", bad))
    assert exc_bad.value.status_code == 409


def test_panel_assets_and_nav_wired_by_default():
    base = ROOT / "distr" / "gui" / "web"
    js = (base / "static" / "harness" / "js" / "harness.js").read_text(encoding="utf-8")
    css = (base / "static" / "harness" / "css" / "harness.css").read_text(encoding="utf-8")
    tmpl = (base / "templates" / "harness" / "index.html").read_text(encoding="utf-8")
    base_html = (base / "templates" / "base.html").read_text(encoding="utf-8")
    server_py = (base / "server.py").read_text(encoding="utf-8")
    assert '"/api/harness"' in js and '"/panel"' in js and "X-DecisionsAI-Internal-Token" in js
    assert "fetch(" in js and "harness-error" in js and "ArrowRight" in js and "ArrowLeft" in js
    assert "dialog" in tmpl.lower() and "tablist" in tmpl and "tabpanel" in tmpl
    assert "@media" in css and "focus-visible" in css
    assert 'href="/harness/"' not in base_html
    assert 'bolt.png' in base_html
    assert "harness_panel_router" in server_py and '"/harness/"' in server_py
    # shipped enabled by default: no env switch gating the panel
    assert "DECISIONS_PANEL" not in js and "DECISIONS_PANEL" not in tmpl
    panel_src = (ROOT / "distr" / "core" / "harness" / "panel.py").read_text(encoding="utf-8")
    assert "DECISIONS_PANEL" not in panel_src


def test_cli_panel_show_json():
    from distr.core.cli import run

    payload, code = run(["panel", "show", "--json"])
    assert code == 0 and payload["suite"] == "harness_panel"
    assert "sections" in payload and "profile" in payload["sections"]
