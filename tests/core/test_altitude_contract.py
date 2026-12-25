"""Altitude/depth contract normalisation (Phase 1)."""

from __future__ import annotations

from distr.core.workflow.altitude import normalize_request, normalize_work_item
from distr.core.workflow.work_item import compile_work_item


def test_contract_fields_are_extracted_from_goal_and_tasks():
    item = compile_work_item(
        goal=(
            "Update `distr/gui/web/static/development/threads/sticky-info.js` and "
            "`distr/gui/web/static/development/threads/styles.css` to show work items.\n"
            "- [ ] altitude badge visible\n"
            "- [ ] no console errors\n"
            "Do not change the backend API.\n"
            "Must preserve the existing overview card.\n"
            "Run `pytest -q tests/core/test_work_item_contract.py`."
        ),
        project_id=9,
    )
    assert item["schema"] == 2
    assert item["altitude"] == "plan"
    assert item["depth"] in {"bounded", "deep"}
    assert item["acceptance"] == ["altitude badge visible", "no console errors"]
    assert item["non_goals"] == ["change the backend API"]
    assert any("preserve the existing overview card" in c for c in item["constraints"])
    assert "run" not in item["test_commands"]
    assert item["test_commands"] == ["pytest -q tests/core/test_work_item_contract.py"]
    assert len(item["affected_surfaces"]) == 2
    assert item["response_policy"] == "ack_then_final"
    assert item["readiness"]["evaluated"] is False
    assert all(chunk["depth"] == item["depth"] for chunk in item["chunks"])
    assert all(chunk["non_goals"] == item["non_goals"] for chunk in item["chunks"])


def test_vague_outcome_is_outcome_altitude_and_deep_when_questions_exist():
    fields = normalize_request("Make onboarding better for new users.")
    assert fields["altitude"] in {"outcome", "plan"}
    assert fields["depth"] in {"bounded", "deep"}
    assert normalize_request("make it better", actionable=False)["response_policy"] == "answer_now"


def test_over_prescriptive_execution_stays_execution():
    item = compile_work_item(
        goal="Update `distr/gui/web/static/development/threads/styles.css` line 3945 to add a badge.",
        complexity="light",
        risk="low",
    )
    assert item["altitude"] == "execution"
    assert item["depth"] == "surface"
    assert item["affected_surfaces"] == ["distr/gui/web/static/development/threads/styles.css"]


def test_high_risk_multi_task_is_plan_and_deep():
    item = compile_work_item(
        goal="Rotate production API secrets and deploy the credentials update",
        tasks=[
            {"title": "Rotate the secret", "checks": ["new secret active"]},
            {"title": "Deploy the credentials", "checks": ["service restarted"]},
        ],
    )
    assert item["altitude"] == "plan"
    assert item["depth"] == "deep"
    assert item["risk"] == "high"
    assert item["response_policy"] == "ack_then_final"


def test_normalize_legacy_work_item_adds_schema_2_defaults():
    legacy = {
        "schema": 1,
        "id": "wi-legacy",
        "goal": "Fix the settings footer.",
        "acceptance": ["footer aligned"],
        "complexity": "light",
        "risk": "low",
        "state": "queued",
        "chunks": [{"id": "chunk-1", "title": "Fix the settings footer.", "status": "pending"}],
    }
    normalized = normalize_work_item(legacy)
    assert normalized["schema"] == 2
    assert normalized["id"] == "wi-legacy"
    assert normalized["altitude"] in {"outcome", "execution"}
    assert normalized["depth"] == "surface"
    assert "non_goals" in normalized and "open_questions" in normalized
    assert normalized["chunks"][0]["depth"] == normalized["depth"]
    assert normalized["chunks"][0]["depth_checklist"]
    # Legacy input itself is not mutated.
    assert legacy["schema"] == 1 and "altitude" not in legacy


def test_work_item_compile_accepts_explicit_override_fields():
    item = compile_work_item(
        goal="Ship the report fix",
        altitude="plan",
        depth="deep",
        non_goals=["redesign the report UI"],
        invariants=["report totals remain deterministic"],
        affected_surfaces=["distr/core/report.py"],
        test_commands=["pytest -q tests/report.py"],
        open_questions=[],
        source_turn_id=42,
        parent_turn_id=41,
    )
    assert item["altitude"] == "plan"
    assert item["depth"] == "deep"
    assert item["non_goals"] == ["redesign the report UI"]
    assert item["invariants"] == ["report totals remain deterministic"]
    assert item["source_turn_id"] == 42 and item["parent_turn_id"] == 41
