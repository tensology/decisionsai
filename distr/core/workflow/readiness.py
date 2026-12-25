"""Dispatch readiness gate for Development WorkItems.

A WorkItem is ready when its goal, acceptance, scope, affected surfaces,
environment/test command, ambiguity and route/depth are explicit enough to
start. Low-readiness work asks one batched clarification question and does not
enter the queue; an explicit operator override records the override and runs.
"""
from __future__ import annotations

import json
import re
from typing import Any

_OVERRIDE_RE = re.compile(
    r"(?i)\b(?:just\s+do\s+it|override|skip\s+(?:the\s+)?questions?|i'?m\s+sure|"
    r"go\s+ahead\s+anyway|start\s+anyway|no\s+more\s+questions)\b"
)

CHECK_WEIGHTS = {
    "outcome": 1.0,
    "ambiguity": 1.0,
    "route": 1.0,
    "acceptance": 1.0,
    "scope": 1.0,
    "surfaces": 1.0,
    "environment": 1.0,
}
OPTIONAL_WEIGHT = 0.25


def has_override_wording(text: str) -> bool:
    return bool(_OVERRIDE_RE.search(str(text or "")))


def readiness_gate_enabled() -> bool:
    import os

    env = os.environ.get("DECISIONS_READINESS_GATE", "").strip().lower()
    if env in {"1", "true", "yes", "on"}:
        return True
    if env in {"0", "false", "no", "off"}:
        return False
    try:
        from distr.core.trust.runtime_snapshot import settings_snapshot

        return bool(settings_snapshot().get("work_readiness_gate_enabled", True))
    except Exception:
        return True


def _check(passed: bool, required: bool, detail: str) -> dict[str, Any]:
    return {"passed": bool(passed), "required": bool(required), "detail": detail}


def _missing_question(missing: list[str], open_questions: list[str]) -> str:
    if open_questions:
        questions = [str(q).strip() for q in open_questions if str(q).strip()]
        if len(questions) == 1:
            return questions[0]
        return "Before I start: " + " ".join(
            f"({index}) {question}" for index, question in enumerate(questions[:3], start=1)
        )
    prompts: list[str] = []
    if "acceptance" in missing:
        prompts.append("what result should I verify (acceptance criteria)")
    if "scope" in missing:
        prompts.append("what constraints or non-goals should I respect")
    if "surfaces" in missing:
        prompts.append("which files or screen area should I change")
    if "environment" in missing:
        prompts.append("which command should verify the change")
    if "outcome" in missing:
        prompts.append("what outcome should I deliver")
    if not prompts:
        prompts.append("what specifically should I change, and what result should I verify")
    if len(prompts) == 1:
        return f"Before I start: {prompts[0]}?"
    return "Before I start: " + "; ".join(prompts[:-1]) + f"; and {prompts[-1]}?"


