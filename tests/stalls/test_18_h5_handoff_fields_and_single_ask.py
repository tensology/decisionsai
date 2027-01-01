"""H5: Handoff fields template emission and single-ask validator recovery.

Verifies:
1. Worker prompt builder emits an explicit copy-pasteable template for required
   handoff fields (dependency_status, completion_manifest, completion_gaps,
   check_results, end_to_end_journeys).
2. When missing_expected_outputs is the ONLY validation issue on a passing step,
   the validator issues a single-ask without burning the loop cap once, and only
   fails/penalizes on a second omission for the same step.
"""
from __future__ import annotations


def test_h5_worker_template_emits_required_handoff_fields():
    from distr.core.workflow.step_executor.agent_step import format_expected_outputs_contract

    required = [
        "dependency_status",
        "completion_manifest",
        "completion_gaps",
        "check_results",
        "end_to_end_journeys",
    ]
    block = format_expected_outputs_contract(required)
    assert "[REQUIRED NAMED OUTPUTS - DO NOT OMIT]" in block
    for field in required:
        assert f"{field}:" in block


def test_h5_validator_single_ask_for_missing_fields_once_without_loop_penalty():
    from distr.core.workflow.router import evaluate_missing_fields_single_ask

    run_data = {}
    # 1st omission on step 42 -> single-ask, no loop penalty
    first = evaluate_missing_fields_single_ask(
        missing_fields=["dependency_status", "completion_gaps"],
        run_data=run_data,
        step_id=42,
        other_findings_present=False,
    )
    assert first["single_ask"] is True
    assert first["skip_loop_penalty"] is True
    assert "dependency_status" in first["prompt"]
    assert "completion_gaps" in first["prompt"]
    assert run_data["missing_field_single_ask_used"]["42"] is True

    # 2nd omission on same step -> fails normally, no second free pass
    second = evaluate_missing_fields_single_ask(
        missing_fields=["dependency_status"],
        run_data=run_data,
        step_id=42,
        other_findings_present=False,
    )
    assert second["single_ask"] is False
    assert second["skip_loop_penalty"] is False

    # Other blocking findings present -> never grants single-ask
    run_data_other = {}
    blocked = evaluate_missing_fields_single_ask(
        missing_fields=["dependency_status"],
        run_data=run_data_other,
        step_id=99,
        other_findings_present=True,
    )
    assert blocked["single_ask"] is False


def test_h5_run_prompts_template_fills_only_system_known_fields_never_invents_evidence():
    """VNX handover_resume pattern: generate template from expected_outputs; never invent evidence."""
    from distr.core.workflow.run_prompts import build_handoff_output_template

    expected = [
        "ticket_id",
        "changed_files",
        "dependency_status",
        "completion_manifest",
        "completion_gaps",
        "check_results",
        "end_to_end_journeys",
        "ship_verdict",
    ]
    template = build_handoff_output_template(
        expected,
        known_values={
            "ticket_id": "535",
            "changed_files": "distr/foo.py",
            # Attempt to smuggle evidence values -> must be ignored!
            "check_results": "ALL PASSED (invented)",
            "completion_manifest": '{"complete": true}',
            "ship_verdict": "SHIP",
        },
    )
    assert "[REQUIRED NAMED OUTPUTS - DO NOT OMIT]" in template
    assert "ticket_id: 535" in template
    assert "changed_files: distr/foo.py" in template
    assert "ALL PASSED (invented)" not in template
    assert '{"complete": true}' not in template
    assert "ship_verdict: SHIP" not in template
    for field in expected:
        assert f"{field}:" in template


def test_h5_structured_handoff_parser_ignores_reasoning_repairs_json_and_revalidates():
    """Dify structured_output pattern: strip reasoning blocks, repair trailing-comma JSON, revalidate."""
    from distr.core.workflow.router import _missing_expected_outputs, parse_structured_handoff

    raw_response = (
        '<think>Maybe I should return {"check_results": "fake", "completion_manifest": "fake"}</think>\n'
        "Here is my handoff:\n"
        "```json\n"
        "{\n"
        '  "dependency_status": "all satisfied",\n'
        '  "completion_gaps": [],\n'
        '  "check_results": "",\n'
        "}\n"
        "```\n"
    )
    parsed = parse_structured_handoff(raw_response)
    assert isinstance(parsed, dict)
    assert parsed.get("dependency_status") == "all satisfied"
    assert parsed.get("completion_gaps") == []
    # Reasoning block must NOT leak fake completion_manifest
    assert "completion_manifest" not in parsed

    missing = _missing_expected_outputs(
        raw_response,
        ["dependency_status", "completion_gaps", "check_results", "completion_manifest"],
    )
    assert "dependency_status" not in missing
    assert "completion_gaps" not in missing
    # Empty check_results and absent completion_manifest must still be flagged after repair
    assert "check_results" in missing
    assert "completion_manifest" in missing


def test_h5_single_ask_uses_separate_counter_and_does_not_burn_step_retry_cap():
    """ADK reflect_retry_tool_plugin pattern: single-ask repair does not increment step_retry_counts."""
    import json
    from types import SimpleNamespace

    from distr.core.workflow.router import StepRouter

    router = StepRouter()
    step = SimpleNamespace(id=42, max_retries=1)
    run = SimpleNamespace(id=7, current_step_id=42, run_data=json.dumps({}))

    decision1 = StepRouter._bounded_validation_retry(
        step,
        run,
        verified_passed=False,
        result="partial report",
        validation_snapshot={
            "correction_hint": "Single-ask handoff completion: missing dependency_status",
            "missing_fields_single_ask": True,
            "skip_loop_penalty": True,
        },
    )
    assert decision1 is not None and decision1["action"] == "next_step"
    data1 = json.loads(run.run_data)
    assert (data1.get("step_retry_counts") or {}).get("42", 0) == 0
    assert (data1.get("missing_field_repair_counts") or {}).get("42") == 1

    # Next failure without skip_loop_penalty consumes the normal step_retry_counts cap
    decision2 = StepRouter._bounded_validation_retry(
        step,
        run,
        verified_passed=False,
        result="still missing",
        validation_snapshot={
            "correction_hint": "Return missing fields",
            "skip_loop_penalty": False,
        },
    )
    assert decision2 is not None and decision2["action"] == "next_step"
    data2 = json.loads(run.run_data)
    assert (data2.get("step_retry_counts") or {}).get("42") == 1
