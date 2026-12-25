"""Bounded automatic repair after verifier/reviewer failures."""
from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any, Iterable

DEFAULT_MAX_REPAIR_ATTEMPTS = 2


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def auto_repair_enabled() -> bool:
    env = os.environ.get("DECISIONS_AUTO_REPAIR", "").strip().lower()
    if env in {"1", "true", "yes", "on"}:
        return True
    if env in {"0", "false", "no", "off"}:
        return False
    try:
        from distr.core.trust.runtime_snapshot import settings_snapshot

        return bool(settings_snapshot().get("work_auto_repair_enabled", True))
    except Exception:
        return True


def auto_repair_max_attempts() -> int:
    env = os.environ.get("DECISIONS_AUTO_REPAIR_MAX_ATTEMPTS", "").strip()
    if env.isdigit():
        return max(0, min(5, int(env)))
    try:
        from distr.core.settings import load_settings_from_db

        value = (load_settings_from_db() or {}).get("work_auto_repair_max_attempts", DEFAULT_MAX_REPAIR_ATTEMPTS)
        return max(0, min(5, int(value)))
    except Exception:
        return DEFAULT_MAX_REPAIR_ATTEMPTS


def repair_defects(chunk: dict[str, Any], *, verification: dict[str, Any] | None = None) -> list[str]:
    defects: list[str] = []
    if isinstance(verification, dict):
        for row in verification.get("checks") or []:
            if isinstance(row, dict) and str(row.get("status") or "").lower() in {"failed", "error", "unknown"}:
                text = str(row.get("check") or "").strip()
                if text:
                    defects.append(f"failed check: {text}")
    for source in ("independent_verification", "review", "result"):
        row = chunk.get(source) if isinstance(chunk.get(source), dict) else {}
        for item in row.get("defects") or []:
            text = str(item or "").strip()
            if text and text not in defects:
                defects.append(text)
        error = str(row.get("error") or "").strip()
        if error and error not in defects:
            defects.append(error)
    for item in chunk.get("last_failure", {}).get("defects", []) if isinstance(chunk.get("last_failure"), dict) else []:
        text = str(item or "").strip()
        if text and text not in defects:
            defects.append(text)
    return defects[:20]


def repair_prompt(work_item: dict[str, Any], chunk: dict[str, Any], defects: Iterable[str], attempt: int) -> str:
    lines = [
        f"Repair attempt {attempt} for: {chunk.get('title') or chunk.get('goal') or work_item.get('title') or 'chunk'}",
        "",
        "The previous attempt failed verification. Fix only these findings and stay inside the allowed paths:",
    ]
    for defect in defects:
        lines.append(f"- {defect}")
    paths = [str(path) for path in (chunk.get("allowed_paths") or []) if str(path).strip()]
    if paths:
        lines.extend(["", "Allowed paths:"] + [f"- {path}" for path in paths])
    checks = [str(item) for item in (chunk.get("checks") or chunk.get("evidence_required") or []) if str(item).strip()]
    if checks:
        lines.extend(["", "Acceptance checks:"] + [f"- {item}" for item in checks])
    lines.append("\nRe-run the verification command and report captured evidence; do not claim success without it.")
    return "\n".join(lines).strip()


def prepare_repair_retry(
    work_item: dict[str, Any],
    chunk: dict[str, Any],
    *,
    defects: Iterable[str] | None = None,
    verification: dict[str, Any] | None = None,
    max_attempts: int | None = None,
) -> dict[str, Any]:
    """Requeue one failed chunk for a bounded repair attempt or escalate a blocker."""
    if not isinstance(work_item, dict) or not isinstance(chunk, dict):
        return {"queued": False, "escalated": True, "reason": "invalid_work_item"}
    limit = max_attempts if max_attempts is not None else auto_repair_max_attempts()
    attempt = int(chunk.get("repair_attempts") or 0)
    findings = [str(item).strip() for item in (defects or repair_defects(chunk, verification=verification)) if str(item).strip()]
    if not findings:
        findings = ["verification or review failed"]
    if attempt >= limit:
        blocker = {
            "reason": "repair_attempts_exhausted",
            "attempts": attempt,
            "max_attempts": limit,
            "chunk_id": str(chunk.get("id") or ""),
            "defects": findings[:20],
            "at": _now_iso(),
        }
        work_item["state"] = "blocked"
        work_item["blocker"] = blocker
        chunk["status"] = "failed"
        chunk["escalated"] = True
        chunk["last_failure"] = {"attempt": attempt, "defects": findings[:20], "at": _now_iso()}
        return {"queued": False, "escalated": True, "attempts": attempt, "defects": findings, "blocker": blocker}
    attempt += 1
    chunk["repair_attempts"] = attempt
    chunk["status"] = "pending"
    chunk["last_failure"] = {"attempt": attempt, "defects": findings[:20], "at": _now_iso()}
    history = chunk.setdefault("repair_history", [])
    if isinstance(history, list):
        history.append({"at": _now_iso(), "attempt": attempt, "defects": findings[:20]})
        del history[:-10]
    chunk.pop("result", None)
    chunk.pop("independent_verification", None)
    chunk.pop("review", None)
    chunk.pop("review_error", None)
    work_item["state"] = "running"
    work_item.pop("blocker", None)
    work_item.pop("had_failed_chunk", None)
    return {
        "queued": True,
        "escalated": False,
        "attempt": attempt,
        "max_attempts": limit,
        "chunk_id": str(chunk.get("id") or ""),
        "defects": findings,
        "prompt": repair_prompt(work_item, chunk, findings, attempt),
    }
