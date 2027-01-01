"""Layer 4 RSI: Paired A/B Proof & Hard Safety Gate.

Wires distr.core.evals.learning.paired_report together with Layer 2 scorecard
comparisons and Layer 3 protected-path guardrails. Auto-discards any candidate
that fails tests, regresses the anti-bloat ratchet, touches a protected path,
fails paired A/B qualification, or misses the minimum improvement threshold.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
from typing import Any

from distr.core.evals.learning import paired_report
from distr.core.rsi.miner import DEFAULT_RSI_DIR
from distr.core.rsi.proposer import is_protected_path
from distr.core.rsi.scorecard import compare_scorecards

DEFAULT_VERDICTS_DIR = DEFAULT_RSI_DIR / "verdicts"
DEFAULT_MIN_REDUCTION_PCT = 20.0
DEFAULT_PAIRED_SPEC = {"minimum": 3, "maximum": 500_000, "saving": 0.20}


def evaluate_rsi_gate(
    proposal: dict[str, Any],
    *,
    paired_rows: list[dict[str, Any]] | None = None,
    paired_spec: dict[str, Any] | None = None,
    min_reduction_pct: float = DEFAULT_MIN_REDUCTION_PCT,
) -> dict[str, Any]:
    """Evaluate a Layer 3 RSI proposal against hard safety & improvement gates."""
    reasons: list[str] = []

    blocked = list(proposal.get("blocked_paths") or [])
    for rel in proposal.get("changed_files") or []:
        if is_protected_path(str(rel)) and str(rel) not in blocked:
            blocked.append(str(rel))
    if blocked or proposal.get("status") == "rejected_protected_path":
        reasons.append(f"protected_path_touched:{','.join(blocked) or 'unknown'}")

    base_sc = proposal.get("baseline_scorecard") or {}
    cand_sc = proposal.get("candidate_scorecard") or {}
    if not cand_sc:
        reasons.append("missing_candidate_scorecard")
        comparison = {
            "improved": False,
            "regressions": ["missing_candidate_scorecard"],
            "call_reduction_pct": 0.0,
            "latency_reduction_pct": 0.0,
            "pass_rate_delta": 0.0,
        }
    else:
        comparison = compare_scorecards(base_sc, cand_sc)
        if not cand_sc.get("ratchet_ok", False):
            reasons.append("ratchet_regressed")
        if float(cand_sc.get("pass_rate", 0.0)) < float(base_sc.get("pass_rate", 0.0)):
            reasons.append("pass_rate_regressed")
        if not cand_sc.get("fitness_ok", False):
            reasons.append("candidate_fitness_failed")

    paired_result: dict[str, Any] | None = None
    if paired_rows is not None:
        spec = dict(DEFAULT_PAIRED_SPEC)
        if paired_spec:
            spec.update(paired_spec)
        try:
            paired_result = paired_report(paired_rows, spec)
            if not paired_result.get("qualified"):
                pr_reasons = ",".join(paired_result.get("reasons") or ["unqualified"])
                reasons.append(f"paired_ab_failed:{pr_reasons}")
        except Exception as exc:
            reasons.append(f"paired_ab_error:{type(exc).__name__}:{exc}")

    call_red = float(comparison.get("call_reduction_pct") or 0.0)
    lat_red = float(comparison.get("latency_reduction_pct") or 0.0)
    eliminated = str(proposal.get("eliminated_failure_class") or "").strip()
    meets_threshold = (
        call_red >= min_reduction_pct
        or lat_red >= min_reduction_pct
        or bool(eliminated)
    )
    if not meets_threshold:
        reasons.append(
            f"below_improvement_threshold:call={call_red:.1f}%,lat={lat_red:.1f}%<{min_reduction_pct:.1f}%"
        )

    approved = len(reasons) == 0
    return {
        "schema": "decisionsai-rsi-gate-v1",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "benchmark_id": str(proposal.get("benchmark_id") or "unknown"),
        "approved": approved,
        "decision": "approve" if approved else "discard",
        "reasons": reasons,
        "call_reduction_pct": call_red,
        "latency_reduction_pct": lat_red,
        "eliminated_failure_class": eliminated or None,
        "comparison": comparison,
        "paired_report": paired_result,
    }


def save_verdict(
    verdict: dict[str, Any],
    *,
    out_dir: Path | str = DEFAULT_VERDICTS_DIR,
    dry_run: bool = False,
) -> str:
    """Persist gate verdict JSON unless dry_run=True."""
    target = Path(out_dir)
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(verdict.get("benchmark_id") or "verdict")).strip("_") or "verdict"
    out_path = target / f"verdict_{slug}.json"
    if not dry_run:
        target.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(target, 0o700)
        except OSError:
            pass
        out_path.write_text(json.dumps(verdict, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return str(out_path)
