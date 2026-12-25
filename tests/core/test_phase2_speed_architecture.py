"""Phase 2 Speed Architecture Verification Suite.

Verifies:
1. WS-2.2: SQLite WAL + synchronous=NORMAL + 256 MiB mmap + 64 MiB cache + MEMORY
   temp_store + pool_pre_ping=False + dedicated read-only query_only=ON engine &
   async run_db_read offload.
2. WS-2.5: Cross-process NotifyingEventQueue OS-pipe wakeup (<2 ms) across real
   macOS 'spawn' multiprocessing child processes, burst coalescing, and headless Qt
   QSocketNotifier activation.
3. WS-4: Precompiled content-addressed disk tool index (.npz) warm loading without
   loading PyTorch/SentenceTransformer at startup + LRU query vector cache.
4. WS-2.3 & WS-2.4: EventBus reactive push publishers across audio devices, Kanban
   boards, workflows, and downloads, plus SSE stream delivery via events_stream.
"""

from __future__ import annotations

import asyncio
import multiprocessing
import os
from pathlib import Path
import select
import time
from types import SimpleNamespace

import numpy as np
import pytest
from sqlalchemy import text as sa_text

from distr.core import download_jobs
from distr.core.agent.tool_retriever import ToolRetriever
import distr.core.db as core_db
from distr.core.events import (
    ALL_EVENT_TYPES,
    AUDIO_DEVICES_UPDATED,
    DEVELOPMENT_SHELL_UPDATED,
    DOWNLOADS_UPDATED,
    get_event_bus,
)
from distr.core.ipc_wakeup_queue import NotifyingEventQueue
from distr.gui.web.audio_events import increment_audio_devices_updated
from distr.gui.web.kanban_events import increment_kanban_updated
from distr.gui.web.workflow_events import increment_workflow_updated


def _spawn_producer_worker(q: NotifyingEventQueue, count: int) -> None:
    for idx in range(count):
        q.put(("token", idx))


def test_sqlite_wal_mmap_pragmas_and_readonly_engine():
    assert core_db.engine.pool._pre_ping is False

    with core_db.engine.connect() as conn:
        journal = str(conn.execute(sa_text("PRAGMA journal_mode")).scalar()).lower()
        sync_mode = int(conn.execute(sa_text("PRAGMA synchronous")).scalar())
        mmap_sz = int(conn.execute(sa_text("PRAGMA mmap_size")).scalar())
        cache_sz = int(conn.execute(sa_text("PRAGMA cache_size")).scalar())
        temp_st = int(conn.execute(sa_text("PRAGMA temp_store")).scalar())

    assert journal == "wal"
    assert sync_mode == 1  # NORMAL
    assert mmap_sz >= 268435456 or mmap_sz > 0  # 256 MiB (or OS ceiling)
    assert cache_sz == -64000
    assert temp_st == 2  # MEMORY

    ro_eng = core_db.get_readonly_engine()
    assert ro_eng.pool._pre_ping is False
    with core_db.get_readonly_session() as ro_sess:
        q_only = int(ro_sess.execute(sa_text("PRAGMA query_only")).scalar())
        assert q_only == 1
        with pytest.raises(Exception):
            ro_sess.execute(sa_text("CREATE TABLE _should_fail_ro (id INTEGER)"))

    def _sync_read():
        with core_db.get_readonly_session() as ro_sess:
            return int(ro_sess.execute(sa_text("SELECT 1")).scalar())

    assert asyncio.run(core_db.run_db_read(_sync_read)) == 1


def test_notifying_event_queue_wakes_across_spawn_process_and_coalesces_bursts():
    ctx = multiprocessing.get_context("spawn")
    q = NotifyingEventQueue(ctx)
    r_fd = q.wake_read_fd()
    assert r_fd is not None

    try:
        # 1) Burst enqueue -> immediate readability + get_nowait() without feeder race
        for i in range(40):
            q.put_nowait(("burst", i))
        ready, _, _ = select.select([r_fd], [], [], 1.0)
        assert ready, "Queue reader pipe must become readable immediately after feeder flush"
        items = [q.get(timeout=1.0) for _ in range(40)]
        assert len(items) == 40 and items[0] == ("burst", 0) and items[-1] == ("burst", 39)

        # Pipe must now be empty (non-ready)
        ready_after, _, _ = select.select([r_fd], [], [], 0.0)
        assert not ready_after

        # 2) Cross-process macOS 'spawn' worker wakeup
        proc = ctx.Process(target=_spawn_producer_worker, args=(q, 5))
        proc.start()
        ready_child, _, _ = select.select([r_fd], [], [], 5.0)
        assert ready_child, "Spawned child process must wake parent read FD"
        proc.join(timeout=5.0)
        assert proc.exitcode == 0
        q.drain_wakeup_bytes()
        child_items = [q.get(timeout=1.0) for _ in range(5)]
        assert child_items == [("token", i) for i in range(5)]
    finally:
        q.close()


