"""Cross-harness delegate_task and visual_verify tools for Development agents."""

from __future__ import annotations

import asyncio
import os
from typing import Any

MAX_DELEGATION_DEPTH = 2
_DELEGATION_DEPTH_ENV = "DECISIONS_DELEGATION_DEPTH"

# Google's Antigravity FAQ prohibits routing third-party harnesses through a
# consumer Antigravity login. Cross-harness delegation into antigravity is blocked;
# use Gemini API key routes or standalone user-initiated agy runs instead.
_DISALLOWED_DELEGATION_TARGETS = frozenset({"antigravity", "agy", "antigravity_cli"})

DELEGATE_TASK_SCHEMA: dict[str, Any] = {
    "description": (
        "Delegate a scoped subtask to another coding harness/model (for example codex, claude_code, pi, cursor, opencode, warp) "
        "in the active project and return its summary. Enforces recursion depth limits and provider ToS guardrails."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "instruction": {"type": "string", "description": "Clear, bounded task description for the child agent."},
            "backend": {"type": "string", "description": "Target harness id (codex, claude_code, pi, cursor, opencode, warp)."},
            "model": {"type": "string", "description": "Optional target model override."},
            "read_only": {"type": "boolean", "default": False, "description": "Restrict child agent to read-only inspection."},
        },
        "required": ["instruction", "backend"],
    },
}

VISUAL_VERIFY_SCHEMA: dict[str, Any] = {
    "description": (
        "Open a live URL in headless Playwright, capture desktop/mobile screenshots and an optional walkthrough video "
        "under .decisions/visual-receipts/, and return the receipt + media artifacts for review."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "Target URL to verify (e.g. http://127.0.0.1:8000)."},
            "record_video": {"type": "boolean", "default": True},
            "wait_ms": {"type": "integer", "default": 800, "minimum": 0, "maximum": 15000},
        },
        "required": ["url"],
    },
}


def delegate_task(
    instruction: str,
    backend: str,
    model: str = "",
    read_only: bool = False,
    *,
    project_folder: str | None = None,
    _runner: Any = None,
) -> dict[str, Any]:
    """Dispatch a scoped child task to another CLI backend with depth and ToS guardrails."""
    clean_instruction = str(instruction or "").strip()
    target_backend = str(backend or "").strip().lower().replace("-", "_")
    if not clean_instruction:
        return {"ok": False, "tool": "delegate_task", "summary": "instruction is required", "artifacts": []}
    if not target_backend:
        return {"ok": False, "tool": "delegate_task", "summary": "backend is required", "artifacts": []}
    if target_backend in _DISALLOWED_DELEGATION_TARGETS:
        return {
            "ok": False,
            "tool": "delegate_task",
            "summary": (
                "Cross-harness delegation into Antigravity is disabled to comply with Google Antigravity ToS. "
                "Use a Gemini API key route (for example via Pi or OpenRouter) or run agy standalone."
            ),
            "artifacts": [],
        }

    try:
        depth = int(os.environ.get(_DELEGATION_DEPTH_ENV, "0") or 0)
    except ValueError:
        depth = 0
    if depth >= MAX_DELEGATION_DEPTH:
        return {
            "ok": False,
            "tool": "delegate_task",
            "summary": f"Delegation depth limit ({MAX_DELEGATION_DEPTH}) reached; refusing nested delegation.",
            "artifacts": [],
        }

    try:
        chat_id = int(os.environ.get("DECISIONS_CHAT_ID", "0") or 0)
    except ValueError:
        chat_id = 0
    if _runner is None and chat_id > 0:
        from distr.core.workflow.subagent_runtime import spawn_subagent, wait_subagents

        try:
            created, _ = spawn_subagent(
                chat_id,
                role=f"Delegate ({target_backend})",
                task=clean_instruction,
                read_only=bool(read_only),
                backend=target_backend,
                model_name=(model or "").strip(),
                depth=depth,
            )
            results = wait_subagents(chat_id, [created["id"]], timeout_seconds=300.0)
            final = results[0] if results else created
            ok = final.get("status") == "completed"
            summary = str(final.get("summary") or final.get("output") or final.get("error") or final.get("status") or "")[:2000]
            return {
                "ok": ok,
                "tool": "delegate_task",
                "summary": summary,
                "artifacts": [],
                "backend": target_backend,
                "model": final.get("model_name") or model or "",
                "subagent_id": created["id"],
            }
        except Exception as exc:
            return {"ok": False, "tool": "delegate_task", "summary": f"Delegation failed: {exc}", "artifacts": []}

    project_id = int(os.environ.get("DECISIONS_PROJECT_ID", "0") or 0)
    if _runner is None:
        if not project_id:
            return {
                "ok": False,
                "tool": "delegate_task",
                "summary": "DECISIONS_PROJECT_ID is not set in this worker environment.",
                "artifacts": [],
            }
        from distr.core.project_cli_backends.registry.runner import run_project_task

        _runner = run_project_task

    prev_depth = os.environ.get(_DELEGATION_DEPTH_ENV)
    os.environ[_DELEGATION_DEPTH_ENV] = str(depth + 1)
    try:
        coro = _runner(
            project_id=project_id,
            instruction=clean_instruction,
            origin="delegated_subtask",
            backend_id_override=target_backend,
            model_override=(model or "").strip() or None,
            adapter_options={"read_only_expected": bool(read_only), "delegation_depth": depth + 1},
        )
        res = asyncio.run(coro)
    except Exception as exc:
        return {"ok": False, "tool": "delegate_task", "summary": f"Delegation failed: {exc}", "artifacts": []}
    finally:
        if prev_depth is None:
            os.environ.pop(_DELEGATION_DEPTH_ENV, None)
        else:
            os.environ[_DELEGATION_DEPTH_ENV] = prev_depth

    ok = bool(getattr(res, "success", False))
    summary = str(getattr(res, "output", "") or getattr(res, "error", "") or ("done" if ok else "failed"))[:2000]
    return {
        "ok": ok,
        "tool": "delegate_task",
        "summary": summary,
        "artifacts": [],
        "backend": target_backend,
        "model": model or "",
        "execution_session_id": getattr(res, "execution_session_id", None),
    }


