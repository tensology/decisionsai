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