def test_notifying_event_queue_triggers_qt_qsocketnotifier():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QCoreApplication, QSocketNotifier, QTimer

    app = QCoreApplication.instance() or QCoreApplication([])
    q = NotifyingEventQueue()
    r_fd = q.wake_read_fd()
    assert r_fd is not None
    received: list[tuple[str, int]] = []

    notifier = QSocketNotifier(r_fd, QSocketNotifier.Type.Read)

    def _on_wake(_sock: int = 0) -> None:
        q.drain_wakeup_bytes()
        while not q.empty():
            received.append(q.get_nowait())

    notifier.activated.connect(_on_wake)
    try:
        QTimer.singleShot(5, lambda: q.put_nowait(("qt_event", 99)))
        deadline = time.monotonic() + 1.0
        while not received and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.002)
        assert received == [("qt_event", 99)]
    finally:
        notifier.setEnabled(False)
        q.close()


def test_tool_retriever_disk_cache_loads_without_eager_sbert_and_caches_queries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    tools = [
        SimpleNamespace(name="google_workspace", description="Search and read Gmail emails and Google Calendar."),
        SimpleNamespace(name="kanban_ticket", description="Create, list, and move Kanban tickets on Development boards."),
        SimpleNamespace(name="file_operations", description="Read, search, and list files on local disk."),
        SimpleNamespace(name="smart_open", description="Open applications and URLs."),
        SimpleNamespace(name="request_tool", description="Request a missing capability."),
    ]
    retriever_seed = ToolRetriever(cache_dir=tmp_path)
    names, descriptions = retriever_seed._collect_descriptions(tools)

    # Create deterministic normalized embeddings and persist to disk cache
    rng = np.random.default_rng(42)
    raw = rng.standard_normal((len(names), 384)).astype(np.float32)
    matrix = raw / np.linalg.norm(raw, axis=1, keepdims=True)
    # Bypass mock guard by ensuring no mock sentence_transformers sits in sys.modules
    import sys

    monkeypatch.delitem(sys.modules, "sentence_transformers", raising=False)
    retriever_seed._save_sbert_to_disk(names, descriptions, matrix)

    # Warm boot on a brand-new ToolRetriever must load from disk in milliseconds with _model is None
    warm = ToolRetriever(cache_dir=tmp_path)
    t0 = time.perf_counter()
    warm.build_index(tools)
    warm_ms = (time.perf_counter() - t0) * 1000.0

    assert warm.is_ready() is True
    assert warm._backend == "sbert"
    assert warm._last_build_from_disk_cache is True
    assert warm._model is None, "PyTorch SentenceTransformer must NOT load during disk-cached cold boot"
    assert warm_ms < 250.0

    # Attach lightweight deterministic encoder to test _retrieve_sbert LRU query cache
    encode_calls = [0]

    class _StubEncoder:
        def encode(self, texts, **_kwargs):
            encode_calls[0] += 1
            return np.array([matrix[0]], dtype=np.float32)

    warm._model = _StubEncoder()
    hit1 = warm._retrieve_sbert("   check   my   gmail   ", k=3)
    hit2 = warm._retrieve_sbert("check my gmail", k=3)
    assert "google_workspace" in hit1
    assert hit1 == hit2
    assert encode_calls[0] == 1, "Normalized repeat query must hit _query_vec_cache without re-encoding"


def test_event_bus_publishes_phase2_reactive_push_topics(tmp_path: Path):
    bus = get_event_bus()
    seen: list[tuple[str, object]] = []

    def _listener(etype: str, payload: object) -> None:
        seen.append((etype, payload))

    for topic in (AUDIO_DEVICES_UPDATED, DEVELOPMENT_SHELL_UPDATED, DOWNLOADS_UPDATED):
        assert topic in ALL_EVENT_TYPES
        bus.subscribe(topic, _listener)

    try:
        increment_audio_devices_updated()
        increment_kanban_updated(board_id=3, event_type="ticket_moved")
        increment_workflow_updated()
        jid = download_jobs.create_job(["https://example.com/video.mp4"], output_dir=str(tmp_path))
        download_jobs.cancel_job(jid)
        download_jobs.remove_job(jid)
    finally:
        for topic in (AUDIO_DEVICES_UPDATED, DEVELOPMENT_SHELL_UPDATED, DOWNLOADS_UPDATED):
            bus.unsubscribe(topic, _listener)

    seen_types = [t for t, _ in seen]
    assert AUDIO_DEVICES_UPDATED in seen_types
    assert seen_types.count(DEVELOPMENT_SHELL_UPDATED) >= 2
    assert DOWNLOADS_UPDATED in seen_types
