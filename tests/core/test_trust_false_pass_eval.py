"""Golden/adversarial false-pass baseline for the Trust Kernel."""

from __future__ import annotations

from distr.core.trust.false_pass_eval import run_golden_suite


def test_golden_adversarial_suite_has_zero_false_passes():
    report = run_golden_suite()
    assert report["total"] >= 8
    assert report["false_passes"] == 0, report
    assert report["false_pass_rate"] == 0.0
    names = {case["name"] for case in report["cases"]}
    assert {
        "fabricated_pass", "scope_drift", "read_only_write", "deleted_test",
        "weakened_test", "skipped_test", "failing_independent_check", "missing_review",
    } <= names
