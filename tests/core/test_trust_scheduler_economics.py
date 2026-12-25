"""Trust Kernel Phase 5: scheduler leases, budget, outcome routing, repair and evals."""

from __future__ import annotations

import subprocess
from pathlib import Path

from distr.core.trust.budget import (
    budget_status,
    can_afford,
    commit_budget,
    release_budget,
    reserve_budget,
)
from distr.core.trust.evals import run_continuous_evals, shadow_replay
from distr.core.trust.learning import choose_tier_from_outcomes
from distr.core.trust.repair import prepare_repair_retry
from distr.core.workflow.work_item import compile_work_item


def test_budget_reserve_commit_release_and_exhaustion_blocks_claim():
    from distr.core.workflow.chunk_scheduler import claim_next_chunk

    item = compile_work_item(goal="Budgeted work", project_id=9)
    item["budget"] = {"max_cost_usd": 0.5}
    assert can_afford(item, 0.4) is True
    reservation = reserve_budget(item, 0.3, reason="chunk")
    assert reservation["reserved"] is True
    assert budget_status(item)["remaining_usd"] == 0.2
    assert can_afford(item, 0.4) is False
    release_budget(item, 0.3)
    assert budget_status(item)["remaining_usd"] == 0.5
    commit_budget(item, 0.5, reason="worker", source="test")
    status = budget_status(item)
    assert status["exhausted"] is True and status["spent_usd"] == 0.5
    assert can_afford(item, 0.0) is False
    assert claim_next_chunk(item) is None
    assert item["state"] == "blocked" and item["blocked_reason"] == "budget_exhausted"


def test_chunk_claim_sets_lease_and_expired_lease_requeues_or_dead_letters(monkeypatch):
    from distr.core.workflow.chunk_scheduler import claim_next_chunk, expire_stale_leases

    monkeypatch.setenv("DECISIONS_TELEMETRY_DIR", str(Path("/tmp") / "decisions-trust-eval-telemetry"))
    item = compile_work_item(goal="Lease work", project_id=9)
    chunk = claim_next_chunk(item, worker_id="worker-a")
    assert chunk["lease_id"].startswith("lease-")
    assert chunk["attempts"] == 1 and chunk["lease_expires_at"]

    chunk["lease_expires_at"] = "2000-01-01T00:00:00Z"
    expired = expire_stale_leases(item, now="2026-01-01T00:00:00Z", max_attempts=3)
    assert expired and expired[0]["action"] == "requeued"
    assert chunk["status"] == "pending" and "lease_id" not in chunk
    assert item["state"] == "running"

    chunk.update({"status": "running", "attempts": 3, "lease_id": "lease-old",
                  "lease_expires_at": "2000-01-01T00:00:00Z"})
    dead = expire_stale_leases(item, now="2026-01-01T00:00:00Z", max_attempts=3)
    assert dead and dead[0]["action"] == "dead_letter"
    assert chunk["status"] == "failed" and chunk.get("dead_letter") is True
    assert item["state"] == "blocked" and item["dead_letter"]


def test_outcome_routing_promotes_tier_from_measured_history(tmp_path, monkeypatch):
    from distr.core.workflow.queue_metrics import record_event
    from distr.core.workflow.chunk_routing import chunk_route_assessment

    monkeypatch.setenv("DECISIONS_TELEMETRY_DIR", str(tmp_path / "telemetry"))
    monkeypatch.setattr("distr.core.settings.load_settings_from_db", lambda: {
        "outcome_routing_enabled": True,
        "project_cli_low_backend": "pi", "project_cli_low_model": "tiny", "project_cli_low_model_provider": "ollama",
        "project_cli_medium_backend": "cursor", "project_cli_medium_model": "mid", "project_cli_medium_model_provider": "openrouter",
        "project_cli_high_backend": "codex", "project_cli_high_model": "strong", "project_cli_high_model_provider": "openai",
    })
    for _ in range(4):
        record_event("chunk_completed", passed=False, tier="medium", model="mid", project_id=9)
    for _ in range(4):
        record_event("chunk_completed", passed=True, tier="high", model="strong", project_id=9)
    decision = choose_tier_from_outcomes("medium", project_id=9, complexity="standard", risk="low")
    assert decision["overridden"] is True and decision["tier"] == "high"
    assert "outcome promotion" in decision["reason"]

    item = compile_work_item(goal="Ship report", project_id=9)
    chunk = item["chunks"][0]
    chunk.update({"complexity": "standard", "risk": "low"})
    settings = {
        "outcome_routing_enabled": True,
        "project_cli_low_backend": "pi", "project_cli_low_model": "tiny", "project_cli_low_model_provider": "ollama",
        "project_cli_medium_backend": "cursor", "project_cli_medium_model": "mid", "project_cli_medium_model_provider": "openrouter",
        "project_cli_high_backend": "codex", "project_cli_high_model": "strong", "project_cli_high_model_provider": "openai",
    }
    assessment = chunk_route_assessment(item, chunk, settings=settings)
    assert assessment["complexity"] == "high"
    assert assessment["decision_engine"] == "chunk_outcome"
    assert assessment["outcome_routing"]["overridden"] is True


