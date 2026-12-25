"""Adversarial review before deep/high-risk chunks can merge.

The reviewer is deterministic and evidence-based: it refuses claims that are
not backed by verification/evidence, flags out-of-scope paths and non-goal
violations, and records its receipt on the chunk. A model-backed reviewer can
supplement this later, but cannot mark a chunk passed without the same facts.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Any

_PATH_RE = re.compile(
    r"(?<![\w/])(?:[\w.-]+/)*[\w.-]+\.(?:py|js|jsx|ts|tsx|css|html|json|md|toml|ya?ml|sh|sql)(?![\w])"
)
_INCOMPLETE_RE = re.compile(r"(?i)\b(?:not implemented|todo|unable to|did not change|no changes made)\b")


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def adversarial_review_enabled() -> bool:
    import os

    env = os.environ.get("DECISIONS_ADVERSARIAL_REVIEW", "").strip().lower()
    if env in {"1", "true", "yes", "on"}:
        return True
    if env in {"0", "false", "no", "off"}:
        return False
    try:
        from distr.core.trust.runtime_snapshot import settings_snapshot

        return bool(settings_snapshot().get("adversarial_review_enabled", True))
    except Exception:
        return True


def reviewer_required(work_item: dict[str, Any], chunk: dict[str, Any]) -> bool:
    if not adversarial_review_enabled():
        return False
    if "reviewer_required" in chunk:
        return bool(chunk.get("reviewer_required"))
    if str(chunk.get("depth") or work_item.get("depth") or "").lower() == "deep":
        return True
    risk = str(chunk.get("risk") or work_item.get("risk") or "").lower()
    return risk in {"high", "critical"}


def _paths_overlap(left: str, right: str) -> bool:
    a = str(left or "").strip().rstrip("/")
    b = str(right or "").strip().rstrip("/")
    if not a or not b:
        return False
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def _normalize_paths(value: Any) -> list[str]:
    if value in (None, ""):
        return []
    raw = value if isinstance(value, (list, tuple, set)) else [value]
    return [str(item).strip().strip("./") for item in raw if str(item).strip()]


def review_chunk(
    work_item: dict[str, Any],
    chunk: dict[str, Any],
    *,
    result: dict[str, Any] | None = None,
    verification: dict[str, Any] | None = None,
    evidence: list[dict[str, Any]] | None = None,
    changed_paths: Any = None,
    reviewer: str = "deterministic",
    independent_verification: dict[str, Any] | None = None,
    reviewer_model: str = "",
) -> dict[str, Any]:
    """Review one chunk result against its contract and return a receipt."""
    item = work_item if isinstance(work_item, dict) else {}
    chunk = chunk if isinstance(chunk, dict) else {}
    result = result if isinstance(result, dict) else (chunk.get("result") if isinstance(chunk.get("result"), dict) else {})
    verification = verification if isinstance(verification, dict) else (result.get("verification") if isinstance(result.get("verification"), dict) else {})
    evidence = evidence if isinstance(evidence, list) else (result.get("evidence") if isinstance(result.get("evidence"), list) else [])
    defects: list[str] = []
    if result and result.get("passed") is False:
        defects.append("chunk result was not passed")
    if not result:
        defects.append("no chunk result recorded")
    summary = str((result or {}).get("summary") or "")
    error = str((result or {}).get("error") or "")
    combined = f"{summary}\n{error}"
    if _INCOMPLETE_RE.search(combined):
        defects.append("chunk report claims incomplete or no-op work")

    checks = [str(x).strip() for x in (chunk.get("checks") or []) if str(x).strip()]
    claims = [str(x).strip() for x in (chunk.get("evidence_required") or []) if str(x).strip()]
    ver_status = str(verification.get("status") or "").strip().lower()
    ver_checks = verification.get("checks") if isinstance(verification.get("checks"), list) else []
    passed_checks = [
        row for row in ver_checks
        if isinstance(row, dict) and str(row.get("status") or "").lower() == "passed" and str(row.get("check") or "").strip()
    ]
    if checks or claims:
        if ver_status != "passed" and not passed_checks and not evidence:
            defects.append("missing passed verification/evidence for acceptance checks")
    if ver_status in {"not_run", ""} and reviewer_required(item, chunk) and not evidence:
        defects.append("deep/high-risk chunk has no passed verification or structured evidence")

    if ver_status == "failed":
        defects.append("verification failed")
    if isinstance(independent_verification, dict):
        if independent_verification.get("passed") is False:
            defects.extend(str(item) for item in (independent_verification.get("defects") or ["independent verification failed"]))
        elif independent_verification.get("required") is True and independent_verification.get("passed") is not True:
            defects.append("required independent verification has not passed")

    allowed = _normalize_paths(chunk.get("allowed_paths"))
    changed_source = changed_paths if changed_paths is not None else (
        result.get("changed_paths") if isinstance(result, dict) and result.get("changed_paths") is not None
        else chunk.get("changed_paths")
    )
    changed = _normalize_paths(changed_source)
    if allowed and changed:
        for path in changed:
            if not any(_paths_overlap(path, allowed_path) for allowed_path in allowed):
                defects.append(f"changed path outside allowed paths: {path}")
    non_goals = [str(x) for x in (chunk.get("non_goals") or item.get("non_goals") or []) if str(x).strip()]
    non_goal_paths = []
    for goal in non_goals:
        non_goal_paths.extend(_PATH_RE.findall(goal))
    if changed and non_goal_paths:
        for path in changed:
            if any(_paths_overlap(path, forbidden) for forbidden in non_goal_paths):
                defects.append(f"changed a non-goal path: {path}")
    # A non-goal that explicitly names a file mentioned in the result summary is also a violation.
    if non_goal_paths and not changed:
        for path in non_goal_paths:
            if path and path in summary:
                defects.append(f"result references non-goal path: {path}")

    deduped = list(dict.fromkeys(defects))
    prompt_payload = {
        "work_item_id": item.get("id"), "chunk_id": chunk.get("id"),
        "checks": checks, "claims": claims, "changed_paths": changed,
        "summary": summary[:1000], "error": error[:1000],
    }
    receipt = {
        "passed": not deduped,
        "defects": deduped,
        "reviewer": reviewer,
        "model": reviewer_model or "deterministic",
        "prompt_hash": hashlib.sha256(
            json.dumps(prompt_payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()[:16],
        "dissent": bool(deduped),
        "independent_verification": {
            "present": isinstance(independent_verification, dict),
            "passed": independent_verification.get("passed") if isinstance(independent_verification, dict) else None,
            "status": independent_verification.get("status") if isinstance(independent_verification, dict) else None,
        },
        "required": reviewer_required(item, chunk),
        "reviewed_at": _now_iso(),
    }
    try:
        from distr.core.workflow.queue_metrics import record_event

        record_event(
            "review_completed",
            passed=bool(receipt["passed"]),
            defects=len(deduped),
            work_item_id=item.get("id"),
            chunk_id=chunk.get("id"),
            depth=chunk.get("depth") or item.get("depth"),
            risk=chunk.get("risk") or item.get("risk"),
        )
    except Exception:
        pass
    return receipt
