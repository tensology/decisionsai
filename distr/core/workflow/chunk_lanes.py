"""Parallel isolated chunk execution in detached git worktrees with evidence-gated merge."""
from __future__ import annotations

import concurrent.futures
import os
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Any, Callable

from distr.core.workflow.chunk_scheduler import (
    claim_parallel_chunks,
    evaluate_merge_gate,
    record_chunk_evidence,
    record_chunk_result,
    _chunks,
    _paths_overlap,
    _chunk_paths,
)


def _clean_git_env() -> dict[str, str]:
    env = os.environ.copy()
    for name in (
        "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    ):
        env.pop(name, None)
    return env


def _git(cwd: str | Path, *args: str, check: bool = True, timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=_clean_git_env(),
        check=check,
    )


def is_git_repo(folder: str) -> bool:
    if not folder or not Path(folder).is_dir():
        return False
    try:
        result = _git(folder, "rev-parse", "--is-inside-work-tree", check=False, timeout=5)
        return result.returncode == 0 and result.stdout.strip().lower() == "true"
    except Exception:
        return False


def worktrees_root() -> Path:
    explicit = os.environ.get("DECISIONS_WORKTREES_DIR", "").strip()
    return Path(explicit).expanduser() if explicit else Path.home() / ".decisions" / "worktrees"


def create_chunk_worktree(project_folder: str, chat_id: int, chunk_id: str, *, base_patches: list[str] | None = None) -> dict[str, str]:
    root = worktrees_root() / str(int(chat_id)) / f"chunk-{chunk_id}-{uuid.uuid4().hex[:6]}"
    root.parent.mkdir(parents=True, exist_ok=True)
    _git(project_folder, "worktree", "add", "--detach", str(root), "HEAD")
    applied_base = False
    for patch in base_patches or []:
        if patch and patch.strip():
            result = apply_patch(str(root), patch)
            if not result.get("ok"):
                remove_chunk_worktree(project_folder, str(root))
                raise ValueError(f"Could not apply dependency patch to chunk worktree: {result.get('error')}")
            applied_base = True
    if applied_base:
        _git(root, "add", "-A", check=False)
        _git(
            root, "-c", "user.name=DecisionsAI", "-c", "user.email=decisions@local",
            "commit", "-q", "--no-verify", "-m", "chunk base",
            check=False, timeout=30,
        )
    return {"path": str(root), "chunk_id": chunk_id}


def capture_chunk_patch(worktree_path: str) -> str:
    _git(worktree_path, "add", "-A")
    result = _git(worktree_path, "diff", "--cached", "--binary", "HEAD", check=False)
    return result.stdout if result.returncode == 0 else ""


def apply_patch(target_folder: str, patch_text: str) -> dict[str, Any]:
    if not patch_text or not patch_text.strip():
        return {"ok": True, "error": ""}
    handle, path = tempfile.mkstemp(suffix=".patch", prefix="chunk-")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(patch_text)
        check = _git(target_folder, "apply", "--check", path, check=False)
        if check.returncode != 0:
            return {"ok": False, "error": (check.stderr or check.stdout or "patch does not apply").strip()[:1000]}
        applied = _git(target_folder, "apply", path, check=False)
        if applied.returncode != 0:
            return {"ok": False, "error": (applied.stderr or applied.stdout or "patch failed").strip()[:1000]}
        return {"ok": True, "error": ""}
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def remove_chunk_worktree(project_folder: str, worktree_path: str) -> None:
    if not worktree_path:
        return
    if project_folder and Path(project_folder).is_dir():
        _git(project_folder, "worktree", "remove", "--force", worktree_path, check=False)
    shutil.rmtree(worktree_path, ignore_errors=True)


def _reset_chunk_pending(chunk: dict[str, Any]) -> None:
    chunk["status"] = "pending"
    chunk.pop("worker_id", None)


def patch_paths(patch_text: str) -> list[str]:
    """Project-relative paths changed by a binary git patch."""
    import re

    paths: list[str] = []
    for match in re.finditer(r"^diff --git a/(.+?) b/(.+?)$", str(patch_text or ""), re.M):
        for raw in (match.group(2), match.group(1)):
            path = raw.strip()
            if path and path != "/dev/null" and path not in paths:
                paths.append(path)
    return paths


def run_parallel_chunks(
    work_item: dict[str, Any],
    *,
    project_folder: str,
    chat_id: int,
    executor: Callable[[dict[str, Any], str, dict[str, Any]], dict[str, Any]],
    worker_id: str = "parallel_lane",
    max_workers: int = 2,
    max_waves: int = 6,
) -> dict[str, Any]:
    """Run ready disjoint chunks concurrently in worktrees, merge on evidence.

    ``executor(chunk, worktree_path, route_assessment)`` returns a dict with
    ``passed``, ``summary``, ``error`` and optional ``verification``.
    """
    from distr.core.workflow.chunk_routing import chunk_route_assessment
    from distr.core.workflow.chunk_scheduler import find_chunk

    outcome: dict[str, Any] = {
        "waves": [],
        "ran": [],
        "merged": [],
        "conflicts": [],
        "reason": "",
        "merge_gate": None,
    }
    if not is_git_repo(project_folder):
        outcome["reason"] = "project folder is not a git repository"
        return outcome
    status = _git(project_folder, "status", "--porcelain", check=False)
    if status.returncode != 0 or status.stdout.strip():
        outcome["reason"] = "project working tree is not clean"
        return outcome

    merged_patches: list[str] = []
    for wave_index in range(max(1, int(max_waves))):
        chunks = claim_parallel_chunks(work_item, worker_id=worker_id, max_workers=max_workers)
        if not chunks:
            break
        worktrees: dict[str, str] = {}
        try:
            for chunk in chunks:
                cid = str(chunk.get("id") or "")
                worktrees[cid] = create_chunk_worktree(project_folder, chat_id, cid, base_patches=merged_patches)["path"]
        except Exception as exc:
            for path in worktrees.values():
                remove_chunk_worktree(project_folder, path)
            for chunk in chunks:
                _reset_chunk_pending(chunk)
            outcome["reason"] = f"worktree_prepare_failed: {exc}"
            return outcome

        results: dict[str, dict[str, Any]] = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(chunks))) as pool:
            future_map = {}
            for chunk in chunks:
                cid = str(chunk.get("id") or "")
                assessment = chunk_route_assessment(work_item, chunk)
                future_map[pool.submit(executor, chunk, worktrees[cid], assessment)] = chunk
            for future in concurrent.futures.as_completed(future_map):
                chunk = future_map[future]
                cid = str(chunk.get("id") or "")
                try:
                    results[cid] = dict(future.result() or {})
                except Exception as exc:
                    results[cid] = {"passed": False, "error": str(exc), "summary": ""}

        all_passed = all(bool((results.get(str(chunk.get("id") or "")) or {}).get("passed")) for chunk in chunks)
        if not all_passed:
            for chunk in chunks:
                cid = str(chunk.get("id") or "")
                res = results.get(cid) or {}
                if res.get("passed"):
                    _reset_chunk_pending(chunk)
                else:
                    record_chunk_result(
                        work_item, cid, passed=False,
                        summary=str(res.get("summary") or ""), error=str(res.get("error") or "chunk failed"),
                    )
                remove_chunk_worktree(project_folder, worktrees.get(cid, ""))
            outcome["waves"].append({"wave": wave_index, "chunks": [str(c.get("id")) for c in chunks], "merged": []})
            outcome["merge_gate"] = evaluate_merge_gate(work_item)
            return outcome

        # Review deep/high-risk results before applying any patch to the project.
        review_blocked: dict[str, list[str]] = {}
        try:
            from distr.core.workflow.adversarial_review import review_chunk, reviewer_required

            for chunk in chunks:
                cid = str(chunk.get("id") or "")
                if not reviewer_required(work_item, chunk):
                    continue
                res = results.get(cid) or {}
                receipt = review_chunk(
                    work_item, chunk,
                    result={"passed": True, "summary": res.get("summary") or "", "error": res.get("error") or ""},
                    verification=res.get("verification") if isinstance(res.get("verification"), dict) else None,
                    evidence=res.get("evidence") if isinstance(res.get("evidence"), list) else [],
                    changed_paths=res.get("changed_paths"),
                )
                chunk["review"] = receipt
                if not receipt.get("passed"):
                    review_blocked[cid] = list(receipt.get("defects") or ["adversarial review failed"])
        except Exception:
            review_blocked = {}
        if review_blocked:
            for chunk in chunks:
                cid = str(chunk.get("id") or "")
                if cid in review_blocked:
                    record_chunk_result(
                        work_item, cid, passed=False,
                        summary=str((results.get(cid) or {}).get("summary") or ""),
                        error="; ".join(review_blocked[cid]),
                    )
                else:
                    _reset_chunk_pending(chunk)
                remove_chunk_worktree(project_folder, worktrees.get(cid, ""))
            outcome["waves"].append({"wave": wave_index, "chunks": [str(c.get("id")) for c in chunks], "merged": []})
            outcome["merge_gate"] = evaluate_merge_gate(work_item)
            return outcome

        patches = {cid: capture_chunk_patch(path) for cid, path in worktrees.items()}
        wave_paths = {cid: patch_paths(patch) for cid, patch in patches.items()}
        verification_blocked: dict[str, list[str]] = {}
        try:
            from distr.core.trust.verifier import run_independent_verification, verifier_active

            if verifier_active():
                for chunk in chunks:
                    cid = str(chunk.get("id") or "")
                    independent = run_independent_verification(
                        work_item, chunk,
                        project_root=worktrees[cid],
                        changed_paths=wave_paths.get(cid) or [],
                    )
                    chunk["independent_verification"] = independent
                    if independent.get("passed") is not True:
                        verification_blocked[cid] = list(independent.get("defects") or ["independent verification failed"])
        except Exception:
            verification_blocked = {}
        if verification_blocked:
            for chunk in chunks:
                cid = str(chunk.get("id") or "")
                if cid in verification_blocked:
                    record_chunk_result(
                        work_item, cid, passed=False,
                        summary=str((results.get(cid) or {}).get("summary") or ""),
                        error="; ".join(verification_blocked[cid]),
                    )
                else:
                    _reset_chunk_pending(chunk)
                remove_chunk_worktree(project_folder, worktrees.get(cid, ""))
            work_item["state"] = "blocked"
            outcome["reason"] = "; ".join(
                defect for defects in verification_blocked.values() for defect in defects
            )[:1000]
            outcome["waves"].append({"wave": wave_index, "chunks": [str(c.get("id")) for c in chunks], "merged": []})
            outcome["merge_gate"] = evaluate_merge_gate(work_item)
            return outcome
        try:
            from distr.core.trust.capabilities import CapabilityDenied, require_capability
            from distr.core.trust.gate import PolicyDenied, trust_kernel_mode
            from distr.core.workflow.canonical_execution import authorize_work_item

            gate = authorize_work_item(
                work_item, action="merge_chunks", entry_point="chunk_lanes.run_parallel_chunks",
            )["gate"]
            if trust_kernel_mode() == "enforce":
                token = gate.get("token")
                for cid, paths in wave_paths.items():
                    for rel in paths:
                        require_capability(token, "write", path=rel)
        except (PolicyDenied, CapabilityDenied) as exc:
            for chunk in chunks:
                _reset_chunk_pending(chunk)
            for path in worktrees.values():
                remove_chunk_worktree(project_folder, path)
            work_item["state"] = "blocked"
            work_item["blocked_reason"] = str(exc)
            outcome["reason"] = str(exc)
            outcome["waves"].append({"wave": wave_index, "chunks": [str(c.get("id")) for c in chunks], "merged": []})
            outcome["merge_gate"] = evaluate_merge_gate(work_item)
            return outcome
        wave_applied: list[str] = []
        conflict = None
        for chunk in chunks:
            cid = str(chunk.get("id") or "")
            patch = patches.get(cid) or ""
            if not patch.strip():
                wave_applied.append(cid)
                continue
            applied = apply_patch(project_folder, patch)
            if not applied.get("ok"):
                conflict = {"chunk_id": cid, "error": applied.get("error") or "merge conflict"}
                break
            wave_applied.append(cid)
            merged_patches.append(patch)
        for path in worktrees.values():
            remove_chunk_worktree(project_folder, path)
        if conflict is not None:
            outcome["conflicts"].append(conflict)
            for chunk in chunks:
                cid = str(chunk.get("id") or "")
                if cid == conflict["chunk_id"]:
                    record_chunk_result(work_item, cid, passed=False, error=conflict["error"], summary="merge conflict")
                elif cid in wave_applied:
                    _reset_chunk_pending(chunk)
            outcome["waves"].append({"wave": wave_index, "chunks": [str(c.get("id")) for c in chunks], "merged": wave_applied})
            outcome["merge_gate"] = evaluate_merge_gate(work_item)
            return outcome

        for chunk in chunks:
            cid = str(chunk.get("id") or "")
            res = results.get(cid) or {}
            recorded = record_chunk_evidence(
                work_item, chunk, passed=True, verification=res.get("verification") if isinstance(res.get("verification"), dict) else None,
            )
            changed = list(wave_paths.get(cid) or [])
            for rel in (res.get("changed_paths") or []):
                if str(rel) and str(rel) not in changed:
                    changed.append(str(rel))
            record_chunk_result(
                work_item, cid, passed=True,
                summary=str(res.get("summary") or ""), evidence=recorded,
                verification=res.get("verification") if isinstance(res.get("verification"), dict) else None,
                changed_paths=changed,
            )
        outcome["waves"].append({"wave": wave_index, "chunks": [str(c.get("id")) for c in chunks], "merged": wave_applied})
        outcome["ran"].extend(str(c.get("id")) for c in chunks)
        outcome["merged"].extend(wave_applied)

    outcome["merge_gate"] = evaluate_merge_gate(work_item)
    return outcome