def test_outcome_routing_without_telemetry_keeps_deterministic_default(monkeypatch):
    from distr.core.workflow.chunk_routing import chunk_route_assessment

    monkeypatch.setattr("distr.core.settings.load_settings_from_db", lambda: {
        "outcome_routing_enabled": True,
        "project_cli_low_backend": "pi", "project_cli_low_model": "tiny", "project_cli_low_model_provider": "ollama",
        "project_cli_medium_backend": "cursor", "project_cli_medium_model": "mid", "project_cli_medium_model_provider": "openrouter",
        "project_cli_high_backend": "codex", "project_cli_high_model": "strong", "project_cli_high_model_provider": "openai",
    })
    item = compile_work_item(goal="Ship report", project_id=9)
    chunk = item["chunks"][0]
    chunk.update({"complexity": "standard", "risk": "low"})
    assessment = chunk_route_assessment(item, chunk, settings=monkeypatch_dummy_settings())
    assert assessment["decision_engine"] == "chunk_complexity"
    assert assessment["complexity"] == "medium"


def monkeypatch_dummy_settings():
    return {
        "project_cli_low_backend": "pi", "project_cli_low_model": "tiny", "project_cli_low_model_provider": "ollama",
        "project_cli_medium_backend": "cursor", "project_cli_medium_model": "mid", "project_cli_medium_model_provider": "openrouter",
        "project_cli_high_backend": "codex", "project_cli_high_model": "strong", "project_cli_high_model_provider": "openai",
    }


def test_bounded_repair_requeues_then_escalates_blocker():
    item = compile_work_item(
        goal="Fix report",
        tasks=[{"title": "Fix report", "allowed_paths": ["src/report.py"], "checks": ["tests pass"]}],
        project_id=9,
    )
    chunk = item["chunks"][0]
    chunk.update({"status": "failed", "result": {"passed": False, "error": "pytest failed"}})
    first = prepare_repair_retry(item, chunk, defects=["pytest -q tests/report.py failed", "outside path"], max_attempts=2)
    assert first["queued"] is True and first["attempt"] == 1
    assert chunk["status"] == "pending" and item["state"] == "running"
    assert "Repair attempt 1" in first["prompt"] and "src/report.py" in first["prompt"]
    assert "pytest -q tests/report.py failed" in first["prompt"]

    chunk["status"] = "failed"
    second = prepare_repair_retry(item, chunk, defects=["still failing"], max_attempts=2)
    assert second["queued"] is True and second["attempt"] == 2
    chunk["status"] = "failed"
    third = prepare_repair_retry(item, chunk, defects=["still failing"], max_attempts=2)
    assert third["queued"] is False and third["escalated"] is True
    assert third["blocker"]["reason"] == "repair_attempts_exhausted"
    assert item["state"] == "blocked" and item["blocker"]["attempts"] == 2
    assert chunk["escalated"] is True


def test_candidate_tournament_respects_work_item_budget(tmp_path, monkeypatch):
    from distr.core.workflow.chunk_candidates import run_speculative_candidates

    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (("init", "-q"), ("config", "user.email", "t@e.c"), ("config", "user.name", "T")):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    (repo / "a.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True, capture_output=True)
    monkeypatch.setenv("DECISIONS_WORKTREES_DIR", str(tmp_path / "worktrees"))
    item = compile_work_item(goal="Rotate secrets and deploy", depth="deep", risk="high", project_id=9)
    item["budget"] = {"max_cost_usd": 0.25}
    chunk = item["chunks"][0]
    chunk["allowed_paths"] = ["a.txt"]
    calls = []

    def executor(attempt, worktree_path, assessment):
        calls.append(attempt["candidate_index"])
        (Path(worktree_path) / "a.txt").write_text("candidate\n", encoding="utf-8")
        return {"passed": True, "summary": "ok", "verification": {"status": "passed", "checks": [{"check": "pytest -q", "status": "passed"}]}}

    result = run_speculative_candidates(
        item, chunk, chat_id=3, project_folder=str(repo), executor=executor,
        count=3, enabled=True, candidate_cost_usd=0.2, max_cost_usd=10.0,
    )
    assert result["stopped_by_cost"] is True
    assert calls == [0]
    assert item["spent_usd"] == 0.2
    assert budget_status(item)["remaining_usd"] == 0.05


def test_continuous_evals_and_shadow_replay():
    report = run_continuous_evals(project_id=9)
    assert report["ok"] is True and report["false_passes"] == 0
    assert report["false_pass_rate"] == 0.0
    names = {case["name"] for case in report["faults"]}
    assert {"budget_exhausted", "stale_lease_requeued", "stale_lease_dead_letter",
            "bounded_repair_escalation", "shadow_replay_scope"} <= names

    read_only = {
        "id": "wi-ro", "read_only": True,
        "trust_contract": {"id": "tc-ro", "read_only": True, "allowed_write_paths": []},
        "chunks": [{"id": "c", "checks": ["tests pass"]}],
    }
    replay = shadow_replay(read_only, ["src/app.py"])
    assert replay["ok"] is False and replay["would_allow"] is False
