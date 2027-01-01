"""Hermetic tests for Wave 1-3 upgrades:
- Wave 1: 20KB compaction-survival gate, leaked-dev-file gate, superpowers v7.1.0 sync
- Wave 2: Curated reference skills registered and under compaction limit
- Wave 3: Adversarial refuter in decisions-harness-audit, Laya System-1 router backend,
  and VNX-style cross-model exact-commit review claim checker
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from distr.core.skills.doctor import MAX_SKILL_MD_BYTES, catalog_doctor, check_skill_contract
from distr.core.skills.router import register_laya_scorer, route_skills, router_engine
from distr.core.trust.proof import build_proof_bundle, claim, verify_proof_bundle


def test_doctor_flags_oversized_skill_md_and_leaked_dev_files(tmp_path: Path) -> None:
    sdir = tmp_path / "bloated-skill"
    sdir.mkdir()
    (sdir / "SKILL.md").write_text("---\nname: bloated-skill\ndescription: Use when testing.\n---\n" + ("x" * (MAX_SKILL_MD_BYTES + 10)), encoding="utf-8")
    (sdir / "CREATION-LOG.md").write_text("internal log", encoding="utf-8")
    (sdir / "test-pressure-1.md").write_text("pressure scenario", encoding="utf-8")

    findings = check_skill_contract(sdir, skill_id="bloated-skill", allowed_tools=[], known_tools=set(), own=False)
    checks = {f["check"] for f in findings}
    assert "skill-md-compaction-limit" in checks
    assert "leaked-dev-files" in checks
    assert all(f["severity"] == "error" for f in findings if f["check"] in {"skill-md-compaction-limit", "leaked-dev-files"})


def test_catalog_doctor_passes_with_zero_errors_and_superpowers_sdd_present() -> None:
    res = catalog_doctor()
    assert res["passed"] is True, f"doctor errors: {[f for f in res['findings'] if f['severity'] == 'error']}"
    assert res["errors"] == 0
    root = Path(__file__).resolve().parents[2]
    assert (root / "skills" / "subagent-driven-development" / "SKILL.md").is_file()
    assert (root / "skills" / "diagnosing-superpowers" / "SKILL.md").is_file()
    assert not (root / "skills" / "systematic-debugging" / "CREATION-LOG.md").exists()
    assert not (root / "skills" / "systematic-debugging" / "test-pressure-1.md").exists()


def test_laya_router_backend_and_fallback(monkeypatch) -> None:
    assert router_engine("laya") == "laya"
    # With injected System-1 scorer, laya promotes the chosen candidate with why='laya_system1'
    def fake_laya(query, candidates, limit):
        picked = list(reversed(candidates))[:limit]
        return [{"id": c.id, "score": 0.99 - idx * 0.01} for idx, c in enumerate(picked)]

    register_laya_scorer(fake_laya)
    try:
        hits = route_skills("systematic debugging test driven development", limit=2, engine="laya")
        assert hits
        assert hits[0].why == "laya_system1"
    finally:
        register_laya_scorer(None)

    # With kill switch active, falls back cleanly to keyword without crashing
    monkeypatch.setenv("DECISIONS_LAYA_ROUTER", "0")
    fallback_hits = route_skills("systematic debugging", limit=2, engine="laya")
    assert fallback_hits
    assert fallback_hits[0].why != "laya_system1"


def test_cross_model_review_claim_checker_offline_and_git_commit(tmp_path: Path) -> None:
    # Self-review must fail
    bad_self = claim(
        "cross_model_review",
        "reviewed by same model",
        {"commit_sha": "abc1234", "author_model": "claude-sonnet", "reviewer_model": "claude-sonnet", "verdict": "approve"},
    )
    b1 = build_proof_bundle("card-self", [bad_self], root=tmp_path, register=False)
    v1 = verify_proof_bundle(b1, execute=False)
    assert v1["ok"] is False
    assert v1["verified"] == 0
    assert any("self-review forbidden" in r for r in v1["claims"][0]["reasons"])

    # High-risk with only 1 reviewer must fail
    bad_hr = claim(
        "cross_model_review",
        "high-risk single reviewer",
        {"commit_sha": "abc1234", "author_model": "claude-sonnet", "reviewer_model": "gpt-5-codex", "verdict": "approve", "high_risk": True},
    )
    b2 = build_proof_bundle("card-hr", [bad_hr], root=tmp_path, register=False)
    v2 = verify_proof_bundle(b2, execute=False)
    assert v2["ok"] is False
    assert v2["verified"] == 0

    # Real git commit with distinct cross-model reviewers passes execute=True
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=tmp_path, check=True)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()

    good = claim(
        "cross_model_review",
        "two distinct models approved exact commit",
        {
            "commit_sha": sha,
            "author_model": "claude-sonnet",
            "high_risk": True,
            "reviews": [
                {"reviewer_model": "gpt-5-codex", "verdict": "approve"},
                {"reviewer_model": "deepseek-r1", "verdict": "approve"},
            ],
        },
    )
    b3 = build_proof_bundle("card-ok", [good], root=tmp_path, register=False)
    v3 = verify_proof_bundle(b3, execute=True)
    assert v3["ok"] is True, v3
    assert v3["verified"] == 1


def test_harness_audit_skill_has_adversarial_refuter_and_verification() -> None:
    root = Path(__file__).resolve().parents[2]
    text = (root / "skills" / "decisions-harness-audit" / "SKILL.md").read_text(encoding="utf-8")
    assert "Adversarial refuter pass" in text
    assert "## Red Flags" in text
    assert "## Verification" in text


def test_skill_first_lookup_wired_into_workflows_swarms_and_fleet(tmp_path: Path, monkeypatch) -> None:
    from types import SimpleNamespace
    from distr.core.agent.skill_awareness import format_skill_first_guidance, resolve_skill_ids_for_task
    from distr.core.agent_groups import system_prompt
    from distr.core.fleet.orchestrator import run_fleet
    from distr.core.workflow.skill_provision import provision_workflow_skills

    # 1. Unified helper resolves relevant skills
    matched = resolve_skill_ids_for_task("owasp top 10 api security testing pentest", limit=3)
    assert matched, "expected matched security skills"

    # 2. Workflows dynamically provision task-matched skills into project harness folder
    wf = SimpleNamespace(id=99, name="SQLite FTS5 migration", description="database engineer migrations", pre_chain="[]")
    pushed = provision_workflow_skills(
        workflow=wf,
        project_folder=str(tmp_path),
        backend_id="codex",
        chain_type="pre_chain",
        task_text="database-engineer SQLite migrations FTS5",
    )
    assert "database-engineer" in pushed

    # 3. Agent groups / swarms inject matched skills into system prompt
    agent = SimpleNamespace(id=1, name="Alice", role="Backend engineer")
    prompt = system_prompt(
        agent, [agent], orchestrator=1, kind="group", chat_id=1, title="Dev",
        task_text="run systematic debugging and owasp top 10 security testing",
    )
    assert "Matched" in prompt or "Linked Skills" in prompt or "SKILL.md" in prompt

    # 4. Fleet dry_run attaches resolved skills to prepared cards
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=tmp_path, check=True)
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=tmp_path, check=True)
    fleet_plan = run_fleet(
        tmp_path,
        [{"card_id": "c1", "title": "OWASP security audit", "description": "owasp top 10 testing on api", "files": ["app.py"]}],
        dry_run=True,
    )
    assert fleet_plan["prepared"]
    assert fleet_plan["prepared"][0]["skills"], "fleet card should carry auto-resolved skills"

    # 5. Kill switch cleanly disables auto skill lookup
    monkeypatch.setenv("DECISIONS_AUTO_SKILL_LOOKUP", "0")
    assert resolve_skill_ids_for_task("owasp top 10 testing") == []
    assert format_skill_first_guidance("owasp top 10 testing") == ""
