"""Trust Kernel Phase 6: scorecard, proof API, policy packs and audit export."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from distr.core.trust.audit import export_audit_bundle, receipts_expired, signing_key_fingerprint
from distr.core.trust.contract import compile_trust_contract
from distr.core.trust.evidence import build_evidence_item
from distr.core.trust.policy_packs import load_project_policy, save_project_policy
from distr.core.trust.scorecard import build_trust_scorecard
from distr.core.trust.receipts import load_receipts, verify_receipt_chain


def _verified_item(tmp_path, monkeypatch):
    import distr.core.workspace_memory.paths as wm_paths
    from distr.core.workflow.chunk_scheduler import (
        claim_next_chunk,
        evaluate_merge_gate,
        record_chunk_evidence,
        record_chunk_result,
    )
    from distr.core.workflow.work_item import compile_work_item

    monkeypatch.setattr(wm_paths, "WORKSPACES_ROOT", tmp_path / "workspaces")
    monkeypatch.setattr("distr.core.mempalace.wiring.dual_write_workspace_event", lambda **_: None)
    monkeypatch.setenv("DECISIONS_TELEMETRY_DIR", str(tmp_path / "telemetry"))
    monkeypatch.setenv("DECISIONS_TRUST_DIR", str(tmp_path / "trust"))
    item = compile_work_item(
        goal="Fix report totals.\n- [ ] tests pass",
        tasks=[{"title": "Edit report", "checks": ["tests pass"], "allowed_paths": ["src/report.py"]}],
        project_id=9, thread_id=12,
    )
    chunk = claim_next_chunk(item)
    verification = {"status": "passed", "checks": [{"check": "pytest -q tests/report.py", "status": "passed"}], "verifier": "verifier-1"}
    evidence = record_chunk_evidence(item, chunk, passed=True, verification=verification)
    record_chunk_result(
        item, chunk["id"], passed=True, summary="fixed", evidence=evidence,
        verification=verification, changed_paths=["src/report.py"],
    )
    assert evaluate_merge_gate(item)["ok"] is True
    return item


def test_scorecard_verified_contains_requirements_checks_scope_and_proof(tmp_path, monkeypatch):
    item = _verified_item(tmp_path, monkeypatch)
    receipts = load_receipts()
    chain = verify_receipt_chain()
    card = build_trust_scorecard(item, receipts=receipts, chain=chain)
    assert card["status"] == "verified"
    assert card["acceptance"]["ok"] is True and card["acceptance"]["covered"] == ["tests pass"]
    assert card["requirement_map"][0]["requirement"] == "tests pass"
    assert card["requirement_map"][0]["covered"] is True
    assert card["evidence"]["passing"] >= 1
    assert card["chunks"][0]["status"] == "passed"
    assert card["chunks"][0]["trust_receipt_id"]
    assert card["checks"] and card["checks"][0]["passed"] is True
    assert card["changed_paths"] == ["src/report.py"]
    assert card["scope_drift"]["ok"] is True
    assert card["proof"]["receipt_id"]
    assert card["proof"]["chain_ok"] is True and card["proof"]["event"] == "work_item_completed"
    assert card["rework_count"] == 0


def test_scorecard_blocked_on_scope_drift_and_missing_evidence(monkeypatch):
    item = compile_trust_contract({
        "id": "wi-drift", "goal": "Edit report", "project_id": 9,
        "allowed_write_paths": ["src/report.py"],
    })
    score = build_trust_scorecard({
        "id": "wi-drift", "title": "Drift", "goal": "Edit report", "state": "done",
        "trust_contract": item,
        "acceptance": ["tests pass"],
        "chunks": [{
            "id": "c1", "title": "Edit", "status": "passed", "allowed_paths": ["src/report.py"],
            "changed_paths": ["src/auth.py"], "evidence_items": [],
            "review": {"passed": True, "required": False},
        }],
    }, receipts=[], chain={"ok": True, "count": 0, "errors": []})
    assert score["status"] == "blocked"
    assert score["scope_drift"]["ok"] is False
    assert score["scope_drift"]["outside_paths"] == ["src/auth.py"]
    assert score["acceptance"]["missing"] == ["tests pass"]


def test_policy_pack_narrows_contract_and_is_loaded_from_disk(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_TRUST_DIR", str(tmp_path / "trust"))
    policy = save_project_policy(9, {
        "allowed_write_paths": ["src/report.py"],
        "forbidden_actions": ["deploy"],
        "forbidden_commands": ["rm -rf"],
        "network_policy": "deny",
        "secret_refs": ["DEPLOY_KEY"],
    })
    assert policy["allowed_write_paths"] == ["src/report.py"]
    assert load_project_policy(9)["secret_refs"] == ["DEPLOY_KEY"]
    contract = compile_trust_contract({
        "id": "wi-policy", "goal": "Edit report", "project_id": 9,
        "allowed_write_paths": ["."], "network_policy": "allow", "secret_refs": ["OTHER"],
    })
    assert contract["allowed_write_paths"] == ["src/report.py"]
    assert contract["network_policy"] == "deny"
    assert "deploy" in contract["forbidden_actions"]
    assert contract["secret_refs"] == []
    assert contract["policy_pack"]["project_id"] == 9
    from distr.core.trust.policy import evaluate_policy
    assert evaluate_policy(contract, action="write", requested_path="src/report.py")["allowed"] is True
    assert evaluate_policy(contract, action="write", requested_path="src/auth.py")["allowed"] is False
    assert evaluate_policy(contract, action="write", requested_path="other.py")["allowed"] is False


def test_audit_export_and_receipt_retention(tmp_path, monkeypatch):
    _verified_item(tmp_path, monkeypatch)
    bundle = export_audit_bundle()
    assert bundle["chain"]["ok"] is True
    assert bundle["count"] >= 2
    assert len(bundle["signing_key_fingerprint"]) == 16
    assert bundle["signing_key_fingerprint"] == signing_key_fingerprint()
    assert bundle["retention_days"] >= 1
    assert receipts_expired() == []


def test_trust_api_routes_for_scorecard_receipt_verify_export_and_policy(tmp_path, monkeypatch):
    from distr.gui.web.routes.development.threads import register_routes
    from distr.core.workflow import chunk_scheduler

    item = _verified_item(tmp_path, monkeypatch)
    monkeypatch.setattr(chunk_scheduler, "list_thread_work_items", lambda chat_id: [item] if int(chat_id) == 12 else [])
    app, router = FastAPI(), APIRouter()
    register_routes(router, None)
    app.include_router(router)
    client = TestClient(app)

    trust = client.get("/workflows/studio/tasks/12/trust")
    assert trust.status_code == 200
    body = trust.json()
    assert body["success"] is True and body["scorecard"]["status"] == "verified"
    assert body["scorecard"]["proof"]["chain_ok"] is True

    receipt = client.get(f"/workflows/studio/work-items/{item['id']}/receipt")
    assert receipt.status_code == 200
    assert receipt.json()["receipt"]["event"] == "work_item_completed"
    assert receipt.json()["chain"]["ok"] is True

    verify = client.get("/workflows/studio/trust/receipts/verify")
    assert verify.status_code == 200 and verify.json()["ok"] is True

    export = client.get("/workflows/studio/trust/export")
    assert export.status_code == 200 and export.json()["chain"]["ok"] is True

    policy_put = client.put("/workflows/studio/projects/9/trust-policy", json={
        "allowed_write_paths": ["src"], "network_policy": "deny",
    })
    assert policy_put.status_code == 200 and policy_put.json()["policy"]["allowed_write_paths"] == ["src"]
    policy_get = client.get("/workflows/studio/projects/9/trust-policy")
    assert policy_get.status_code == 200 and policy_get.json()["policy"]["network_policy"] == "deny"


def test_frontend_trust_scorecard_surface_markers():
    source = Path("distr/gui/web/static/development/threads/sticky-info.js").read_text(encoding="utf-8")
    for marker in ("Trust Scorecard", "Show me the proof", "/workflows/studio/tasks/", "renderTrustDetail", "data-overview-proof"):
        assert marker in source, marker
    css = Path("distr/gui/web/static/development/threads/styles.css").read_text(encoding="utf-8")
    assert ".overview-trust-status.status-verified" in css and ".overview-proof-json" in css
