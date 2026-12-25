"""Real per-chunk worker executor for parallel WorkItem lanes."""
from __future__ import annotations

import re
from typing import Any, Callable

from distr.core.workflow.chunk_lanes import run_parallel_chunks
from distr.core.workflow.subagent_runtime import execute_chunk_worker

_PASS_RE = re.compile(r"\b(?:pass(?:ed|ing)?|ok|green|success(?:ful)?)\b", re.I)
_FAIL_RE = re.compile(r"\b(?:fail(?:ed|ing|ure)?|error|broken)\b", re.I)


def chunk_instruction(chunk: dict[str, Any]) -> str:
    """Instruction for one chunk worker: only this chunk's goal + acceptance."""
    lines = [
        "Implement only this assigned chunk. Stay inside the provided working directory and its allowed paths.",
        "",
        f"Step: {str(chunk.get('title') or chunk.get('goal') or '').strip()}",
        f"Goal: {str(chunk.get('goal') or chunk.get('title') or '').strip()}",
    ]
    paths = [str(path) for path in (chunk.get("allowed_paths") or []) if str(path).strip()]
    if paths:
        lines.extend(["", "Allowed paths:"] + [f"- {path}" for path in paths])
    checks = [str(item) for item in (chunk.get("checks") or []) if str(item).strip()]
    if checks:
        lines.extend(["", "Acceptance checks:"] + [f"- {item}" for item in checks])
    depth = str(chunk.get("depth") or "").strip()
    if depth:
        lines.append(f"\nRequired depth: {depth}")
    non_goals = [str(item) for item in (chunk.get("non_goals") or []) if str(item).strip()]
    if non_goals:
        lines.extend(["", "Non-goals:"] + [f"- {item}" for item in non_goals])
    invariants = [str(item) for item in (chunk.get("invariants") or []) if str(item).strip()]
    if invariants:
        lines.extend(["", "Invariants:"] + [f"- {item}" for item in invariants])
    context = str(chunk.get("context_summary") or "").strip()
    if context:
        lines.extend(["", context])
    checklist = [str(item) for item in (chunk.get("depth_checklist") or []) if str(item).strip()]
    if checklist:
        lines.extend(["", "Depth checklist:"] + [f"- {item}" for item in checklist])
    return "\n".join(lines).strip()


def route_from_assessment(assessment: dict[str, Any]) -> dict[str, str]:
    assessment = assessment if isinstance(assessment, dict) else {}
    route = assessment.get("route") if isinstance(assessment.get("route"), dict) else {}
    backend = str(route.get("backend") or "pi").strip().lower()
    model_name = str(route.get("model") or "auto").strip() or "auto"
    provider = str(route.get("model_provider") or "").strip().lower()
    if not provider:
        if backend == "codex":
            provider = "openai"
        elif backend == "claude_code":
            provider = "anthropic"
        elif backend == "cursor":
            provider = "cursor"
        elif backend == "pi":
            provider = "openrouter" if model_name.lower().endswith(":free") or "/" in model_name else "ollama"
    return {
        "complexity": str(assessment.get("complexity") or "medium"),
        "backend": backend,
        "provider": provider,
        "model_name": model_name,
    }


def verification_from_result(result: dict[str, Any]) -> dict[str, Any]:
    """Derive verification only from a structured Tests run report (never fabricated)."""
    if not isinstance(result, dict):
        return {"status": "not_run", "checks": []}
    output = str(result.get("output") or result.get("summary") or "")
    try:
        from distr.core.workflow.step_iteration import parse_harness_step_report

        parsed = parse_harness_step_report(output) or {}
    except Exception:
        parsed = {}
    tests_run = str(parsed.get("tests_run") or "").strip()
    if not tests_run or tests_run.lower() in {"none", "n/a", "na", "-", "nil"}:
        return {"status": "not_run", "checks": []}
    ok = bool(result.get("ok", True))
    failed = bool(_FAIL_RE.search(tests_run)) or not ok
    passed = bool(_PASS_RE.search(tests_run)) and not failed
    status = "passed" if passed else "failed" if failed else "unknown"
    return {"status": status, "checks": [{"check": tests_run[:500], "status": status}]}


