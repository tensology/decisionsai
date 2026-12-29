"""Phase 3 tests: all 6 adversarial multi-turn everyday user personas across multiple chaos seeds."""
from __future__ import annotations

from distr.core.evals.everyday_personas import ALL_PERSONAS, run_all_everyday_personas


def test_all_six_everyday_personas_pass_across_chaos_seeds():
    results = run_all_everyday_personas(seeds=[1, 7, 42, 99, 2026])
    assert len(results) == len(ALL_PERSONAS) * 5
    failures = [r for r in results if not r.passed]
    assert failures == [], f"Persona failures: {[(f.persona, f.seed, f.violations) for f in failures]}"
