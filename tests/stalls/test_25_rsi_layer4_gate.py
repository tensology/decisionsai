"""Layer 4 RSI tests: Paired A/B Proof & Hard Safety Gate.

Verifies:
- Hard safety gate rejects protected paths, ratchet regressions, test regressions,
  and insufficient improvement (< 20% call/latency reduction without eliminated failure class).
- Hard safety gate approves candidates clearing >= 20% reduction (or eliminating a failure class)
  with 0 regressions and passing paired_report (when paired holdout rows are supplied).
- Paired A/B evaluation delegates to distr.core.evals.learning.paired_report and
  rejects candidates with new critical misses or inconclusive savings.
- CLI contract for scripts/rsi_gate.py (--json, --dry-run, exit codes 0/1/2).
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "rsi_gate.py"


def _make_proposal(
    *,
    status: str = "evaluated",
    changed_files: list[str] | None = None,
    base_calls: float = 10.0,
    cand_calls: float = 2.0,
    base_lat: float = 20000.0,
    cand_lat: float = 4000.0,
    base_pass: float = 1.0,
    cand_pass: float = 1.0,
    cand_ratchet_ok: bool = True,
    cand_fitness_ok: bool = True,
    eliminated_failure_class: str | None = None,
) -> dict:
    p = {
        "schema": "decisionsai-rsi-proposal-v1",
        "benchmark_id": "rsi_unknown_action_loop_google_workspace_search_emails",
        "status": status,
        "blocked_paths": [],
        "changed_files": changed_files or ["distr/core/agent/tools/integrations/google_workspace_tool.py"],
        "diff": "--- a/x\n+++ b/x\n",
        "baseline_scorecard": {
            "pass_rate": base_pass,
            "median_tool_calls": base_calls,
            "median_latency_ms": base_lat,
            "token_cost_microusd": 4000,
            "ratchet_ok": True,
            "fitness_ok": True,
        },
        "candidate_scorecard": {
            "pass_rate": cand_pass,
            "median_tool_calls": cand_calls,
            "median_latency_ms": cand_lat,
            "token_cost_microusd": 1000,
            "ratchet_ok": cand_ratchet_ok,
            "fitness_ok": cand_fitness_ok,
        },
    }
    if eliminated_failure_class:
        p["eliminated_failure_class"] = eliminated_failure_class
    return p


def _paired_rows(*, candidate_cost: int = 500, critical_miss_cand: bool = False) -> list[dict]:
    rows = []
    for i in range(4):
        rows.append(
            {
                "id": f"case_{i}",
                "contract": "sha256:demo",
                "arms": [
                    [
                        {
                            "attempt": f"a_base_{i}",
                            "settlement": f"s_base_{i}",
                            "receipt": f"r_base_{i}",
                            "status": "verified",
                            "critical_miss": False,
                            "defects_14d": 0,
                            "human_seconds": 10,
                            "cost_microusd": 2000,
                        }
                    ],
                    [
                        {
                            "attempt": f"a_cand_{i}",
                            "settlement": f"s_cand_{i}",
                            "receipt": f"r_cand_{i}",
                            "status": "verified",
                            "critical_miss": critical_miss_cand if i == 0 else False,
                            "defects_14d": 0,
                            "human_seconds": 5,
                            "cost_microusd": candidate_cost,
                        }
                    ],
                ],
            }
        )
    return rows


def test_gate_approves_clear_win_and_paired_ab_proof() -> None:
    from distr.core.rsi.gate import evaluate_rsi_gate

    verdict = evaluate_rsi_gate(
        _make_proposal(base_calls=10.0, cand_calls=2.0, base_lat=20000.0, cand_lat=4000.0),
        paired_rows=_paired_rows(candidate_cost=500),
        paired_spec={"minimum": 3, "maximum": 100000, "saving": 0.20},
    )
    assert verdict["approved"] is True
    assert verdict["decision"] == "approve"
    assert verdict["reasons"] == []
    assert verdict["paired_report"]["qualified"] is True
    assert verdict["call_reduction_pct"] == 80.0


def test_gate_discards_protected_path_ratchet_and_test_regressions() -> None:
    from distr.core.rsi.gate import evaluate_rsi_gate

    v_prot = evaluate_rsi_gate(_make_proposal(changed_files=["distr/core/tts/voice.py"]))
    assert v_prot["approved"] is False
    assert v_prot["decision"] == "discard"
    assert any("protected_path" in r for r in v_prot["reasons"])

    v_ratchet = evaluate_rsi_gate(_make_proposal(cand_ratchet_ok=False, cand_fitness_ok=False))
    assert v_ratchet["approved"] is False
    assert any("ratchet" in r for r in v_ratchet["reasons"])

    v_test = evaluate_rsi_gate(_make_proposal(cand_pass=0.90, cand_fitness_ok=False))
    assert v_test["approved"] is False
    assert any("pass_rate" in r for r in v_test["reasons"])


def test_gate_enforces_20pct_threshold_and_paired_critical_miss() -> None:
    from distr.core.rsi.gate import evaluate_rsi_gate

    # Only 5% improvement and no eliminated failure class -> discard
    v_small = evaluate_rsi_gate(
        _make_proposal(base_calls=20.0, cand_calls=19.0, base_lat=10000.0, cand_lat=9500.0)
    )
    assert v_small["approved"] is False
    assert any("threshold" in r for r in v_small["reasons"])

    # Eliminated verified failure class with 0 regressions -> approve even if call delta < 20%
    v_elim = evaluate_rsi_gate(
        _make_proposal(
            base_calls=5.0,
            cand_calls=5.0,
            base_lat=5000.0,
            cand_lat=5000.0,
            eliminated_failure_class="unknown_action_loop",
        )
    )
    assert v_elim["approved"] is True

    # Paired A/B critical miss -> discard
    v_crit = evaluate_rsi_gate(
        _make_proposal(base_calls=10.0, cand_calls=2.0),
        paired_rows=_paired_rows(candidate_cost=500, critical_miss_cand=True),
        paired_spec={"minimum": 3, "maximum": 100000, "saving": 0.20},
    )
    assert v_crit["approved"] is False
    assert any("paired_ab" in r for r in v_crit["reasons"])


def test_cli_gate_json_contract_and_exit_codes(tmp_path: Path) -> None:
    good_prop = tmp_path / "good.json"
    good_prop.write_text(json.dumps(_make_proposal()), encoding="utf-8")

    bad_prop = tmp_path / "bad.json"
    bad_prop.write_text(json.dumps(_make_proposal(cand_ratchet_ok=False, cand_fitness_ok=False)), encoding="utf-8")

    res_ok = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--proposal", str(good_prop), "--dry-run", "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_ok.returncode == 0, res_ok.stderr
    p_ok = json.loads(res_ok.stdout)
    assert p_ok["verdict"]["approved"] is True

    res_bad = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--proposal", str(bad_prop), "--dry-run", "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_bad.returncode == 1
    p_bad = json.loads(res_bad.stdout)
    assert p_bad["verdict"]["approved"] is False
