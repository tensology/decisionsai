"""M2 Proof-Carrying Completion tests: checkers, 3 workflow bundle types, tamper detection, coverage."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

FIXTURE_PY = ROOT / "tests" / "fixtures" / "codegraph" / "py-repo"


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_TRUST_DIR", str(tmp_path / "trust"))
    monkeypatch.setenv("DECISIONS_POLICY_STATE", str(tmp_path / "policy_state.json"))
    monkeypatch.setenv("DECISIONS_CODEGRAPH_DB", str(tmp_path / "graph.sqlite"))
    return tmp_path


def _proof_repo(tmp_path: Path) -> Path:
    from distr.core.codegraph.indexer import index_workspace

    repo = tmp_path / "repo"
    shutil.copytree(FIXTURE_PY, repo)
    (repo / ".decisions").mkdir(exist_ok=True)
    (repo / ".decisions" / "graph.json").write_text(json.dumps({"enabled": True}), encoding="utf-8")
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "test_ok.py").write_text("def test_ok():\n    assert 1 == 1\n", encoding="utf-8")
    (repo / "pytest.ini").write_text("[pytest]\ntestpaths = tests\n", encoding="utf-8")
    (repo / "design").mkdir(exist_ok=True)
    (repo / "design" / "DESIGN.md").write_text("""---
name: Proof Fixture
colors:
  bg: "#0d1642"
  accent: "#f97316"
typography:
  body:
    fontFamily: Inter
    fontSize: 14px
rounded:
  sm: 8px
spacing:
  sm: 8px
components:
  button-primary:
    backgroundColor: "{colors.accent}"
    textColor: "{colors.bg}"
    rounded: "{rounded.sm}"
    padding: 8px
---
## Overview

Proof fixture design.

## Colors

