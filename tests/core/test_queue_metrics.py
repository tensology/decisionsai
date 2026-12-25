"""Queue/chunk telemetry snapshot and a simultaneous-request burst test."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor


def test_snapshot_aggregates_queue_chunk_and_interrupt_metrics(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_TELEMETRY_DIR", str(tmp_path / "telemetry"))
    from distr.core.workflow.queue_metrics import record_event, snapshot

    for wait in (1.0, 3.0, 10.0, 20.0):
        record_event("queue_started", command_id=1, wait_seconds=wait, parallel=False)
    chunks = [
        {"passed": True, "duration_seconds": 2.0, "complexity": "light", "tier": "low", "model": "tiny"},
        {"passed": True, "duration_seconds": 4.0, "complexity": "standard", "tier": "medium", "model": "mid"},
        {"passed": False, "duration_seconds": 8.0, "complexity": "critical", "tier": "high", "model": "strong"},
        {"passed": True, "duration_seconds": 6.0, "complexity": "critical", "tier": "high", "model": "strong"},
    ]
    for row in chunks:
        record_event("chunk_completed", chunk_id="c", **row)
    record_event("chunk_first_verified", seconds=5.0, chunk_id="c")
    record_event("chunk_first_verified", seconds=15.0, chunk_id="c2")
    record_event("work_item_done", work_item_id="wi-1", chunks=2)
    record_event("work_item_done", work_item_id="wi-2", chunks=2)
    record_event("work_item_blocked", work_item_id="wi-3")
    for _ in range(3):
        record_event("human_interrupt", tool="files", action="overwrite")
    record_event("cost", cost_usd=0.25)
    record_event("cost", cost_usd=0.25)

    snap = snapshot()
    assert snap["queue_wait_seconds"]["count"] == 4
    assert snap["queue_wait_seconds"]["p50"] == 6.5
    assert snap["queue_wait_seconds"]["p95"] == 18.5
    assert snap["chunks"]["total"] == 4 and snap["chunks"]["passed"] == 3
    assert snap["chunks"]["success_rate"] == 0.75
    assert snap["chunks"]["by_complexity"]["light"] == {"count": 1, "success_rate": 1.0, "avg_duration_seconds": 2.0}
    assert snap["chunks"]["by_tier"]["high"]["count"] == 2
    assert snap["chunks"]["by_model"]["strong"]["success_rate"] == 0.5
    assert snap["time_to_first_verified_chunk_seconds"]["count"] == 2
    assert snap["time_to_first_verified_chunk_seconds"]["p50"] == 10.0
    assert snap["work_items"]["done"] == 2
    assert snap["work_items"]["blocked"] == 1
    assert snap["human_interrupts"]["total"] == 3
    assert snap["human_interrupts"]["per_work_item"] == 1.5
    assert snap["cost"]["total_usd"] == 0.5
    assert snap["cost"]["per_verified_change_usd"] == 0.25
    assert snap["turns"]["received"] == 0
    assert snap["work_items"]["first_pass"]["count"] == 0


def test_chunk_lifecycle_emits_telemetry(tmp_path, monkeypatch):
    import distr.core.workspace_memory.paths as wm_paths
    from distr.core.workflow.chunk_scheduler import (
        claim_next_chunk,
        evaluate_merge_gate,
        record_chunk_result,
    )
    from distr.core.workflow.queue_metrics import snapshot
    from distr.core.workflow.work_item import compile_work_item

    monkeypatch.setattr(wm_paths, "WORKSPACES_ROOT", tmp_path / "workspaces")
    monkeypatch.setenv("DECISIONS_TELEMETRY_DIR", str(tmp_path / "telemetry"))
    item = compile_work_item(goal="Fix the footer", project_id=9)
    chunk = claim_next_chunk(item, worker_id="test")
    record_chunk_result(item, chunk["id"], passed=True, summary="done")
    gate = evaluate_merge_gate(item)
    assert gate["ok"] is True

    snap = snapshot()
    assert snap["chunks"]["total"] == 1 and snap["chunks"]["passed"] == 1
    assert snap["chunks"]["duration_seconds"]["count"] == 1
    assert snap["time_to_first_verified_chunk_seconds"]["count"] == 1
    assert snap["work_items"]["done"] == 1
    assert snap["work_items"]["first_pass"]["first_pass_rate"] == 1.0


def test_first_pass_metrics_segment_and_record_rework(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_TELEMETRY_DIR", str(tmp_path / "telemetry"))
    from distr.core.workflow.chunk_scheduler import (
        claim_next_chunk,
        evaluate_merge_gate,
        record_chunk_result,
    )
    from distr.core.workflow.queue_metrics import record_event, snapshot
    from distr.core.workflow.work_item import compile_work_item

    clean = compile_work_item(goal="Fix the footer", project_id=9)
    clean["altitude"] = "outcome"
    clean["depth"] = "surface"
    chunk = claim_next_chunk(clean)
    record_chunk_result(clean, chunk["id"], passed=True, summary="done")
    assert evaluate_merge_gate(clean)["ok"] is True

    rework = compile_work_item(goal="Fix the header", project_id=9)
    rework["altitude"] = "plan"
    rework["depth"] = "deep"
    chunk = claim_next_chunk(rework)
    record_chunk_result(rework, chunk["id"], passed=False, error="test failed")
    record_chunk_result(rework, chunk["id"], passed=True, summary="retry passed")
    assert evaluate_merge_gate(rework)["ok"] is True

    record_event("clarification_asked", surface="voice")
    record_event("clarification_answered", surface="voice")
    record_event("readiness_evaluated", decision="clarify")
    record_event("readiness_evaluated", decision="dispatch", override=True)
    record_event("recon_completed", hit=True, affected_files=3)
    record_event("recon_completed", hit=False, affected_files=1)
    record_event("review_completed", passed=False, defects=2)
    record_event("review_completed", passed=True, defects=0)
    record_event("candidate_evaluated", passed=True, selected=True, cost_usd=0.1)
    record_event("candidate_evaluated", passed=False, selected=False, cost_usd=0.2)
    record_event("turn_received")
    record_event("turn_ack_sent", seconds=0.5)
    record_event("turn_response_ready", seconds=2.5)
    record_event("turn_speech_cued")
    record_event("turn_speech_started", seconds=3.0)
    record_event("turn_speech_interrupted")
    record_event("turn_speech_resumed")
    record_event("turn_completed")
    record_event("tts_overlap_detected")
    record_event("response_lost")

    snap = snapshot()
    metrics = snap["work_items"]
    assert metrics["done"] == 2
    assert metrics["first_pass"] == {
        "count": 2, "first_pass": 1, "first_pass_rate": 0.5, "rework_rate": 0.5,
    }
    assert metrics["by_altitude"]["outcome"]["first_pass_rate"] == 1.0
    assert metrics["by_depth"]["deep"]["first_pass_rate"] == 0.0
    assert snap["clarifications"] == {"asked": 1, "answered": 1}
    assert snap["readiness"]["evaluated"] == 2
    assert snap["readiness"]["decisions"] == {"clarify": 1, "dispatch": 1}
    assert snap["readiness"]["overridden"] == 1
    assert snap["recon"]["completed"] == 2
    assert snap["recon"]["hit_rate"] == 0.5
    assert snap["recon"]["avg_files"] == 2.0
    assert snap["review"]["completed"] == 2
    assert snap["review"]["pass_rate"] == 0.5
    assert snap["review"]["defects_found"] == 2
    assert snap["candidates"]["evaluated"] == 2
    assert snap["candidates"]["selected"] == 1
    assert snap["candidates"]["cost_usd"] == 0.3
    assert snap["turns"]["received"] == 1
    assert snap["turns"]["completed"] == 1
    assert snap["turns"]["speech_cued"] == 1
    assert snap["turns"]["speech_interrupted"] == 1
    assert snap["turns"]["speech_resumed"] == 1
    assert snap["turns"]["overlaps"] == 1
    assert snap["turns"]["responses_lost"] == 1
    assert snap["turns"]["time_to_ack_seconds"]["p50"] == 0.5
    assert snap["turns"]["time_to_response_seconds"]["p50"] == 2.5
    assert snap["turns"]["time_to_speech_seconds"]["p50"] == 3.0


def test_simultaneous_enqueues_all_land_once_in_order():
    from distr.core.workflow.development_control import enqueue_command, list_commands
    from distr.core.workflow.development_threads import ensure_development_thread

    tid = int(ensure_development_thread(title="Burst queue", project_id=None, source_type="orchestrator"))

    def submit(index: int):
        return enqueue_command(tid, f"Burst request {index}", source="orchestrator", command_type="followup")

    with ThreadPoolExecutor(max_workers=8) as pool:
        commands = list(pool.map(submit, range(8)))

    listed = list_commands(tid, include_terminal=True)
    queued = [row for row in listed if row["status"] == "queued"]
    assert len(queued) == 8
    assert len({row["content"] for row in queued}) == 8
    assert len({row["position"] for row in queued}) == 8
    assert {row["id"] for row in commands} == {row["id"] for row in queued}