def visual_verify(
    url: str,
    record_video: bool = True,
    wait_ms: int = 800,
    *,
    project_folder: str | None = None,
) -> dict[str, Any]:
    """Capture a Playwright visual verification receipt (screenshots + video) for a live URL."""
    target_url = str(url or "").strip()
    if not target_url:
        return {"ok": False, "tool": "visual_verify", "summary": "url is required", "artifacts": []}
    from distr.core.visual_receipts import capture_visual_receipt, visual_receipt_media_paths

    try:
        receipt = capture_visual_receipt(
            url=target_url,
            project_folder=project_folder or os.getcwd(),
            record_video=bool(record_video),
            wait_ms=int(wait_ms),
        )
        return {
            "ok": receipt.ok,
            "tool": "visual_verify",
            "summary": receipt.summary,
            "artifacts": visual_receipt_media_paths(receipt),
            "receipt": receipt.to_dict(),
        }
    except Exception as exc:
        return {"ok": False, "tool": "visual_verify", "summary": f"Visual verification failed: {exc}", "artifacts": []}


def delegate_batch(
    tasks: list[dict[str, Any]],
    *,
    chat_id: int | None = None,
    _runner: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Fan out a wave of sharded sub-agent tasks in parallel with exclusive file leases."""
    from distr.core.workflow.swarm_runtime import SwarmBlackboard, run_swarm_wave

    cid = int(chat_id if chat_id is not None else (os.environ.get("DECISIONS_CHAT_ID", "0") or 0))
    if not tasks:
        return {"ok": True, "tool": "delegate_batch", "all_passed": True, "results": [], "conflicts": {}}

    def _default_runner(shard: dict[str, Any]) -> dict[str, Any]:
        return delegate_task(
            backend=str(shard.get("backend") or "auto"),
            instruction=str(shard.get("instruction") or shard.get("task") or ""),
            model=shard.get("model"),
            read_only=bool(shard.get("read_only", False)),
        )

    with SwarmBlackboard() as board:
        outcome = run_swarm_wave(
            cid,
            tasks,
            runner=_runner or _default_runner,
            blackboard=board,
        )
    return {"tool": "delegate_batch", **outcome}


def swarm_post_note(
    author: str,
    kind: str,
    content: str,
    *,
    chat_id: int | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Post a typed coordination note to the current thread's SwarmBlackboard."""
    from distr.core.workflow.swarm_runtime import SwarmBlackboard

    cid = int(chat_id if chat_id is not None else (os.environ.get("DECISIONS_CHAT_ID", "0") or 0))
    with SwarmBlackboard() as board:
        msg = board.post(cid, author, kind, content, metadata=metadata)
    return {"ok": True, "tool": "swarm_post_note", "message": msg}


def swarm_read_notes(
    *,
    chat_id: int | None = None,
    since_id: int = 0,
    kind: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Read sibling coordination notes from the current thread's SwarmBlackboard."""
    from distr.core.workflow.swarm_runtime import SwarmBlackboard

    cid = int(chat_id if chat_id is not None else (os.environ.get("DECISIONS_CHAT_ID", "0") or 0))
    with SwarmBlackboard() as board:
        messages = board.read(cid, since_id=since_id, kind=kind, limit=limit)
    return {"ok": True, "tool": "swarm_read_notes", "messages": messages}