def evaluate_readiness(
    work_item: dict[str, Any],
    *,
    override: bool = False,
    recon_available: bool = False,
    threshold: float = 0.7,
) -> dict[str, Any]:
    """Score one WorkItem and return a dispatch decision."""
    item = work_item if isinstance(work_item, dict) else {}
    altitude = str(item.get("altitude") or "outcome").lower()
    depth = str(item.get("depth") or "surface").lower()
    risk = str(item.get("risk") or "low").lower()
    chunks = [chunk for chunk in (item.get("chunks") or []) if isinstance(chunk, dict)]
    acceptance = [str(x).strip() for x in (item.get("acceptance") or []) if str(x).strip()]
    chunk_checks = [check for chunk in chunks for check in (chunk.get("checks") or []) if str(check).strip()]
    non_goals = [x for x in (item.get("non_goals") or []) if str(x).strip()]
    constraints = [x for x in (item.get("constraints") or []) if str(x).strip()]
    invariants = [x for x in (item.get("invariants") or []) if str(x).strip()]
    surfaces = [x for x in (item.get("affected_surfaces") or []) if str(x).strip()]
    chunk_paths = [
        str(path).strip()
        for chunk in chunks
        for path in (chunk.get("allowed_paths") or [])
        if str(path).strip()
    ]
    test_commands = [x for x in (item.get("test_commands") or []) if str(x).strip()]
    open_questions = [str(x).strip() for x in (item.get("open_questions") or []) if str(x).strip()]

    deep = depth == "deep"
    plan = altitude == "plan"
    high_risk = risk in {"high", "critical"}
    acceptance_required = plan or deep or high_risk
    scope_required = deep or high_risk
    surfaces_required = plan or deep
    environment_required = deep
    outcome_ok = bool(str(item.get("goal") or "").strip()) and bool(str(item.get("title") or "").strip())

    checks = {
        "outcome": _check(outcome_ok, True, "concrete goal and title"),
        "ambiguity": _check(not open_questions, True, "no unresolved high-impact questions"),
        "route": _check(bool(item.get("complexity")) and bool(item.get("depth")), True, "route and depth assigned"),
        "acceptance": _check(bool(acceptance or chunk_checks), acceptance_required, "executable acceptance criteria"),
        "scope": _check(bool(non_goals or constraints or invariants), scope_required, "non-goals or constraints/invariants"),
        "surfaces": _check(
            bool(surfaces or chunk_paths or (recon_available and item.get("recon"))),
            surfaces_required,
            "affected surfaces mapped",
        ),
        "environment": _check(bool(test_commands), environment_required, "verification/test command known"),
    }

    missing = [
        name for name, check in checks.items()
        if check["required"] and not check["passed"] and name != "ambiguity"
    ]
    blocking = [
        name for name, check in checks.items()
        if check["required"] and not check["passed"]
    ]
    passed_weight = sum(
        CHECK_WEIGHTS.get(name, 1.0) if check["passed"] else 0.0
        for name, check in checks.items()
    )
    total_weight = sum(
        CHECK_WEIGHTS.get(name, 1.0) if check["required"] else OPTIONAL_WEIGHT
        for name, check in checks.items()
    )
    score = round(passed_weight / total_weight, 4) if total_weight else 1.0

    if override:
        action = "dispatch"
        override_used = True
        question = ""
    elif open_questions:
        action = "clarify"
        override_used = False
        question = _missing_question(blocking, open_questions)
    elif missing:
        if recon_available and set(missing).issubset({"surfaces"}):
            action = "enrich_via_recon"
            question = ""
        else:
            action = "clarify"
            question = _missing_question(missing, open_questions)
        override_used = False
    elif blocking or score < threshold:
        action = "clarify"
        override_used = False
        question = _missing_question(blocking or missing, open_questions)
    else:
        action = "dispatch"
        override_used = False
        question = ""

    decision = {
        "action": action,
        "score": score,
        "threshold": threshold,
        "checks": checks,
        "missing": missing,
        "blocking": blocking,
        "question": question,
        "override": override_used,
        "evaluated": True,
    }
    try:
        from distr.core.workflow.queue_metrics import record_event

        record_event(
            "readiness_evaluated",
            decision=action,
            override=override_used,
            score=score,
            work_item_id=item.get("id"),
            altitude=altitude,
            depth=depth,
            missing=list(missing),
        )
    except Exception:
        pass
    return decision


def attach_readiness(work_item: dict[str, Any], decision: dict[str, Any]) -> dict[str, Any]:
    work_item["readiness"] = dict(decision)
    return work_item


# ---------------------------------------------------------------------------
# Pending clarification persistence
# ---------------------------------------------------------------------------
_PENDING_FALLBACK: dict[int, dict[str, Any]] = {}


def save_pending_clarification(
    chat_id: int,
    *,
    request: str,
    question: str,
    surface: str = "orchestrator",
) -> dict[str, Any]:
    pending = {
        "request": str(request or "").strip(),
        "question": str(question or "").strip(),
        "surface": str(surface or "orchestrator"),
    }
    _PENDING_FALLBACK[int(chat_id)] = pending
    try:
        from distr.core.chat import _chat_params
        from distr.core.db import Chat, get_session

        with get_session() as db:
            chat = db.get(Chat, int(chat_id))
            if chat is None:
                return pending
            params = _chat_params(chat.params)
            params["pending_clarification"] = pending
            chat.params = json.dumps(params, ensure_ascii=False, default=str)
            db.commit()
    except Exception:
        pass
    return pending


def pop_pending_clarification(chat_id: int) -> dict[str, Any] | None:
    pending = _PENDING_FALLBACK.pop(int(chat_id), None)
    try:
        from distr.core.chat import _chat_params
        from distr.core.db import Chat, get_session

        with get_session() as db:
            chat = db.get(Chat, int(chat_id))
            if chat is None:
                return pending
            params = _chat_params(chat.params)
            stored = params.pop("pending_clarification", None)
            if stored is not None:
                chat.params = json.dumps(params, ensure_ascii=False, default=str)
                db.commit()
                if isinstance(stored, dict):
                    pending = stored
    except Exception:
        pass
    return pending
