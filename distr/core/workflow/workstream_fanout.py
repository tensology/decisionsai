"""Parallel workstream fan-out from an Orchestrator / Oracle chat into Development threads.

Splits a large multi-part request into bounded independent Development threads,
seeds the parent chat's live Antigravity-style checklist via ``thread_steps``,
and watches child thread execution states so each parent checklist row ticks
to ``done`` or ``failed`` automatically in real time.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import logging
import threading
import time
import uuid
from typing import Any, Callable

logger = logging.getLogger("distr.core.workflow.workstream_fanout")

MAX_PARALLEL_WORKSTREAMS = 6
_TERMINAL_DONE = frozenset({"completed", "done", "succeeded", "success"})
_TERMINAL_FAILED = frozenset({"failed", "error", "cancelled", "canceled", "blocked", "interrupted"})

_watch_lock = threading.Lock()
_thread_wakeups: dict[int, set[threading.Event]] = {}


def notify_workstream_thread_event(thread_id: int, status: str = "") -> int:
    """Wake any active workstream batch watcher observing ``thread_id`` immediately."""
    tid = int(thread_id)
    with _watch_lock:
        events = list(_thread_wakeups.get(tid) or ())
    for ev in events:
        ev.set()
    return len(events)


def _resolve_parent_project_id(parent_chat_id: int | None) -> int | None:
    if not parent_chat_id:
        return None
    try:
        from distr.core.db import Chat, get_session

        with get_session() as db:
            chat = db.get(Chat, int(parent_chat_id))
            if chat is not None and chat.project_id is not None:
                return int(chat.project_id)
    except Exception:
        logger.debug("Could not resolve parent chat project_id for %s", parent_chat_id, exc_info=True)
    return None


def _build_steps_payload(records: list[dict[str, Any]]) -> tuple[list[dict[str, str]], str]:
    steps: list[dict[str, str]] = []
    running = 0
    done = 0
    failed = 0
    for rec in records:
        st = str(rec.get("status") or "pending")
        if st == "in_progress":
            running += 1
        elif st == "done":
            done += 1
        elif st == "failed":
            failed += 1
        steps.append(
            {
                "id": str(rec["step_id"]),
                "title": str(rec["title"]),
                "status": st,
            }
        )
    total = len(records)
    if running > 0:
        focus = (
            f"Running {running} of {total} workstreams in parallel"
            if running > 1
            else f"Running workstream: {next((r['title'] for r in records if r['status'] == 'in_progress'), '')}"
        )
    elif failed > 0:
        focus = f"Completed {done}/{total} workstreams ({failed} failed)"
    else:
        focus = ""
    return steps, focus


def _poll_child_status(
    thread_id: int,
    *,
    _state_reader: Callable[[int], dict[str, Any]] | None = None,
) -> str:
    reader = _state_reader
    if reader is None:
        from distr.core.workflow.development_harness.state import development_execution_state as reader
    try:
        state = reader(int(thread_id)) or {}
    except Exception:
        return "in_progress"
    raw = str(state.get("status") or state.get("state") or "").strip().lower()
    if raw in _TERMINAL_DONE:
        return "done"
    if raw in _TERMINAL_FAILED:
        return "failed"
    return "in_progress"


def sync_workstream_batch_once(
    parent_chat_id: int | None,
    records: list[dict[str, Any]],
    *,
    _state_reader: Callable[[int], dict[str, Any]] | None = None,
    _save_steps: Callable[..., Any] | None = None,
) -> bool:
    """Poll active child threads once, update parent steps if changed, return True when all terminal."""
    changed = False
    all_terminal = True
    for rec in records:
        if rec.get("status") != "in_progress" or not rec.get("thread_id"):
            continue
        new_status = _poll_child_status(int(rec["thread_id"]), _state_reader=_state_reader)
        if new_status != rec["status"]:
            rec["status"] = new_status
            changed = True
        if rec["status"] == "in_progress":
            all_terminal = False
    if changed and parent_chat_id is not None:
        save_fn = _save_steps
        if save_fn is None:
            from distr.core.turn_runtime.thread_steps import save_thread_steps as save_fn
        steps, focus = _build_steps_payload(records)
        try:
            save_fn(int(parent_chat_id), steps, focus=focus, broadcast=True)
        except Exception:
            logger.debug("Could not update parent steps for chat %s", parent_chat_id, exc_info=True)
    return all_terminal


def _watch_workstream_batch(
    parent_chat_id: int,
    records: list[dict[str, Any]],
    *,
    poll_interval_seconds: float = 3.0,
    max_duration_seconds: float = 1800.0,
    _state_reader: Callable[[int], dict[str, Any]] | None = None,
    _save_steps: Callable[..., Any] | None = None,
) -> None:
    wakeup = threading.Event()
    watched_ids = [int(r["thread_id"]) for r in records if r.get("thread_id")]
    with _watch_lock:
        for tid in watched_ids:
            _thread_wakeups.setdefault(tid, set()).add(wakeup)
    try:
        deadline = time.monotonic() + max_duration_seconds
        while time.monotonic() < deadline:
            wakeup.wait(timeout=poll_interval_seconds)
            wakeup.clear()
            try:
                if sync_workstream_batch_once(
                    parent_chat_id,
                    records,
                    _state_reader=_state_reader,
                    _save_steps=_save_steps,
                ):
                    return
            except Exception:
                logger.debug("Workstream batch watcher error for chat %s", parent_chat_id, exc_info=True)
                return
    finally:
        with _watch_lock:
            for tid in watched_ids:
                bucket = _thread_wakeups.get(tid)
                if bucket is not None:
                    bucket.discard(wakeup)
                    if not bucket:
                        _thread_wakeups.pop(tid, None)


def race_speculative_candidates(
    candidates: list[dict[str, Any]],
    *,
    timeout_seconds: float = 120.0,
    on_cancel: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Race 2+ candidate approaches in parallel; first green CompletionProof wins.

    Each candidate dict must have:
      - ``name``: str
      - ``run``: Callable[[threading.Event], dict[str, Any]]
        (receives ``cancel_event`` so slower candidates can stop early)
    A candidate wins when its returned dict has ``completion_proof.hindrance_score == 0``
    (or ``hindrance_score == 0`` / ``passed is True`` when no proof dict is present).
    """
    if not candidates:
        return {"ok": False, "winner": None, "attempts": [], "cancelled": [], "elapsed_ms": 0}

    started = time.monotonic()
    cancel_event = threading.Event()
    attempts: list[dict[str, Any]] = []
    winner_name: str | None = None
    winner_result: dict[str, Any] | None = None

    def _is_green(res: Any) -> bool:
        if not isinstance(res, dict):
            return False
        proof = res.get("completion_proof")
        if isinstance(proof, dict):
            return int(proof.get("hindrance_score", 1)) == 0
        if "hindrance_score" in res:
            return int(res["hindrance_score"]) == 0
        return res.get("passed") is True

    def _run_one(spec: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        name = str(spec["name"])
        fn = spec["run"]
        t0 = time.monotonic()
        try:
            res = fn(cancel_event)
            return name, {
                "name": name,
                "result": res,
                "green": _is_green(res),
                "elapsed_ms": int((time.monotonic() - t0) * 1000),
                "error": None,
            }
        except Exception as exc:
            return name, {
                "name": name,
                "result": None,
                "green": False,
                "elapsed_ms": int((time.monotonic() - t0) * 1000),
                "error": str(exc),
            }

    pool = ThreadPoolExecutor(max_workers=min(len(candidates), MAX_PARALLEL_WORKSTREAMS), thread_name_prefix="spec-race")
    futures = {pool.submit(_run_one, spec): str(spec["name"]) for spec in candidates}
    cancelled_names: list[str] = []
    try:
        for fut in as_completed(futures, timeout=timeout_seconds):
            name, attempt = fut.result()
            attempts.append(attempt)
            if attempt["green"] and winner_name is None:
                winner_name = name
                winner_result = attempt["result"]
                cancel_event.set()
                for other_fut, other_name in futures.items():
                    if other_name != winner_name:
                        other_fut.cancel()
                        cancelled_names.append(other_name)
                        if callable(on_cancel):
                            try:
                                on_cancel(other_name)
                            except Exception:
                                pass
                break
    except TimeoutError:
        cancel_event.set()
    finally:
        cancel_event.set()
        pool.shutdown(wait=False, cancel_futures=True)

    return {
        "ok": winner_name is not None,
        "winner": winner_name,
        "result": winner_result,
        "cancelled": cancelled_names,
        "attempts": attempts,
        "elapsed_ms": int((time.monotonic() - started) * 1000),
    }


def dispatch_parallel_workstreams(
    parent_chat_id: int | None,
    workstreams: list[dict[str, Any]],
    *,
    default_project_id: int | None = None,
    start_watcher: bool = True,
    _ensure_thread: Callable[..., int] | None = None,
    _send_instruction: Callable[..., dict[str, Any]] | None = None,
    _save_steps: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Create/select Development threads for independent workstreams and dispatch them in parallel."""
    if not isinstance(workstreams, list) or not workstreams:
        return {"ok": False, "error": "At least one workstream is required.", "workstreams": []}

    cleaned_specs: list[dict[str, Any]] = []
    for item in workstreams[:MAX_PARALLEL_WORKSTREAMS]:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()[:160]
        instruction = str(item.get("instruction") or "").strip()
        if not title or not instruction:
            continue
        cleaned_specs.append(
            {
                "title": title,
                "instruction": instruction,
                "project_id": item.get("project_id"),
                "thread_id": item.get("thread_id"),
            }
        )
    if not cleaned_specs:
        return {"ok": False, "error": "Each workstream needs a title and instruction.", "workstreams": []}

    ensure_fn = _ensure_thread
    if ensure_fn is None:
        from distr.core.workflow.development_threads import ensure_development_thread as ensure_fn
    send_fn = _send_instruction
    if send_fn is None:
        from distr.core.workflow.oracle_thread_handoff import send_instruction_to_thread as send_fn
    save_fn = _save_steps
    if save_fn is None:
        from distr.core.turn_runtime.thread_steps import save_thread_steps as save_fn

    resolved_default_project = default_project_id if default_project_id is not None else _resolve_parent_project_id(parent_chat_id)
    batch_id = uuid.uuid4().hex[:8]
    records: list[dict[str, Any]] = []

    for idx, spec in enumerate(cleaned_specs, start=1):
        step_id = f"ws-{batch_id}-{idx}"
        project_id = spec["project_id"] if spec["project_id"] is not None else resolved_default_project
        thread_id = spec["thread_id"]
        try:
            if thread_id is None:
                thread_id = ensure_fn(
                    title=spec["title"],
                    project_id=int(project_id) if project_id is not None else None,
                    source_type="workstream_fanout",
                    source_ref=f"parent:{parent_chat_id or 0}:{batch_id}:{idx}",
                )
            result = send_fn(int(thread_id), spec["instruction"])
            started = bool(isinstance(result, dict) and result.get("started"))
            records.append(
                {
                    "step_id": step_id,
                    "title": spec["title"],
                    "thread_id": int(thread_id),
                    "project_id": int(project_id) if project_id is not None else None,
                    "status": "in_progress" if started else "failed",
                    "job_id": result.get("job_id") if isinstance(result, dict) else None,
                    "error": result.get("error") if isinstance(result, dict) else None,
                }
            )
        except Exception as exc:
            logger.warning("Failed to dispatch workstream %s: %s", spec["title"], exc, exc_info=True)
            records.append(
                {
                    "step_id": step_id,
                    "title": spec["title"],
                    "thread_id": int(thread_id) if thread_id is not None else None,
                    "project_id": int(project_id) if project_id is not None else None,
                    "status": "failed",
                    "job_id": None,
                    "error": str(exc),
                }
            )

    steps, focus = _build_steps_payload(records)
    if parent_chat_id is not None:
        try:
            save_fn(int(parent_chat_id), steps, focus=focus, broadcast=True)
        except Exception:
            logger.debug("Could not persist fan-out steps for parent chat %s", parent_chat_id, exc_info=True)

    started_count = sum(1 for r in records if r["status"] == "in_progress")
    failed_count = sum(1 for r in records if r["status"] == "failed")

    if start_watcher and parent_chat_id is not None and started_count > 0:
        watcher = threading.Thread(
            target=_watch_workstream_batch,
            args=(int(parent_chat_id), [dict(r) for r in records]),
            name=f"workstream-fanout-{batch_id}",
            daemon=True,
        )
        watcher.start()

    return {
        "ok": started_count > 0,
        "batch_id": batch_id,
        "parent_chat_id": parent_chat_id,
        "started": started_count,
        "failed": failed_count,
        "total": len(records),
        "focus": focus,
        "workstreams": records,
    }
