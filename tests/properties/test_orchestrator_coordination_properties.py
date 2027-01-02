"""Property tests for orchestrator coordination remediations."""

from __future__ import annotations

from hypothesis import given, settings as hyp_settings
from hypothesis import strategies as st

from distr.core.turn_runtime.verification import VerificationReceipts
from distr.core.work_intake.conversation import is_short_confirmation
from distr.core.workflow.router import _missing_expected_outputs, _release_hold_findings
from distr.core.workflow.stall_recovery import auto_stall_recovery_enabled


@given(text=st.sampled_from(["Do it", "do it!", "Go ahead", "yes please", "ok"]))
@hyp_settings(max_examples=20, deadline=None)
def test_short_confirmations_are_detected(text):
    assert is_short_confirmation(text) is True


@given(text=st.text(min_size=1, max_size=40).filter(lambda s: not is_short_confirmation(s)))
@hyp_settings(max_examples=30, deadline=None)
def test_non_confirmations_are_not_short_confirms(text):
    assert is_short_confirmation(text) is False


@given(
    blocker=st.sampled_from([
        "No ticket blockers.",
        "none",
        "None.",
        "no blockers",
        "0 blockers",
    ])
)
@hyp_settings(max_examples=20, deadline=None)
def test_clear_blocker_wording_does_not_hold_review(blocker):
    review = (
        f"review_findings: checked.\nship_verdict: PASS\nStatus: completed\nBlockers: {blocker}\n"
    )
    assert _release_hold_findings(review, {"step_role": "review"}, touched_files=["app.py"]) == []


@given(path=st.sampled_from(["app.py", "distr/core/workflow/router.py", "README.md"]))
@hyp_settings(max_examples=10, deadline=None)
def test_backend_paths_do_not_require_browser_evidence(path):
    review = (
        "review_findings: ok\nbrowser_evidence: Playwright was not run.\n"
        "Status: completed\nBlockers: none\n"
    )
    assert _release_hold_findings(review, {"step_role": "review"}, touched_files=[path]) == []


@given(
    body=st.sampled_from([
        "review_findings: ok\nStatus: completed\nBlockers: none\n",
        "review_findings: No ticket blockers.\nStatus: completed\nBlockers: none\nship_verdict: PASS\n",
    ])
)
@hyp_settings(max_examples=10, deadline=None)
def test_compact_passing_review_does_not_require_advisory_fields(body):
    expected = [
        "review_findings",
        "coverage_ledger_audit",
        "browser_evidence",
        "completion_gaps",
        "check_results",
        "ship_verdict",
    ]
    missing = _missing_expected_outputs(body, expected)
    assert "review_findings" not in missing


@given(prompt=st.sampled_from([
    "Run the daily quote health check.",
    "RelightSA quote health check for today.",
    "Please run the health-check on the quote page.",
]))
@hyp_settings(max_examples=10, deadline=None)
def test_health_check_prompts_do_not_require_browser(prompt):
    assert "browser" not in VerificationReceipts(prompt).required


def test_h1_stays_off_without_force_or_soak(monkeypatch, tmp_path):
    monkeypatch.setenv("DECISIONS_H1_SOAK_PATH", str(tmp_path / "missing.json"))
    monkeypatch.delenv("DECISIONS_AUTO_STALL_RECOVERY_FORCE", raising=False)
    monkeypatch.setenv("DECISIONS_AUTO_STALL_RECOVERY", "1")
    assert auto_stall_recovery_enabled() is False
