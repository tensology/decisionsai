"""Pillar 4: Production-failure deterministic replay corpus (Ticket #518)."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from distr.core.kanban import validation
from distr.core.project_cli_backends.progress_watch import ProgressWatch
from distr.core.work_kernel.checkpoints import (
    build_incomplete_checkpoint,
    format_checkpoint_resume_prompt,
)
from distr.core.workflow.billing_guard import resolve_billing_failover

_CORPUS_FILE = Path(__file__).parent / "corpus" / "ticket_518_mailshot_retry.json"


def test_replay_ticket_518_end_to_end_recovery_and_closeout(tmp_path, monkeypatch):
    """Deterministic replay of the full Ticket #518 failure chain:
    1. Attempt 1 hits OpenRouter HTTP 402 -> billing_guard fails over cleanly.
    2. Attempt 2 hits 40-round limit -> ProgressWatch stops cleanly and
       build_incomplete_checkpoint persists discovered files/summary so Attempt 3
       resumes warm instead of starting cold.
    3. Attempt 3 finishes in 12 rounds with passing checks -> Mailshot ticket
       passes require_validation_lane into QA & Complete without false G1 block.
    4. Fail-closed check: if Attempt 3 had failed (T2) or missed typed evidence,
       close-out is STILL blocked.
    """
    case = json.loads(_CORPUS_FILE.read_text(encoding="utf-8"))
    t = case["ticket"]
    attempt1, attempt2, attempt3 = case["attempts"]

    # --- Attempt 1: HTTP 402 billing wall ---
    failover = resolve_billing_failover(
        attempt1["error"],
        failed_provider=attempt1["provider"],
        candidates=[
            {"provider": "openrouter", "model": "deepseek/deepseek-v4.1-flash-1214"},
            {"provider": "ollama", "model": "muse-glimmer"},
        ],
        allow_fallback=True,
    )
    assert failover["is_billing_wall"] is True
    assert failover["action"] == attempt1["expected_billing_action"]
    assert failover["next_candidate"]["provider"] == "ollama"

    # --- Attempt 2: Hits 40-round limit and produces handoff checkpoint ---
    limits = SimpleNamespace(tool_rounds=attempt2["max_rounds"], stale_seconds=300, hard_seconds=1800, sources={})
    watch = ProgressWatch(limits, started_at=0.0, snapshot={})
    now = 1.0
    for turn_idx in range(attempt2["turns_executed"]):
        watch.observe({"type": "turn_start"}, now)
        cid = f"call-{turn_idx}"
        watch.observe(
            {"type": "tool_execution_start", "toolName": "bash", "toolCallId": cid, "args": {"command": f"step {turn_idx}"}},
            now,
        )
        watch.observe({"type": "tool_execution_end", "toolName": "bash", "toolCallId": cid, "isError": False}, now + 0.1)
        watch.observe({"type": "turn_end"}, now + 0.2)
        now += 0.5

    stop_report = watch.stop(now)
    assert stop_report is not None
    assert stop_report["outcome"] == "INCOMPLETE"
    assert stop_report["run_status"] == "round_limit"

    checkpoint = build_incomplete_checkpoint(
        status="failed",
        error="Run INCOMPLETE (round_limit).",
        output_text=attempt2["partial_summary"],
        files_changed=attempt2["files_touched"],
        stop_report=stop_report,
    )
    resume_prompt = format_checkpoint_resume_prompt(checkpoint)
    assert "app/services/mailer.py" in resume_prompt
    assert "Africa/Johannesburg" in resume_prompt
    assert "40/40" in resume_prompt

    # --- Attempt 3: Finishes under round limit and closes cleanly ---
    monkeypatch.setenv("DECISIONS_EVIDENCE_DIR", str(tmp_path))
    monkeypatch.setattr("distr.core.workspace_memory.state.closure_gate", lambda *_a, **_kw: {"ok": True, "missing": []})

    ticket = SimpleNamespace(
        id=t["id"],
        title=t["title"],
        description=t["source_request_quote"],
        source_provider=t["source_provider"],
        last_run_status=attempt3["final_status"],
        read_only_violated=False,
        context_notes=json.dumps({
            "source_request": {
                "source_request_quote": t["source_request_quote"],
                "source_turn_id": t["source_turn_id"],
            },
        }),
    )
    validation.require_validation_lane(t["id"], "QA", ticket=ticket)
    validation.require_validation_lane(t["id"], "Complete", ticket=ticket)

    # --- Fail-closed regression checks on the same replayed ticket ---
    failed_ticket = SimpleNamespace(**{**ticket.__dict__, "last_run_status": "round_limit"})
    with pytest.raises(validation.ValidationBlocked):
        validation.require_validation_lane(t["id"], "Closed", ticket=failed_ticket)

    monkeypatch.setattr(
        "distr.core.workspace_memory.state.closure_gate",
        lambda *_a, **_kw: {"ok": False, "missing": [{"claim": "tests_passed"}]},
    )
    with pytest.raises(validation.ValidationBlocked, match="Typed evidence gate"):
        validation.require_validation_lane(t["id"], "QA", ticket=ticket)