Deep blue and orange.
""", encoding="utf-8")
    index_workspace(repo, full=True)
    return repo


def _code_bundle(repo: Path):
    from distr.core.trust.proof import proof_for_code_change

    return proof_for_code_change(
        repo, "card-code", symbol="place_order", files=["app/service.py"],
        test_command=[sys.executable, "-m", "pytest", "-q"], out_dir=repo / "proofs")


def test_three_workflow_bundles_verify_and_render(tmp_path):
    from distr.core.trust.proof import (
        proof_for_mutation,
        proof_for_ui_change,
        verify_proof_bundle,
    )
    from distr.core.trust.receipts import append_receipt, load_receipts, verify_receipt_chain

    repo = _proof_repo(tmp_path)
    code = _code_bundle(repo)
    assert Path(code["bundle_path"]).is_file()
    assert sorted(c["kind"] for c in code["claims"]) == ["file_hash", "graph_citation", "test_run"]
    code_v = verify_proof_bundle(code, root=repo)
    assert code_v["ok"] is True and code_v["verified"] == 3 and code_v["unproven"] == []
    assert "All claims verified" in code_v["completion_text"]

    ui = proof_for_ui_change(repo, "card-ui",
                             changed_text=".card { background: #0d1642; color: #f97316; }",
                             design_md_path="design/DESIGN.md", out_dir=repo / "proofs")
    ui_v = verify_proof_bundle(ui, root=repo)
    assert ui_v["ok"] is True and ui_v["total"] == 2

    append_receipt("mutation_proposed", {"tool": "email.send", "checksum": "a" * 64})
    append_receipt("mutation_confirmed", {"tool": "email.send", "checksum": "a" * 64})
    rows = load_receipts()
    assert verify_receipt_chain()["ok"] is True
    mutation = proof_for_mutation(repo, "card-mut", tool="email.send",
                                  args={"to": "a@b.c", "subject": "s", "body": "b"},
                                  mode="write", receipts=rows, out_dir=repo / "proofs")
    mut_v = verify_proof_bundle(mutation, root=repo)
    assert mut_v["ok"] is True and mut_v["total"] == 2, mut_v["completion_text"]
    decision = json.loads(json.dumps(mut_v["claims"][0]["evidence"])) if mut_v["claims"][0].get("evidence") else None
    # the policy claim is recomputable: decision is ask_user for email.send in write mode
    policy_claim = next(c for c in mutation["claims"] if c["kind"] == "policy_decision")
    assert policy_claim["evidence"]["decision"] == "ask_user"


def test_planted_false_and_tampered_claims_become_unproven(tmp_path):
    from distr.core.trust.proof import proof_for_code_change, verify_proof_bundle

    repo = _proof_repo(tmp_path)
    base = _code_bundle(repo)

    # 1. false test claim: command fails but claim says passed
    bundle = json.loads(json.dumps(base))
    claim = next(c for c in bundle["claims"] if c["kind"] == "test_run")
    claim["evidence"]["command"] = [sys.executable, "-c", "import sys; sys.exit(1)"]
    bundle["bundle_hash"] = ""
    result = verify_proof_bundle(bundle, root=repo)
    assert result["ok"] is False and claim["id"] in result["unproven"]
    assert any("exited 1" in r for r in result["claims"][-1]["reasons"])
    assert "UNPROVEN" in result["completion_text"]

    # 2. file hash claim mismatch (claim sealed over old hash, file edited)
    bundle2 = json.loads(json.dumps(base))
    fh = next(c for c in bundle2["claims"] if c["kind"] == "file_hash")
    fh["evidence"]["sha256"] = "0" * 64
    bundle2["bundle_hash"] = ""
    res2 = verify_proof_bundle(bundle2, root=repo)
    assert res2["ok"] is False and any("file hash mismatch" in r for r in res2["claims"][1]["reasons"])

    # 3. graph citation stale (edit the cited file)
    target = repo / "app" / "service.py"
    original = target.read_text(encoding="utf-8")
    target.write_text(original + "\n# edited after citation\n", encoding="utf-8")
    res3 = verify_proof_bundle(base, root=repo)
    assert res3["ok"] is False
    assert any("file content changed" in r for r in res3["claims"][0]["reasons"])
    target.write_text(original, encoding="utf-8")

    # 4. policy claim mismatch
    from distr.core.trust.proof import claim as make_claim, build_proof_bundle

    bad_policy = build_proof_bundle("card-pol", [
        make_claim("policy_decision", "policy allows rm -rf",
                   {"tool": "shell.exec", "args": {"command": "rm -rf /x"}, "mode": "yolo",
                    "interactive": True, "decision": "allow"}),
    ], root=repo, register=False)
    res4 = verify_proof_bundle(bad_policy, root=repo)
    assert res4["ok"] is False
    assert any("policy now says 'deny'" in r for r in res4["claims"][0]["reasons"])

    # 5. tampered claims after sealing → bundle hash mismatch marks every claim unproven
    tampered = json.loads(json.dumps(base))
    tampered["claims"][0]["statement"] = "changed"
    res5 = verify_proof_bundle(tampered, root=repo)
    assert res5["ok"] is False and res5["bundle_hash_ok"] is False
    assert len(res5["unproven"]) == len(tampered["claims"])

    # 6. UI gate claim invalid (off-contract colour)
    from distr.core.trust.proof import proof_for_ui_change

    bad_ui = proof_for_ui_change(repo, "card-badui",
                                 changed_text=".x { background: #123456; }",
                                 design_md_path="design/DESIGN.md",
                                 out_dir=repo / "proofs-bad") if False else None
    # building would raise because the gate rejects; build the claim manually instead
    bad_gate = build_proof_bundle("card-badui", [
        make_claim("design_gate", "gate passes",
                   {"changed_text": ".x { background: #123456; }",
                    "changed_text_sha256": "",
                    "design_md_path": str(repo / "design" / "DESIGN.md"),
                    "changed_path": "changed-ui"}),
    ], root=repo, register=False)
    res6 = verify_proof_bundle(bad_gate, root=repo)
    assert res6["ok"] is False
    assert any("off_contract_color" in r for r in res6["claims"][0]["reasons"])


def test_offline_verification_and_coverage(tmp_path):
    from distr.core.trust.proof import proof_coverage, verify_proof_bundle

    repo = _proof_repo(tmp_path)
    bundles = [
        _code_bundle(repo),
        # register two more cards
    ]
    from distr.core.trust.proof import build_proof_bundle, claim as make_claim
    from distr.core.trust.receipts import append_receipt

    append_receipt("proof_event", {"k": 1})
    from distr.core.trust.receipts import load_receipts

    rows = load_receipts()
    for card in ("card-2", "card-3"):
        bundles.append(build_proof_bundle(card, [
            make_claim("receipt", "receipt chain valid", {"receipts": rows}),
        ], root=repo, out_dir=repo / "proofs"))
    coverage = proof_coverage()
    assert coverage["cards"] >= 1 and coverage["coverage"] is not None

    # offline verification validates hashes without executing the test command
    offline = verify_proof_bundle(bundles[0], root=repo, execute=False)
    assert offline["ok"] is True
    # offline still catches hash/receipt tampering
    tampered_receipt = json.loads(json.dumps(bundles[1]))
    tampered_receipt["claims"][0]["evidence"]["receipts"][0]["payload"]["k"] = 99
    tampered_receipt["bundle_hash"] = ""
    assert verify_proof_bundle(tampered_receipt, root=repo, execute=False)["ok"] is False

    # corrupting a stored bundle drops coverage (optimistic offline check)
    path = Path(bundles[0]["bundle_path"])
    saved = path.read_text(encoding="utf-8")
    data = json.loads(saved)
    data["claims"][1]["evidence"]["sha256"] = "0" * 64
    data["bundle_hash"] = ""
    path.write_text(json.dumps(data), encoding="utf-8")
    dropped = proof_coverage()
    assert dropped["cards"] == 3 and dropped["verified"] <= 2
    path.write_text(saved, encoding="utf-8")
    restored = proof_coverage()
    assert restored["verified"] == 3 and restored["coverage"] == 1.0


def test_cli_proof_verify_and_coverage(tmp_path):
    from distr.core.cli import run

    repo = _proof_repo(tmp_path)
    bundle = _code_bundle(repo)
    payload, code = run(["proof", "verify", "--file", bundle["bundle_path"], "--root", str(repo), "--json"])
    assert code == 0 and payload["ok"] is True and "completion_text" in payload
    payload, code = run(["proof", "verify", "--file", bundle["bundle_path"], "--root", str(repo),
                         "--offline", "--json"])
    assert code == 0 and payload["ok"] is True
    tampered_path = tmp_path / "tampered.proof.json"
    data = json.loads(Path(bundle["bundle_path"]).read_text(encoding="utf-8"))
    data["claims"][0]["statement"] = "changed"
    tampered_path.write_text(json.dumps(data), encoding="utf-8")
    payload, code = run(["proof", "verify", "--file", str(tampered_path), "--root", str(repo), "--json"])
    assert code == 1 and payload["ok"] is False and payload["unproven"]
    payload, code = run(["proof", "coverage", "--json"])
    assert code == 0 and "coverage" in payload
