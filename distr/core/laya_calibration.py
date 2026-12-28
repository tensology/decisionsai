"""Self-Calibrating Laya Tier Threshold Engine (Phase 5).

Reads rolling historical outcomes from ``EarnedAutonomyStore`` and dynamically
calibrates Laya's per-project difficulty thresholds so DecisionsAI learns
which exact tier achieves >=95% verified pass rates at minimum cost on each
project.

- High-performing projects (score >= 92, samples >= 8, zero recent rollbacks
  or blind catches) earn relaxed thresholds (routine work drops a tier).
- Regressing projects (score < 70 or any recent rollback/blind catch) tighten
  thresholds immediately (more tasks route to sandboxed/blind-verified tiers).
"""

from __future__ import annotations

from typing import Any

from distr.core.laya_runtime import classify_execution_tier
from distr.core.trust.earned_autonomy import EarnedAutonomyStore

DEFAULT_THRESHOLDS: dict[str, float] = {
    "t0_max": 0.35,
    "t1_max": 0.90,
    "t2_max": 1.85,
    "t3_max": 2.60,
}


def calibrated_thresholds_for_project(
    project_key: str,
    task_class: str = "general",
    *,
    autonomy_db_path: str | None = None,
    window: int = 20,
) -> dict[str, Any]:
    """Compute calibrated difficulty thresholds + trust summary for a (project, task_class)."""
    with EarnedAutonomyStore(db_path=autonomy_db_path) as store:
        profile = store.trust_profile(project_key, task_class, window=window)

    score = int(profile.get("score") or 50)
    samples = int(profile.get("samples") or 0)
    mode = str(profile.get("autonomy_mode") or "strict").strip().lower()
    thresholds = dict(DEFAULT_THRESHOLDS)
    calibration_state = "baseline"

    if samples >= 8 and mode == "streamlined" and score >= 92:
        # Project has earned faster/cheaper routing for routine work.
        thresholds["t1_max"] = 1.25
        thresholds["t2_max"] = 2.15
        calibration_state = "relaxed"
    elif samples >= 1 and (mode == "strict" and score < 70):
        # Recent regressions: tighten thresholds so work gets worktree + blind verifier sooner.
        thresholds["t0_max"] = 0.20
        thresholds["t1_max"] = 0.55
        thresholds["t2_max"] = 1.35
        thresholds["t3_max"] = 2.25
        calibration_state = "tightened"

    return {
        "project_key": str(project_key or "").strip(),
        "task_class": str(task_class or "general").strip(),
        "calibration_state": calibration_state,
        "thresholds": thresholds,
        "trust_profile": profile,
    }


def classify_with_calibration(
    assessment: dict[str, Any] | None,
    *,
    project_key: str,
    task_class: str = "general",
    file_count_hint: int = 0,
    is_sensitive: bool | None = None,
    autonomy_db_path: str | None = None,
) -> dict[str, Any]:
    """Classify execution tier using per-project calibrated difficulty thresholds."""
    cal = calibrated_thresholds_for_project(
        project_key,
        task_class,
        autonomy_db_path=autonomy_db_path,
    )
    data = dict(assessment or {})
    thresholds = cal["thresholds"]
    raw_diff = data.get("difficulty")
    if raw_diff is not None:
        try:
            score = float(raw_diff)
            # Re-project score against calibrated thresholds into base scale.
            if cal["calibration_state"] == "relaxed" and score < thresholds["t1_max"]:
                data["difficulty"] = min(score, 0.85)
                data["complexity"] = "low"
            elif cal["calibration_state"] == "tightened" and score >= thresholds["t2_max"]:
                data["difficulty"] = max(score, 1.90)
                data["complexity"] = "high"
        except (TypeError, ValueError):
            pass

    tier = classify_execution_tier(
        data,
        file_count_hint=file_count_hint,
        is_sensitive=is_sensitive,
        trust_profile=cal["trust_profile"],
    )
    tier["calibration_state"] = cal["calibration_state"]
    tier["calibrated_thresholds"] = thresholds
    tier["trust_profile"] = cal["trust_profile"]
    return tier
