"""Phase 2 tests: live Blind Verifier + Earned Autonomy closed-loop trust evaluation."""

from __future__ import annotations

from pathlib import Path

from distr.core.trust.earned_autonomy import EarnedAutonomyStore
from distr.core.workflow.development_harness.turn_receipts import evaluate_turn_blind_trust


def test_blind_trust_catches_debug_or_skipped_test_and_blocks_in_enforce_mode(tmp_path: Path):
    db_path = tmp_path / "autonomy.db"
    dirty_diff = (
        "+++ b/app/service.py\n"
        "+def helper():\n"
        "+    breakpoint()\n"
        "+    return 1\n"
    )
    result = evaluate_turn_blind_trust(
        original_request="Add helper function",
        project_name="DemoRepo",
        project_folder=str(tmp_path),
        task_class="coding",
        test_passed=True,
        git_diff=dirty_diff,
        trust_mode="enforce",
        autonomy_db_path=str(db_path),
    )

    assert result["verdict"] == "broken"
    assert result["blind_caught"] is True
    assert result["blocked"] is True
    assert any("breakpoint" in f.lower() for f in result["findings"])
    # Earned autonomy immediately ratchets to strict mode after blind catch
    assert result["trust_profile"]["autonomy_mode"] == "strict"


def test_blind_trust_shadow_mode_records_findings_without_blocking(tmp_path: Path):
    db_path = tmp_path / "autonomy.db"
    dirty_diff = (
        "+++ b/tests/test_app.py\n"
        "+@pytest.mark.skip(reason='later')\n"
        "+def test_thing(): pass\n"
    )
    result = evaluate_turn_blind_trust(
        original_request="Fix tests",
        project_name="DemoRepo",
        project_folder=str(tmp_path),
        task_class="testing",
        test_passed=True,
        git_diff=dirty_diff,
        trust_mode="shadow",
        autonomy_db_path=str(db_path),
    )

    assert result["verdict"] == "broken"
    assert result["blind_caught"] is True
    assert result["blocked"] is False


def test_blind_trust_earns_streamlined_autonomy_after_clean_passes(tmp_path: Path):
    db_path = tmp_path / "autonomy.db"
    clean_diff = "+++ b/app/utils.py\n+def add(a, b):\n+    return a + b\n"
    last = {}
    for _ in range(6):
        last = evaluate_turn_blind_trust(
            original_request="Add utility",
            project_name="CleanRepo",
            project_folder=str(tmp_path),
            task_class="routine",
            test_passed=True,
            git_diff=clean_diff,
            trust_mode="enforce",
            autonomy_db_path=str(db_path),
        )

    assert last["verdict"] == "unbroken"
    assert last["blocked"] is False
    assert last["trust_profile"]["score"] == 100
    assert last["trust_profile"]["autonomy_mode"] == "streamlined"
    assert last["trust_profile"]["samples"] == 6
