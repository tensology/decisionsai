"""Coverage report gate: every everyday capability has success and failure cells."""
from __future__ import annotations

from tests._support.claim_effect.capabilities import CAPABILITIES, EXCLUDED_DEVELOPMENT_TOOLS
from tests._support.claim_effect.coverage import COVERAGE


def test_coverage_catalog_excludes_development_cycle():
    ids = {cap.id for cap in CAPABILITIES}
    assert "workflow" not in ids
    assert "automation" not in ids
    assert "orchestrator" not in ids
    for cap in CAPABILITIES:
        assert not (set(cap.tools) & EXCLUDED_DEVELOPMENT_TOOLS)


def test_coverage_report_lists_every_everyday_capability():
    report = COVERAGE.as_text()
    for cap in CAPABILITIES:
        assert cap.id in report
    # The everyday suite records cells as tests run; this file only checks the catalog
    # and prints the live matrix for the runner.
    print("\n" + report)
