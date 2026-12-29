"""Live codebase Stage 5 Anti-Bloat Ratchet check (moved from tests/properties; marked slow)."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import prune_audit  # noqa: E402


@pytest.mark.slow
def test_stage5_anti_bloat_ratchet_holds_against_baseline():
    """Live codebase ratchet: zero-importer modules, orphan templates/JS, and
    god-file ceilings must never regress above .decisions/anti_bloat_ratchet.json."""
    assert prune_audit.DEFAULT_BASELINE_PATH.exists(), (
        "Run python scripts/prune_audit.py --write-baseline to initialize the ratchet."
    )
    report = prune_audit.run_audit()
    ratchet = prune_audit.check_ratchet(report["metrics"], prune_audit.DEFAULT_BASELINE_PATH)
    assert ratchet["ok"], f"Anti-bloat ratchet regressed: {ratchet['regressions']}"
