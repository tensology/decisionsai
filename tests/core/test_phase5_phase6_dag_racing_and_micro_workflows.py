"""Tests for Phase 5 (Event-Driven DAG Fan-Out & Speculative Racing) and Phase 6 (Self-Compiling Micro-Workflows)."""

from __future__ import annotations

import threading
import time

import pytest

from distr.core.workflow import micro_workflow_compiler as mwc
from distr.core.workflow import run_metrics
from distr.core.workflow import workstream_fanout as fanout


@pytest.fixture(autouse=True)
def _clean_mwc():
    mwc.clear_micro_workflow_state_for_tests()
    yield
    mwc.clear_micro_workflow_state_for_tests()


# ---------------------------------------------------------------------------
# Phase 5: Event-Driven Fan-Out Wakeup & Speculative Racing
# ---------------------------------------------------------------------------


def test_event_driven_workstream_watcher_wakes_immediately_without_poll_delay():
    state = {"status": "in_progress"}
    saved_calls = []
    records = [{"step_id": "ws-1", "title": "Build UI", "thread_id": 501, "status": "in_progress"}]

    def _reader(_tid: int):
        return dict(state)

    def _save(chat_id, steps, focus="", broadcast=True):
        saved_calls.append((chat_id, steps, focus))

    watcher = threading.Thread(
        target=fanout._watch_workstream_batch,
        args=(99, records),
        kwargs={
            "poll_interval_seconds": 10.0,
            "max_duration_seconds": 15.0,
            "_state_reader": _reader,
            "_save_steps": _save,
        },
        daemon=True,
    )
    t0 = time.monotonic()
    watcher.start()

    # Wait briefly for watcher to register its wakeup event, then signal completion
    time.sleep(0.05)
    state["status"] = "completed"
    woke = fanout.notify_workstream_thread_event(501, "completed")
    watcher.join(timeout=2.0)
    elapsed = time.monotonic() - t0

    assert woke >= 1
    assert not watcher.is_alive()
    assert elapsed < 1.5  # Woke immediately instead of waiting 10s
    assert saved_calls and saved_calls[-1][1][0]["status"] == "done"


def test_speculative_racing_picks_first_green_proof_and_cancels_loser():
    loser_saw_cancel = threading.Event()
    cancelled_callbacks: list[str] = []

    def _fast_green(_cancel_ev: threading.Event):
        time.sleep(0.03)
        return {"patch": "fast", "completion_proof": {"hindrance_score": 0}}

    def _slow_sibling(cancel_ev: threading.Event):
        if cancel_ev.wait(timeout=2.0):
            loser_saw_cancel.set()
        return {"patch": "slow", "completion_proof": {"hindrance_score": 0}}

    outcome = fanout.race_speculative_candidates(
        [
            {"name": "local-fast", "run": _fast_green},
            {"name": "strong-deep", "run": _slow_sibling},
        ],
        timeout_seconds=5.0,
        on_cancel=lambda name: cancelled_callbacks.append(name),
    )

    assert outcome["ok"] is True
    assert outcome["winner"] == "local-fast"
    assert outcome["result"]["patch"] == "fast"
    assert "strong-deep" in outcome["cancelled"]
    assert "strong-deep" in cancelled_callbacks
    assert loser_saw_cancel.wait(timeout=1.0)


def test_speculative_racing_ignores_non_zero_hindrance_and_waits_for_green():
    def _fast_blocked(_cancel_ev: threading.Event):
        return {"patch": "broken", "completion_proof": {"hindrance_score": 35}}

    def _slower_green(_cancel_ev: threading.Event):
        time.sleep(0.05)
        return {"patch": "verified", "completion_proof": {"hindrance_score": 0}}

    outcome = fanout.race_speculative_candidates(
        [
            {"name": "fast-blocked", "run": _fast_blocked},
            {"name": "slower-green", "run": _slower_green},
        ],
        timeout_seconds=5.0,
    )

    assert outcome["ok"] is True
    assert outcome["winner"] == "slower-green"
    assert outcome["result"]["patch"] == "verified"


# ---------------------------------------------------------------------------
# Phase 6: Stage Latency Telemetry & Self-Compiling Micro-Workflows
# ---------------------------------------------------------------------------


def test_stage_latency_telemetry_computes_avg_p95_and_rework_rate():
    run_metrics.record_stage_latency(run_id=1, stage="intake_to_thread", duration_ms=100, project_id=9)
    run_metrics.record_stage_latency(run_id=2, stage="intake_to_thread", duration_ms=200, project_id=9)
    run_metrics.record_stage_latency(run_id=3, stage="edit_to_proof", duration_ms=1500, project_id=9, rework=True)

    summary = run_metrics.stage_latency_summary(project_id=9)
    assert summary["total_events"] == 3
    assert summary["rework_events"] == 1
    assert summary["stages"]["intake_to_thread"]["avg_ms"] == 150.0
    assert summary["stages"]["edit_to_proof"]["count"] == 1


def test_self_compiling_micro_workflow_promotes_after_three_clean_runs_and_matches():
    for i in range(2):
        run_metrics.record_completed_ticket_pattern(
            project_id=9,
            title=f"Update pricing copy #{i + 1}",
            files_changed=["templates/pricing.html"],
            test_commands=["pytest tests/test_pricing.py"],
            reply_template="Updated the pricing page and checked it live.",
            wall_seconds=42.0,
            hindrance_score=0,
            rework=False,
        )
    # Not yet at threshold of 3
    assert run_metrics.find_promotable_micro_workflows(project_id=9, min_occurrences=3) == []

    # 3rd clean run triggers promotion
    run_metrics.record_completed_ticket_pattern(
        project_id=9,
        title="Update pricing copy #3",
        files_changed=["templates/pricing.html"],
        test_commands=["pytest tests/test_pricing.py"],
        reply_template="Updated the pricing page and checked it live.",
        wall_seconds=36.0,
        hindrance_score=0,
        rework=False,
    )
    promoted = run_metrics.find_promotable_micro_workflows(project_id=9, min_occurrences=3, auto_promote=True)
    assert len(promoted) == 1
    spec = promoted[0]
    assert spec["occurrences"] == 3
    assert spec["avg_wall_seconds"] == 40.0
    assert spec["single_session_fast_path"] is True
    assert "templates/pricing.html" in spec["target_files"]
    assert "pytest tests/test_pricing.py" in spec["test_commands"]

    # Incoming ticket touching the same file matches the compiled micro-workflow
    matched = run_metrics.match_micro_workflow(
        project_id=9,
        title="Change headline on pricing page",
        candidate_files=["templates/pricing.html"],
    )
    assert matched is not None
    assert matched["pattern_key"] == spec["pattern_key"]


def test_rework_blocks_micro_workflow_promotion():
    for idx in range(3):
        run_metrics.record_completed_ticket_pattern(
            project_id=9,
            title=f"Flaky deploy fix #{idx}",
            files_changed=["deploy/nginx.conf"],
            test_commands=["pytest tests/test_deploy.py"],
            hindrance_score=0,
            rework=(idx == 2),
        )
    assert run_metrics.find_promotable_micro_workflows(project_id=9, min_occurrences=3) == []
