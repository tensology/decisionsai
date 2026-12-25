"""Per-chunk capability-aware routing."""

from __future__ import annotations

import json

from distr.core.workflow.chunk_routing import chunk_route_assessment, route_tier_for_chunk
from distr.core.workflow.chunk_scheduler import chunk_prompt, load_work_item
from distr.core.workflow.work_item import compile_work_item


def _settings():
    return {
        "project_cli_low_backend": "pi",
        "project_cli_low_model": "tiny-local",
        "project_cli_low_model_provider": "ollama",
        "project_cli_medium_backend": "cursor",
        "project_cli_medium_model": "mid-model",
        "project_cli_medium_model_provider": "openrouter",
        "project_cli_high_backend": "codex",
        "project_cli_high_model": "strong-model",
        "project_cli_high_model_provider": "openai",
    }


def test_route_tier_maps_chunk_complexity_and_risk():
    item = compile_work_item(goal="Anything", tasks=[{"title": "A", "checks": []}, {"title": "B", "checks": []}])
    light, standard = item["chunks"]
    light["complexity"] = "light"
    standard["complexity"] = "standard"
    assert route_tier_for_chunk(item, light) == "low"
    assert route_tier_for_chunk(item, standard) == "medium"
    standard["complexity"] = "critical"
    assert route_tier_for_chunk(item, standard) == "high"
    light["complexity"] = "standard"
    light["risk"] = "high"
    assert route_tier_for_chunk(item, light) == "high"


def test_chunk_assessment_selects_distinct_configured_routes():
    item = compile_work_item(goal="Ship report", tasks=[{"title": "Locate", "checks": []}, {"title": "Harden", "checks": []}], project_id=9)
    low, high = item["chunks"]
    low.update({"complexity": "light", "risk": "low"})
    high.update({"complexity": "critical", "risk": "high"})

    low_assessment = chunk_route_assessment(item, low, settings=_settings())
    high_assessment = chunk_route_assessment(item, high, settings=_settings())

    assert low_assessment["complexity"] == "low"
    assert low_assessment["route"]["backend"] == "pi"
    assert low_assessment["route"]["model"] == "tiny-local"
    assert low_assessment["route"]["model_provider"] == "ollama"
    assert low_assessment["decision_engine"] == "chunk_complexity"

    assert high_assessment["complexity"] == "high"
    assert high_assessment["route"]["backend"] == "codex"
    assert high_assessment["route"]["model"] == "strong-model"
    assert high_assessment["route"]["model_provider"] == "openai"
    assert high_assessment["adaptive_model_routing"] is True


def test_start_next_followup_passes_chunk_route_and_records_selection(monkeypatch):
    from distr.core.workflow.development_control import enqueue_command
    from distr.core.workflow.development_threads import ensure_development_thread
    from distr.core.workflow.queued_submissions import start_next_followup

    monkeypatch.setattr("distr.core.settings.load_settings_from_db", _settings)
    tid = int(ensure_development_thread(title="Routed thread", project_id=None, source_type="orchestrator"))
    item = compile_work_item(goal="Fix the footer", project_id=9, thread_id=tid)
    chunk = item["chunks"][0]
    chunk.update({"complexity": "light", "risk": "low"})
    command = enqueue_command(
        tid, chunk_prompt(item, chunk), source="orchestrator", command_type="followup",
        metadata={"work_item": item, "work_item_chunk_id": chunk["id"]},
    )
    captured = {}

    def fake_dispatch(chat_id, content, **kwargs):
        captured.update(kwargs)
        return {
            "turn_id": 55, "job_id": "j1",
            "route_receipt": {
                "selected": {"backend": "pi", "provider": "ollama", "model": "tiny-local"},
                "decision_engine": "chunk_complexity", "decision_reason": "low tier",
            },
        }

    monkeypatch.setattr("distr.core.workflow.development_harness.dispatch_development_prompt", fake_dispatch)
    start_next_followup(tid, int(command["id"]), command["modified_at"])

    assessment = captured["routing_assessment"]
    assert assessment["complexity"] == "low"
    assert assessment["route"]["backend"] == "pi" and assessment["route"]["model"] == "tiny-local"
    saved = load_work_item(int(command["id"]))
    route = saved["chunks"][0]["route"]
    assert route["tier"] == "low"
    assert route["selected"]["model"] == "tiny-local"


def test_workflow_followup_carries_chunk_routing_assessment(monkeypatch):
    from distr.core.db import get_session
    from distr.core.db.workflow import AutoWorkflow
    from distr.core.workflow.development_control import enqueue_command
    from distr.core.workflow.development_threads import ensure_development_thread
    from distr.core.workflow.queued_submissions import start_next_followup

    monkeypatch.setattr("distr.core.settings.load_settings_from_db", _settings)
    monkeypatch.setattr(
        "distr.core.workflow.relaunch_guard.relaunch_decision",
        lambda *a, **k: {"allow": True, "inherit": {}, "previous_run_id": None, "notice": ""},
    )
    with get_session() as db:
        wf = AutoWorkflow(name="Routed workflow", workflow_type="project_cli", status="active")
        db.add(wf)
        db.commit()
        workflow_id = int(wf.id)
    tid = int(ensure_development_thread(workflow_id=workflow_id, title="Routed workflow thread",
                                       project_id=None, source_type="orchestrator"))
    item = compile_work_item(goal="Harden the report query", project_id=9, thread_id=tid)
    chunk = item["chunks"][0]
    chunk.update({"complexity": "critical", "risk": "high"})
    command = enqueue_command(
        tid, chunk_prompt(item, chunk), source="orchestrator", command_type="followup",
        metadata={"work_item": item, "work_item_chunk_id": chunk["id"]},
    )
    dispatched = []
    monkeypatch.setattr(
        "distr.core.workflow.work_dispatch.dispatch_work_item",
        lambda **kwargs: dispatched.append(kwargs) or {"run_id": 88, "turn_id": 99, "status": "started"},
    )

    start_next_followup(tid, int(command["id"]), command["modified_at"])

    assessment = dispatched[0]["run_metadata"]["routing_assessment"]
    assert assessment["complexity"] == "high"
    assert assessment["route"]["backend"] == "codex" and assessment["route"]["model"] == "strong-model"