def make_chunk_executor(*, chat_id: int, project_id: int | None = None, read_only: bool = False) -> Callable[..., dict[str, Any]]:
    """Executor for run_parallel_chunks that calls the real Development worker runtime."""

    def execute(chunk: dict[str, Any], worktree_path: str, assessment: dict[str, Any]) -> dict[str, Any]:
        route = route_from_assessment(assessment)
        result = execute_chunk_worker(
            int(chat_id),
            project_id=project_id,
            instruction=chunk_instruction(chunk),
            route=route,
            working_dir=str(worktree_path),
            read_only=bool(read_only),
        )
        result = result if isinstance(result, dict) else {"ok": False, "error": "worker returned no result"}
        ok = bool(result.get("ok", False))
        return {
            "passed": ok,
            "summary": str(result.get("summary") or result.get("output") or "")[:2000],
            "error": "" if ok else str(result.get("error") or result.get("summary") or "chunk worker failed")[:2000],
            "verification": verification_from_result(result),
            "worker": {
                "backend": route["backend"],
                "provider": route["provider"],
                "model": route["model_name"],
                "complexity": route["complexity"],
            },
        }

    return execute


def run_parallel_work_item(
    work_item: dict[str, Any],
    *,
    chat_id: int,
    project_folder: str,
    project_id: int | None = None,
    max_workers: int = 2,
    executor: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Execute a WorkItem's ready disjoint chunks through real worktree lanes."""
    runner = executor or make_chunk_executor(chat_id=chat_id, project_id=project_id)
    return run_parallel_chunks(
        work_item,
        project_folder=project_folder,
        chat_id=int(chat_id),
        executor=runner,
        max_workers=max_workers,
    )


def run_ready_parallel_chunks(
    work_item: dict[str, Any],
    *,
    chat_id: int,
    command_id: int | None = None,
    max_workers: int = 2,
) -> dict[str, Any] | None:
    """Run ready disjoint chunks automatically; None means fall back to the serial queue."""
    from distr.core.workflow.chunk_scheduler import ready_parallel_chunks, save_work_item

    ready = ready_parallel_chunks(work_item, max_workers=max_workers)
    if len(ready) < 2:
        return None
    project_id = work_item.get("project_id")
    if project_id is None:
        try:
            from distr.core.db import Chat, get_session

            with get_session() as db:
                chat = db.get(Chat, int(chat_id))
                project_id = int(chat.project_id) if chat is not None and chat.project_id is not None else None
        except Exception:
            project_id = None
    if project_id is None:
        return None
    try:
        from distr.core.db import get_session
        from distr.core.db.projects import Project

        with get_session() as db:
            project = db.get(Project, int(project_id))
            project_folder = str(getattr(project, "folder_location", "") or "").strip()
    except Exception:
        project_folder = ""
    if not project_folder:
        return None
    outcome = run_parallel_work_item(
        work_item,
        chat_id=int(chat_id),
        project_folder=project_folder,
        project_id=int(project_id),
        max_workers=max_workers,
    )
    if outcome.get("reason"):
        return None
    if command_id is not None:
        save_work_item(int(command_id), work_item)
    return outcome


def start_parallel_work_item_if_ready(
    chat_id: int,
    command_id: int,
    work_item: dict[str, Any],
    *,
    max_workers: int = 2,
) -> dict[str, Any] | None:
    """Launch a fresh WorkItem's multiple ready disjoint chunks in background lanes."""
    import threading

    from distr.core.workflow.chunk_lanes import _git, is_git_repo
    from distr.core.workflow.chunk_scheduler import (
        chunk_prompt,
        claim_next_chunk,
        evaluate_merge_gate,
        ready_parallel_chunks,
        save_work_item,
    )

    if len(ready_parallel_chunks(work_item, max_workers=max_workers)) < 2:
        return None
    project_id = work_item.get("project_id")
    if project_id is None:
        try:
            from distr.core.db import Chat, get_session

            with get_session() as db:
                chat = db.get(Chat, int(chat_id))
                project_id = int(chat.project_id) if chat is not None and chat.project_id is not None else None
        except Exception:
            project_id = None
    if project_id is None:
        return None
    try:
        from distr.core.db import get_session
        from distr.core.db.projects import Project

        with get_session() as db:
            project = db.get(Project, int(project_id))
            project_folder = str(getattr(project, "folder_location", "") or "").strip()
    except Exception:
        project_folder = ""
    if not project_folder or not is_git_repo(project_folder):
        return None
    try:
        status = _git(project_folder, "status", "--porcelain", check=False)
        if status.returncode != 0 or status.stdout.strip():
            return None
    except Exception:
        return None

    from distr.core.chat import ChatService

    turn_id = ChatService.add_user_message(
        int(chat_id),
        str(work_item.get("goal") or work_item.get("title") or "Parallel work item"),
    )

    def _run() -> None:
        from distr.core.chat_turns import complete_turn, terminal_turn
        from distr.core.workflow.development_control import enqueue_command

        try:
            outcome = run_parallel_work_item(
                work_item,
                chat_id=int(chat_id),
                project_folder=project_folder,
                project_id=int(project_id),
                max_workers=max_workers,
            )
            save_work_item(int(command_id), work_item)
            next_chunk = claim_next_chunk(work_item)
            if next_chunk is not None:
                save_work_item(int(command_id), work_item)
                enqueue_command(
                    int(chat_id),
                    chunk_prompt(work_item, next_chunk),
                    source="work_item_scheduler",
                    source_ref=str(work_item.get("id") or ""),
                    command_type="followup",
                    metadata={"work_item": work_item, "work_item_chunk_id": next_chunk["id"]},
                )
            gate = evaluate_merge_gate(work_item)
            save_work_item(int(command_id), work_item)
            summary = f"Parallel chunks finished: {work_item.get('state') or 'updated'}."
            if work_item.get("state") != "done" and gate.get("missing_evidence"):
                summary += " Evidence still needed: " + "; ".join(gate["missing_evidence"][:4]) + "."
            complete_turn(int(chat_id), turn_id=turn_id, display_text=summary)
            if next_chunk is not None:
                from distr.core.workflow.development_harness import _start_next_queued_instruction

                _start_next_queued_instruction(int(chat_id))
        except Exception as exc:
            try:
                terminal_turn(int(chat_id), "turn_failed", turn_id=turn_id, summary=str(exc)[:300])
            except Exception:
                pass
        finally:
            try:
                from distr.gui.web.workflow_events import increment_workflow_updated

                increment_workflow_updated()
            except Exception:
                pass

    thread = threading.Thread(target=_run, name=f"work-item-parallel-{chat_id}-{work_item.get('id') or command_id}", daemon=True)
    thread.start()
    return {
        "started": True,
        "parallel": True,
        "turn_id": turn_id,
        "chunks": [str(chunk.get("id") or "") for chunk in ready_parallel_chunks(work_item, max_workers=max_workers)],
    }


def start_speculative_work_item_if_ready(
    chat_id: int,
    command_id: int,
    work_item: dict[str, Any],
) -> dict[str, Any] | None:
    """Launch a deep/high-risk serial chunk as speculative worktree candidates."""
    import threading

    from distr.core.workflow.chunk_candidates import (
        candidate_config,
        run_speculative_candidates,
        should_speculate,
    )
    from distr.core.workflow.chunk_lanes import _git, is_git_repo
    from distr.core.workflow.chunk_scheduler import (
        _chunks,
        _record_work_item_started,
        chunk_prompt,
        claim_next_chunk,
        evaluate_merge_gate,
        ready_parallel_chunks,
        save_work_item,
    )

    cfg = candidate_config()
    if not cfg.get("enabled"):
        return None
    # Multi-chunk disjoint parallel work keeps its lane path; candidates are
    # for a single deep/high-risk chunk (or the next serial chunk).
    if len(ready_parallel_chunks(work_item, max_workers=2)) >= 2:
        return None
    chunks = _chunks(work_item)
    by_id = {str(c.get("id") or ""): c for c in chunks}
    ready_chunk = None
    for chunk in chunks:
        if str(chunk.get("status") or "pending") != "pending":
            continue
        deps = [str(dep) for dep in (chunk.get("depends_on") or []) if str(dep)]
        if any(str((by_id.get(dep) or {}).get("status") or "") not in {"passed", "skipped"} for dep in deps):
            continue
        ready_chunk = chunk
        break
    if ready_chunk is None or not should_speculate(work_item, ready_chunk, enabled=True, force=False):
        return None
    project_id = work_item.get("project_id")
    if project_id is None:
        try:
            from distr.core.db import Chat, get_session

            with get_session() as db:
                chat = db.get(Chat, int(chat_id))
                project_id = int(chat.project_id) if chat is not None and chat.project_id is not None else None
        except Exception:
            project_id = None
    if project_id is None:
        return None
    try:
        from distr.core.db import get_session
        from distr.core.db.projects import Project

        with get_session() as db:
            project = db.get(Project, int(project_id))
            project_folder = str(getattr(project, "folder_location", "") or "").strip()
    except Exception:
        project_folder = ""
    if not project_folder or not is_git_repo(project_folder):
        return None
    try:
        status = _git(project_folder, "status", "--porcelain", check=False)
        if status.returncode != 0 or status.stdout.strip():
            return None
    except Exception:
        return None

    from distr.core.chat import ChatService

    turn_id = ChatService.add_user_message(
        int(chat_id),
        str(work_item.get("goal") or work_item.get("title") or "Speculative work item"),
    )
    chunk_id = str(ready_chunk.get("id") or "")

    def _run() -> None:
        from distr.core.chat_turns import complete_turn, terminal_turn
        from distr.core.workflow.development_control import enqueue_command

        try:
            chunk = claim_next_chunk(work_item, worker_id="speculative")
            if chunk is None:
                terminal_turn(int(chat_id), "turn_failed", turn_id=turn_id, summary="No ready chunk for speculation.")
                return
            _record_work_item_started(work_item)
            executor = make_chunk_executor(chat_id=int(chat_id), project_id=int(project_id))
            outcome = run_speculative_candidates(
                work_item, chunk,
                chat_id=int(chat_id),
                project_folder=project_folder,
                executor=executor,
                count=cfg.get("count"),
                max_cost_usd=cfg.get("max_cost_usd"),
                enabled=True,
            )
            save_work_item(int(command_id), work_item)
            next_chunk = claim_next_chunk(work_item)
            if next_chunk is not None:
                save_work_item(int(command_id), work_item)
                enqueue_command(
                    int(chat_id),
                    chunk_prompt(work_item, next_chunk),
                    source="work_item_scheduler",
                    source_ref=str(work_item.get("id") or ""),
                    command_type="followup",
                    metadata={"work_item": work_item, "work_item_chunk_id": next_chunk["id"]},
                )
            gate = evaluate_merge_gate(work_item)
            save_work_item(int(command_id), work_item)
            if outcome.get("merged"):
                summary = (
                    f"Speculative chunk passed candidate #{int(outcome.get('selected_index') or 0) + 1} "
                    f"and merged ({work_item.get('state') or 'updated'})."
                )
            else:
                summary = f"Speculative candidates failed: {outcome.get('reason') or 'no verified candidate'}."
            if work_item.get("state") != "done" and gate.get("missing_evidence"):
                summary += " Evidence still needed: " + "; ".join(gate["missing_evidence"][:4]) + "."
            complete_turn(int(chat_id), turn_id=turn_id, display_text=summary)
            if next_chunk is not None:
                from distr.core.workflow.development_harness import _start_next_queued_instruction

                _start_next_queued_instruction(int(chat_id))
        except Exception as exc:
            try:
                terminal_turn(int(chat_id), "turn_failed", turn_id=turn_id, summary=str(exc)[:300])
            except Exception:
                pass
        finally:
            try:
                from distr.gui.web.workflow_events import increment_workflow_updated

                increment_workflow_updated()
            except Exception:
                pass

    thread = threading.Thread(
        target=_run,
        name=f"work-item-speculative-{chat_id}-{work_item.get('id') or command_id}",
        daemon=True,
    )
    thread.start()
    return {
        "started": True,
        "speculative": True,
        "turn_id": turn_id,
        "chunk_id": chunk_id,
    }
