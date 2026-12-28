"""Background job queue for heavy agent tasks (image generation, media, long runs).

Heavy tool requests are enqueued here so the conversational agent never locks up
in a 'thinking' state while waiting on slow generation APIs. The left desktop
side panel subscribes to this queue to display live job progress, and completed
jobs notify the user (and deliver to Telegram when requested).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import logging
import os
import threading
import time
from typing import Any, Callable, Optional
from uuid import uuid4

logger = logging.getLogger(__name__)


@dataclass
class AgentJob:
    job_id: str
    title: str
    kind: str = "task"  # "image", "media", "project", "task"
    status: str = "queued"  # "queued", "running", "done", "failed"
    created_at: float = field(default_factory=time.time)
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    result_summary: str = ""
    output_path: str = ""
    error: str = ""
    chat_id: Optional[int] = None
    deliver_to_telegram: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "title": self.title,
            "kind": self.kind,
            "status": self.status,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "result_summary": self.result_summary,
            "output_path": self.output_path,
            "error": self.error,
            "chat_id": self.chat_id,
            "deliver_to_telegram": self.deliver_to_telegram,
        }


class AgentJobQueue:
    """Thread-safe background executor and live status registry for agent jobs."""

    def __init__(self, max_workers: int = 2, max_history: int = 25) -> None:
        self._lock = threading.Lock()
        self._jobs: list[AgentJob] = []
        self._listeners: list[Callable[[], None]] = []
        self._max_history = max_history
        self._executor = ThreadPoolExecutor(
            max_workers=max(1, int(max_workers)),
            thread_name_prefix="AgentJobQueue",
        )

    def subscribe(self, callback: Callable[[], None]) -> None:
        with self._lock:
            if callback not in self._listeners:
                self._listeners.append(callback)

    def unsubscribe(self, callback: Callable[[], None]) -> None:
        with self._lock:
            self._listeners = [cb for cb in self._listeners if cb is not callback]

    def _notify_listeners(self) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for cb in listeners:
            try:
                cb()
            except Exception:
                logger.debug("AgentJobQueue listener callback failed", exc_info=True)

    def snapshot(self, limit: int = 12) -> list[dict[str, Any]]:
        """Return active jobs first (running, queued), followed by recent completed/failed jobs."""
        with self._lock:
            order = {"running": 0, "queued": 1, "done": 2, "failed": 3}
            ranked = sorted(
                self._jobs,
                key=lambda j: (order.get(j.status, 9), -j.created_at),
            )
            return [j.to_dict() for j in ranked[:limit]]

    def active_count(self) -> int:
        with self._lock:
            return sum(1 for j in self._jobs if j.status in ("queued", "running"))

    def enqueue(
        self,
        title: str,
        fn: Callable[[], dict[str, Any]],
        *,
        kind: str = "task",
        chat_id: Optional[int] = None,
        deliver_to_telegram: bool = False,
        event_queue: Any = None,
        on_complete: Optional[Callable[[AgentJob], None]] = None,
    ) -> AgentJob:
        job = AgentJob(
            job_id=uuid4().hex[:8],
            title=(title or "Background task").strip()[:90],
            kind=kind,
            status="queued",
            chat_id=chat_id,
            deliver_to_telegram=bool(deliver_to_telegram),
        )
        with self._lock:
            self._jobs.append(job)
            if len(self._jobs) > self._max_history:
                # Trim oldest finished jobs first
                done_indices = [
                    idx for idx, j in enumerate(self._jobs) if j.status in ("done", "failed")
                ]
                while len(self._jobs) > self._max_history and done_indices:
                    self._jobs.pop(done_indices.pop(0))
        self._notify_listeners()
        self._executor.submit(self._run_job, job, fn, event_queue, on_complete)
        return job

    def _run_job(
        self,
        job: AgentJob,
        fn: Callable[[], dict[str, Any]],
        event_queue: Any,
        on_complete: Optional[Callable[[AgentJob], None]],
    ) -> None:
        with self._lock:
            job.status = "running"
            job.started_at = time.time()
        self._notify_listeners()

        try:
            outcome = fn() or {}
            ok = outcome.get("success", True)
            output_path = str(outcome.get("output_path") or "").strip()
            summary = str(outcome.get("summary") or "").strip()
            error = str(outcome.get("error") or "").strip()
            with self._lock:
                job.finished_at = time.time()
                job.output_path = output_path
                if ok and not error:
                    job.status = "done"
                    job.result_summary = summary or "Done."
                else:
                    job.status = "failed"
                    job.error = error or summary or "Background job failed."
                    job.result_summary = job.error
        except Exception as exc:
            logger.error("AgentJobQueue: job %s failed: %s", job.job_id, exc, exc_info=True)
            with self._lock:
                job.finished_at = time.time()
                job.status = "failed"
                job.error = str(exc)
                job.result_summary = f"Failed: {exc}"

        self._notify_listeners()

        # Deliver generated file to Telegram automatically when requested
        if (
            job.status == "done"
            and job.deliver_to_telegram
            and job.output_path
            and os.path.isfile(job.output_path)
            and event_queue is not None
        ):
            try:
                file_type = "image" if job.kind == "image" else "document"
                event_queue.put(
                    (
                        "send_file_to_telegram",
                        {
                            "file_path": job.output_path,
                            "file_name": os.path.basename(job.output_path),
                            "file_type": file_type,
                            "explicit_artifact_intent": True,
                        },
                    )
                )
            except Exception as exc:
                logger.warning("AgentJobQueue: Telegram file delivery failed: %s", exc)

        # Notify desktop/agent completion
        if event_queue is not None:
            try:
                event_queue.put(("agent_job_updated", job.to_dict()))
            except Exception:
                pass
            try:
                spoken = (
                    f"{job.title} is ready."
                    + (" I've sent it to your Telegram." if job.deliver_to_telegram and job.output_path else "")
                    if job.status == "done"
                    else f"{job.title} couldn't finish: {job.error}"
                )
                event_queue.put(
                    (
                        "speak_text_directly",
                        {
                            "text": spoken,
                            "source": "agent_job_queue",
                            "chat_id": job.chat_id,
                            "job_id": job.job_id,
                            "kind": job.kind,
                            "output_path": job.output_path,
                        },
                    )
                )
            except Exception:
                pass

        if callable(on_complete):
            try:
                on_complete(job)
            except Exception:
                logger.debug("AgentJobQueue: on_complete callback failed", exc_info=True)


_GLOBAL_QUEUE: Optional[AgentJobQueue] = None
_GLOBAL_LOCK = threading.Lock()


def get_agent_job_queue() -> AgentJobQueue:
    global _GLOBAL_QUEUE
    with _GLOBAL_LOCK:
        if _GLOBAL_QUEUE is None:
            _GLOBAL_QUEUE = AgentJobQueue()
        return _GLOBAL_QUEUE
