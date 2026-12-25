"""End-to-end tests for Production Stitch Plan Stages S1-S4."""

from __future__ import annotations

from scripts.production_drill import run_production_drill


def test_production_stitch_drill_passes_all_four_live_scenarios() -> None:
    report = run_production_drill()
    assert report["ok"] is True, report
    assert report["scenarios_passed"] == 4
    assert report["scenarios_total"] == 4
    for name, item in report["scenarios"].items():
        assert item["passed"] is True, f"{name} failed: {item}"
