"""Stage 5 Anti-Bloat Ratchet: bloat counts can only go down, never up."""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

from hypothesis import given, settings as hyp_settings
from hypothesis import strategies as st

_SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import prune_audit  # noqa: E402


def test_stage5_anti_bloat_ratchet_holds_against_baseline():
    """Live codebase ratchet: zero-importer modules, orphan templates/JS, and
    god-file ceilings must never regress above `.decisions/anti_bloat_ratchet.json`."""
    assert prune_audit.DEFAULT_BASELINE_PATH.exists(), (
        "Run `python scripts/prune_audit.py --write-baseline` to initialize the ratchet."
    )
    report = prune_audit.run_audit()
    ratchet = prune_audit.check_ratchet(report["metrics"], prune_audit.DEFAULT_BASELINE_PATH)
    assert ratchet["ok"], f"Anti-bloat ratchet regressed: {ratchet['regressions']}"


@hyp_settings(max_examples=60, deadline=None)
@given(
    ceiling=st.integers(min_value=0, max_value=500),
    delta=st.integers(min_value=-50, max_value=50),
)
def test_property_ratchet_allows_improvements_and_blocks_any_regression(ceiling, delta):
    current = max(0, ceiling + delta)
    with tempfile.TemporaryDirectory() as tmpdir:
        baseline = Path(tmpdir) / "ratchet.json"
        baseline.write_text(json.dumps({"schema_version": 1, "ceilings": {"orphan_static_js": ceiling}}))
        result = prune_audit.check_ratchet({"orphan_static_js": current}, baseline)
        if current > ceiling:
            assert result["ok"] is False
            assert len(result["regressions"]) == 1
        else:
            assert result["ok"] is True
            assert result["regressions"] == []
