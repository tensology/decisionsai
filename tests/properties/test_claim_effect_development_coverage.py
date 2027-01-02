"""Coverage report gate for the Development claim-versus-effect suite."""
from __future__ import annotations

from tests._support.claim_effect.dev_coverage import CHAOS, DEV_COVERAGE, STAGES


def test_development_coverage_catalog_lists_every_stage():
    report = DEV_COVERAGE.as_text()
    for stage in STAGES:
        assert stage in report
    for name in CHAOS:
        assert name in report
    print("\n" + report)
