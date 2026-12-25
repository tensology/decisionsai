"""Speculative candidate execution for deep/high-risk chunks.

Runs several attempts for one chunk in isolated git worktrees, evaluates each
against verification and adversarial review, and applies only the selected
passing patch. All candidates share a cost cap; failures discard every worktree
and leave the project untouched.
"""
from __future__ import annotations

import os
from typing import Any, Callable

from distr.core.workflow.adversarial_review import review_chunk, reviewer_required
from distr.core.workflow.chunk_lanes import (
    _git,
    apply_patch,
    capture_chunk_patch,
    create_chunk_worktree,
    is_git_repo,
    remove_chunk_worktree,
)
from distr.core.workflow.chunk_routing import chunk_route_assessment
from distr.core.workflow.chunk_scheduler import record_chunk_evidence, record_chunk_result

DEFAULT_CANDIDATE_COUNT = 2
MAX_CANDIDATE_COUNT = 3
DEFAULT_COST_CAP_USD = 2.0


def candidate_config(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    if settings is None:
        try:
            from distr.core.settings import load_settings_from_db

            settings = load_settings_from_db() or {}
        except Exception:
            settings = {}
    settings = settings if isinstance(settings, dict) else {}
    if settings:
        enabled = bool(settings.get("speculative_candidates_enabled", False))
        count = settings.get("speculative_candidate_count", DEFAULT_CANDIDATE_COUNT)
        cap = settings.get("speculative_cost_cap_usd", DEFAULT_COST_CAP_USD)
    else:
        enabled = False
        count = DEFAULT_CANDIDATE_COUNT
        cap = DEFAULT_COST_CAP_USD
    env_enabled = os.environ.get("DECISIONS_SPECULATIVE_CANDIDATES", "").strip().lower()
    if env_enabled in {"1", "true", "yes", "on"}:
        enabled = True
    elif env_enabled in {"0", "false", "no", "off"}:
        enabled = False
    try:
        count = int(os.environ.get("DECISIONS_SPECULATIVE_CANDIDATE_COUNT", count))
    except (TypeError, ValueError):
        count = DEFAULT_CANDIDATE_COUNT
    try:
        cap = float(os.environ.get("DECISIONS_SPECULATIVE_COST_CAP_USD", cap))
    except (TypeError, ValueError):
        cap = DEFAULT_COST_CAP_USD
    return {
        "enabled": bool(enabled),
        "count": max(1, min(MAX_CANDIDATE_COUNT, count)),
        "max_cost_usd": max(0.0, cap),
    }


def should_speculate(
    work_item: dict[str, Any],
    chunk: dict[str, Any],
    *,
    enabled: bool | None = None,
    force: bool = False,
) -> bool:
    if force:
        return True
    if enabled is None:
        enabled = candidate_config().get("enabled", False)
    if not enabled:
        return False
    if chunk.get("candidates"):
        return False
    depth = str(chunk.get("depth") or work_item.get("depth") or "").lower()
    risk = str(chunk.get("risk") or work_item.get("risk") or "").lower()
    if depth == "surface":
        return False
    return depth == "deep" or risk in {"high", "critical"} or bool(work_item.get("open_questions"))


def run_speculative_candidates(
    work_item: dict[str, Any],
    chunk: dict[str, Any],
    *,
    chat_id: int,
    project_folder: str,
    executor: Callable[[dict[str, Any], str, dict[str, Any]], dict[str, Any]],
    count: int | None = None,
    max_cost_usd: float | None = None,
    candidate_cost_usd: float = 0.0,
    enabled: bool | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Run and evaluate candidates for one chunk, merging only a verified winner."""
    cfg = candidate_config()
    if count is None:
        count = cfg["count"]
    if max_cost_usd is None:
        max_cost_usd = cfg["max_cost_usd"]
    count = max(1, min(MAX_CANDIDATE_COUNT, int(count)))
    if not should_speculate(work_item, chunk, enabled=enabled, force=force):
        return {"ran": False, "reason": "not_eligible", "candidates": []}
    try:
        from distr.core.trust.budget import can_afford, record_work_item_cost

        if not can_afford(work_item, 0.0):
            return {"ran": False, "reason": "budget_exhausted", "candidates": []}
    except Exception:
        record_work_item_cost = None
    if not is_git_repo(project_folder):
        return {"ran": False, "reason": "not_a_git_repo", "candidates": []}
    status = _git(project_folder, "status", "--porcelain", check=False)
    if status.returncode != 0 or status.stdout.strip():
        return {"ran": False, "reason": "project working tree is not clean", "candidates": []}

    chunk_id = str(chunk.get("id") or "chunk")
    candidates: list[dict[str, Any]] = []
    worktrees: list[str] = []
    patches: dict[int, str] = {}
    spent = 0.0
    stopped_by_cost = False
    try:
        for index in range(count):
            if max_cost_usd is not None and index > 0 and spent + max(0.0, candidate_cost_usd) > max_cost_usd:
                stopped_by_cost = True
                break
            try:
                if record_work_item_cost is not None and index > 0 and not can_afford(work_item, max(0.0, candidate_cost_usd)):
                    stopped_by_cost = True
                    break
            except Exception:
                pass
            attempt = dict(chunk)
            attempt["candidate_index"] = index
            assessment = chunk_route_assessment(work_item, attempt)
            try:
                wt = create_chunk_worktree(project_folder, int(chat_id), f"{chunk_id}-cand-{index}")
            except Exception as exc:
                candidates.append({
                    "index": index, "passed": False, "selected": False,
                    "error": f"worktree prepare failed: {exc}", "summary": "",
                    "verification": {"status": "not_run", "checks": []},
                    "review": {"passed": False, "defects": ["worktree prepare failed"]},
                    "cost_usd": max(0.0, candidate_cost_usd),
                })
                spent += max(0.0, candidate_cost_usd)
                try:
                    if record_work_item_cost is not None:
                        record_work_item_cost(work_item, max(0.0, candidate_cost_usd), reason=f"candidate {index}", source="speculative")
                except Exception:
                    pass
                continue
            worktrees.append(wt["path"])
            try:
                raw = executor(attempt, wt["path"], assessment) or {}
            except Exception as exc:
                raw = {"passed": False, "error": str(exc), "summary": ""}
            raw = raw if isinstance(raw, dict) else {"passed": False, "error": "invalid executor result"}
            passed = bool(raw.get("passed"))
            verification = raw.get("verification") if isinstance(raw.get("verification"), dict) else {"status": "not_run", "checks": []}
            result = {
                "passed": passed,
                "summary": str(raw.get("summary") or "")[:2000],
                "error": str(raw.get("error") or "")[:2000],
                "verification": verification,
                "changed_paths": raw.get("changed_paths"),
            }
            independent = None
            try:
                from distr.core.trust.verifier import run_independent_verification, verifier_active

                if verifier_active() and passed:
                    independent = run_independent_verification(
                        work_item, attempt,
                        project_root=wt["path"],
                        changed_paths=raw.get("changed_paths") or [],
                    )
            except Exception:
                independent = None
            receipt = review_chunk(
                work_item, attempt,
                result=result,
                verification=verification,
                evidence=raw.get("evidence") if isinstance(raw.get("evidence"), list) else [],
                changed_paths=raw.get("changed_paths"),
                reviewer="candidate_reviewer",
                independent_verification=independent,
            )
            final_passed = bool(passed and receipt.get("passed") and (independent is None or independent.get("passed") is True))
            if independent is not None:
                attempt["independent_verification"] = independent
            patch = capture_chunk_patch(wt["path"]) if final_passed else ""
            if final_passed:
                patches[index] = patch
            route = route_summary(assessment)
            candidates.append({
                "index": index,
                "passed": final_passed,
                "selected": False,
                "summary": result["summary"],
                "error": result["error"] or ("; ".join(receipt.get("defects") or []) if not final_passed else ""),
                "verification": verification,
                "review": receipt,
                "route": route,
                "cost_usd": max(0.0, candidate_cost_usd),
            })
            spent += max(0.0, candidate_cost_usd)
            try:
                if record_work_item_cost is not None:
                    record_work_item_cost(work_item, max(0.0, candidate_cost_usd), reason=f"candidate {index}", source="speculative")
            except Exception:
                pass
    finally:
        for path in worktrees:
            remove_chunk_worktree(project_folder, path)

    selected = next((c for c in candidates if c.get("passed")), None)
    merged = False
    merge_error = ""
    if selected is not None:
        patch = patches.get(int(selected["index"]), "")
        applied = apply_patch(project_folder, patch)
        if applied.get("ok"):
            merged = True
            selected["selected"] = True
        else:
            merge_error = str(applied.get("error") or "patch failed")
            selected["passed"] = False
            selected["error"] = merge_error
            # Try the next passing candidate if the first winner could not be applied.
            selected = next((c for c in candidates if c.get("passed")), None)
            if selected is not None:
                applied = apply_patch(project_folder, patches.get(int(selected["index"]), ""))
                if applied.get("ok"):
                    merged = True
                    selected["selected"] = True
                else:
                    merge_error = str(applied.get("error") or "patch failed")
                    selected = None
                    merged = False

    chunk["candidates"] = candidates
    chunk["speculation"] = {
        "ran": True,
        "selected_index": selected.get("index") if selected is not None else None,
        "merged": merged,
        "stopped_by_cost": stopped_by_cost,
        "cost_usd": round(spent, 6),
        "max_cost_usd": max_cost_usd,
    }
    if selected is not None and merged:
        selected_verification = selected.get("verification") if isinstance(selected.get("verification"), dict) else None
        selected_evidence = record_chunk_evidence(
            work_item, chunk, passed=True, verification=selected_verification,
        )
        record_chunk_result(
            work_item, chunk_id, passed=True,
            summary=str(selected.get("summary") or "speculative candidate passed"),
            evidence=selected_evidence,
            verification=selected_verification,
        )
        chunk["candidates"] = candidates
        chunk["speculation"] = {
            "ran": True,
            "selected_index": selected.get("index"),
            "merged": True,
            "stopped_by_cost": stopped_by_cost,
            "cost_usd": round(spent, 6),
            "max_cost_usd": max_cost_usd,
        }
    else:
        reason = merge_error or "all speculative candidates failed"
        record_chunk_result(
            work_item, chunk_id, passed=False,
            summary="Speculative candidates did not produce a verified change.",
            error=reason,
        )
        chunk["candidates"] = candidates
        chunk["speculation"] = {
            "ran": True,
            "selected_index": None,
            "merged": False,
            "stopped_by_cost": stopped_by_cost,
            "cost_usd": round(spent, 6),
            "max_cost_usd": max_cost_usd,
            "reason": reason,
        }

    try:
        from distr.core.workflow.queue_metrics import record_event

        for candidate in candidates:
            record_event(
                "candidate_evaluated",
                passed=bool(candidate.get("passed")),
                selected=bool(candidate.get("selected")),
                cost_usd=float(candidate.get("cost_usd") or 0.0),
                work_item_id=work_item.get("id"),
                chunk_id=chunk_id,
                candidate_index=candidate.get("index"),
                depth=chunk.get("depth") or work_item.get("depth"),
                risk=chunk.get("risk") or work_item.get("risk"),
            )
    except Exception:
        pass

    return {
        "ran": True,
        "candidates": candidates,
        "selected_index": selected.get("index") if selected is not None else None,
        "merged": merged,
        "stopped_by_cost": stopped_by_cost,
        "cost_usd": round(spent, 6),
        "merge_gate": evaluate_gate(work_item),
        "reason": "" if merged else (merge_error or "all speculative candidates failed"),
    }


def route_summary(assessment: dict[str, Any]) -> dict[str, Any]:
    assessment = assessment if isinstance(assessment, dict) else {}
    route = assessment.get("route") if isinstance(assessment.get("route"), dict) else {}
    return {
        "tier": assessment.get("complexity") or "",
        "backend": route.get("backend") or "",
        "provider": route.get("model_provider") or route.get("provider") or "",
        "model": route.get("model") or "",
    }


def evaluate_gate(work_item: dict[str, Any]) -> dict[str, Any]:
    from distr.core.workflow.chunk_scheduler import evaluate_merge_gate

    return evaluate_merge_gate(work_item)
