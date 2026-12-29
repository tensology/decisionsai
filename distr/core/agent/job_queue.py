"""Cross-process request & background job queue for everyday and orchestrator tasks.

Persists active, paused, stopped, and recent requests from Telegram, Remote, and
Desktop into SQLite (``orchestrator_request_queue`` in ``settings.db``) so both
the agent subprocess and the PySide6 desktop hot-corner panel share one live
source of truth with Play/Pause, Stop, Archive, and Delete controls.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import logging
import os
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Callable, Optional
from uuid import uuid4

logger = logging.getLogger(__name__)

_STATUS_ORDER = {
    "running": 0,
    "queued": 1,
    "paused": 2,
    "done": 3,
    "failed": 4,
    "stopped": 5,
}


def _default_queue_db_path() -> Path:
    override = os.environ.get("DECISIONS_QUEUE_DB_PATH", "").strip()
    if override:
        return Path(override)
    from distr.core.paths import DB_DIR

    return Path(DB_DIR) / "settings.db"


@dataclass
class AgentJob:
    job_id: str
    title: str
    kind: str = "task"  # "image", "media", "project", "task"
    channel: str = "desktop"  # "telegram", "remote", "desktop"
    status: str = "queued"  # "queued", "running", "paused", "stopped", "done", "failed", "archived"
    created_at: float = field(default_factory=time.time)
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    stopped_at: Optional[float] = None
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
            "channel": self.channel,
            "status": self.status,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "stopped_at": self.stopped_at,
            "result_summary": self.result_summary,
            "output_path": self.output_path,
            "error": self.error,
            "chat_id": self.chat_id,
            "deliver_to_telegram": self.deliver_to_telegram,
        }


class AgentJobQueue:
    """Thread-safe, SQLite-backed request & background job queue shared across processes."""

    def __init__(
        self,
        max_workers: int = 2,
        max_history: int = 40,
        db_path: Optional[str | Path] = None,
        auto_archive_every: Optional[int] = None,
    ) -> None:
        self._lock = threading.Lock()
        self._listeners: list[Callable[[], None]] = []
        self._max_history = max_history
        self._db_path = Path(db_path) if db_path else None
        self._auto_archive_every = auto_archive_every
        self._executor = ThreadPoolExecutor(
            max_workers=max(1, int(max_workers)),
            thread_name_prefix="AgentJobQueue",
        )
        self._schema_ready = False

    def _resolved_db_path(self) -> Path:
        return self._db_path if self._db_path is not None else _default_queue_db_path()

    def _connect(self) -> sqlite3.Connection:
        path = self._resolved_db_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        if not self._schema_ready:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS orchestrator_request_queue (
                    job_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'task',
                    channel TEXT NOT NULL DEFAULT 'desktop',
                    status TEXT NOT NULL DEFAULT 'queued',
                    created_at REAL NOT NULL,
                    started_at REAL,
                    finished_at REAL,
                    stopped_at REAL,
                    result_summary TEXT NOT NULL DEFAULT '',
                    output_path TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    chat_id INTEGER,
                    deliver_to_telegram INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS ix_orch_queue_status_created "
                "ON orchestrator_request_queue(status, created_at DESC)"
            )
            conn.commit()
            self._schema_ready = True
        return conn

    def _upsert(self, job: AgentJob) -> None:
        try:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO orchestrator_request_queue (
                        job_id, title, kind, channel, status, created_at,
                        started_at, finished_at, stopped_at, result_summary,
                        output_path, error, chat_id, deliver_to_telegram
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(job_id) DO UPDATE SET
                        title=excluded.title,
                        kind=excluded.kind,
                        channel=excluded.channel,
                        status=excluded.status,
                        started_at=excluded.started_at,
                        finished_at=excluded.finished_at,
                        stopped_at=excluded.stopped_at,
                        result_summary=excluded.result_summary,
                        output_path=excluded.output_path,
                        error=excluded.error,
                        chat_id=excluded.chat_id,
                        deliver_to_telegram=excluded.deliver_to_telegram
                    """,
                    (
                        job.job_id,
                        job.title,
                        job.kind,
                        job.channel,
                        job.status,
                        job.created_at,
                        job.started_at,
                        job.finished_at,
                        job.stopped_at,
                        job.result_summary,
                        job.output_path,
                        job.error,
                        job.chat_id,
                        1 if job.deliver_to_telegram else 0,
                    ),
                )
                conn.commit()
        except Exception:
            logger.debug("AgentJobQueue: SQLite upsert failed", exc_info=True)

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "job_id": str(row["job_id"]),
            "title": str(row["title"] or "Request"),
            "kind": str(row["kind"] or "task"),
            "channel": str(row["channel"] or "desktop"),
            "status": str(row["status"] or "queued"),
            "created_at": float(row["created_at"] or 0.0),
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "stopped_at": row["stopped_at"],
            "result_summary": str(row["result_summary"] or ""),
            "output_path": str(row["output_path"] or ""),
            "error": str(row["error"] or ""),
            "chat_id": row["chat_id"],
            "deliver_to_telegram": bool(row["deliver_to_telegram"]),
        }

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

    def snapshot(self, limit: int = 30) -> list[dict[str, Any]]:
        """Return non-archived requests: active/paused at top, stopped greyed-out at bottom."""
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    """
                    SELECT * FROM orchestrator_request_queue
                    WHERE status != 'archived'
                    ORDER BY created_at DESC
                    LIMIT ?
                    """,
                    (max(1, int(limit) * 2),),
                ).fetchall()
            items = [self._row_to_dict(r) for r in rows]
        except Exception:
            logger.debug("AgentJobQueue: snapshot query failed", exc_info=True)
            return []

        items.sort(
            key=lambda j: (
                _STATUS_ORDER.get(j["status"], 9),
                -(j["stopped_at"] or j["created_at"]) if j["status"] == "stopped" else -j["created_at"],
            )
        )
        return items[:limit]

    def active_count(self) -> int:
        return sum(1 for j in self.snapshot(limit=50) if j.get("status") in ("queued", "running", "paused"))

    def get_status(self, job_id: str) -> Optional[str]:
        if not job_id:
            return None
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT status FROM orchestrator_request_queue WHERE job_id = ?",
                    (str(job_id),),
                ).fetchone()
                return str(row["status"]) if row else None
        except Exception:
            return None

    def is_stopped(self, job_id: str) -> bool:
        return self.get_status(job_id) in ("stopped", "archived")

    def is_paused(self, job_id: str) -> bool:
        return self.get_status(job_id) == "paused"

    def track_request(
        self,
        title: str,
        *,
        channel: str = "desktop",
        kind: str = "task",
        chat_id: Optional[int] = None,
    ) -> str:
        """Register an in-flight orchestrator request (Telegram, Remote, or Desktop)."""
        clean_channel = str(channel or "desktop").strip().lower()
        if clean_channel not in ("telegram", "remote", "desktop"):
            clean_channel = "desktop"
        now = time.time()
        job = AgentJob(
            job_id=uuid4().hex[:10],
            title=" ".join(str(title or "Request").split())[:100] or "Request",
            kind=kind,
            channel=clean_channel,
            status="running",
            created_at=now,
            started_at=now,
            chat_id=chat_id,
            deliver_to_telegram=(clean_channel == "telegram"),
        )
        self._upsert(job)
        self._notify_listeners()
        return job.job_id

    def finish_request(
        self,
        job_id: str,
        *,
        status: str = "done",
        summary: str = "",
        output_path: str = "",
    ) -> None:
        if not job_id:
            return
        cur = self.get_status(job_id)
        if cur in ("stopped", "archived", None):
            return
        now = time.time()
        try:
            with self._connect() as conn:
                conn.execute(
                    """
                    UPDATE orchestrator_request_queue
                    SET status = ?, finished_at = ?, result_summary = ?, output_path = ?
                    WHERE job_id = ? AND status NOT IN ('stopped', 'archived')
                    """,
                    (status, now, str(summary or "")[:240], str(output_path or ""), str(job_id)),
                )
                conn.commit()
        except Exception:
            logger.debug("AgentJobQueue: finish_request failed", exc_info=True)
        self.auto_archive_completed()
        self._notify_listeners()

    def _resolved_auto_archive_every(self) -> int:
        if self._auto_archive_every is not None:
            return max(0, int(self._auto_archive_every))
        try:
            from distr.core.settings import load_settings_from_db
            raw = load_settings_from_db().get("queue_auto_archive_every", 5)
            return 5 if raw is None else max(0, int(raw))
        except Exception:
            return 5

    def auto_archive_completed(self, threshold: Optional[int] = None) -> int:
        """Archive finished/stopped/failed queue rows once their count reaches *threshold*."""
        limit = self._resolved_auto_archive_every() if threshold is None else max(0, int(threshold))
        if limit <= 0:
            return 0
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM orchestrator_request_queue "
                    "WHERE status IN ('done', 'failed', 'stopped')"
                ).fetchone()
                finished_count = int(row["cnt"]) if row else 0
                if finished_count < limit:
                    return 0
                cur = conn.execute(
                    "UPDATE orchestrator_request_queue SET status = 'archived' "
                    "WHERE status IN ('done', 'failed', 'stopped')"
                )
                conn.commit()
                archived = int(cur.rowcount or 0)
        except Exception:
            logger.debug("AgentJobQueue: auto_archive_completed failed", exc_info=True)
            return 0
        if archived > 0:
            logger.info("AgentJobQueue: auto-archived %d completed/stopped queue items (threshold=%d)", archived, limit)
            self._notify_listeners()
        return archived

    def pause_job(self, job_id: str) -> bool:
        return self._transition(job_id, allowed=("running", "queued"), new_status="paused")

    def resume_job(self, job_id: str) -> bool:
        return self._transition(job_id, allowed=("paused",), new_status="running")

    def stop_job(self, job_id: str) -> bool:
        now = time.time()
        try:
            with self._connect() as conn:
                cur = conn.execute(
                    """
                    UPDATE orchestrator_request_queue
                    SET status = 'stopped', stopped_at = ?, finished_at = ?
                    WHERE job_id = ? AND status IN ('queued', 'running', 'paused')
                    """,
                    (now, now, str(job_id)),
                )
                conn.commit()
                changed = cur.rowcount > 0
        except Exception:
            logger.debug("AgentJobQueue: stop_job failed", exc_info=True)
            changed = False
        if changed:
            self.auto_archive_completed()
            self._notify_listeners()
        return changed

    def archive_job(self, job_id: str) -> bool:
        return self._transition(job_id, allowed=("stopped", "done", "failed"), new_status="archived")

    def delete_job(self, job_id: str) -> bool:
        try:
            with self._connect() as conn:
                cur = conn.execute(
                    "DELETE FROM orchestrator_request_queue WHERE job_id = ?",
                    (str(job_id),),
                )
                conn.commit()
                changed = cur.rowcount > 0
        except Exception:
            logger.debug("AgentJobQueue: delete_job failed", exc_info=True)
            changed = False
        if changed:
            self.auto_archive_completed()
            self._notify_listeners()
        return changed

    def _transition(self, job_id: str, *, allowed: tuple[str, ...], new_status: str) -> bool:
        placeholders = ",".join("?" for _ in allowed)
        try:
            with self._connect() as conn:
                cur = conn.execute(
                    f"UPDATE orchestrator_request_queue SET status = ? "
                    f"WHERE job_id = ? AND status IN ({placeholders})",
                    (new_status, str(job_id), *allowed),
                )
                conn.commit()
                changed = cur.rowcount > 0
        except Exception:
            logger.debug("AgentJobQueue: transition failed", exc_info=True)
            changed = False
        if changed:
            self.auto_archive_completed()
            self._notify_listeners()
        return changed

    def enqueue(
        self,
        title: str,
        fn: Callable[[], dict[str, Any]],
        *,
        kind: str = "task",
        channel: str = "desktop",
        chat_id: Optional[int] = None,
        deliver_to_telegram: bool = False,
        event_queue: Any = None,
        on_complete: Optional[Callable[[AgentJob], None]] = None,
    ) -> AgentJob:
        resolved_channel = "telegram" if deliver_to_telegram else (channel or "desktop")
        job = AgentJob(
            job_id=uuid4().hex[:10],
            title=(title or "Background task").strip()[:100],
            kind=kind,
            channel=resolved_channel,
            status="queued",
            chat_id=chat_id,
            deliver_to_telegram=bool(deliver_to_telegram),
        )
        self._upsert(job)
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
        while self.is_paused(job.job_id):
            time.sleep(0.25)
        if self.is_stopped(job.job_id):
            return

        job.status = "running"
        job.started_at = time.time()
        self._upsert(job)
        self._notify_listeners()

        try:
            outcome = fn() or {}
            if self.is_stopped(job.job_id):
                return
            ok = outcome.get("success", True)
            output_path = str(outcome.get("output_path") or "").strip()
            summary = str(outcome.get("summary") or "").strip()
            error = str(outcome.get("error") or "").strip()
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
            job.finished_at = time.time()
            job.status = "failed"
            job.error = str(exc)
            job.result_summary = f"Failed: {exc}"

        self._upsert(job)
        self.auto_archive_completed()
        self._notify_listeners()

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

        if event_queue is not None:
            try:
                event_queue.put(("agent_job_updated", job.to_dict()))
            except Exception:
                pass
            if not job.deliver_to_telegram:
                try:
                    spoken = (
                        f"{job.title} is ready."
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
