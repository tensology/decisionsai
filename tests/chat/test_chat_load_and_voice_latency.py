"""Regression tests for chat load pagination/caching and PTT voice latency optimizations."""

from __future__ import annotations

import contextlib
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from distr.core.agent.command_handler import _cmd_push_to_talk_stop
from distr.core.agent.services.stt.whisper import WhisperSTTService
from distr.core.db import Base, Chat
from distr.gui.web.routes import chat as chat_routes
from distr.gui.web.routes.chat import crud_routes


def _make_db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return engine, sessionmaker(bind=engine, expire_on_commit=False)


@contextlib.contextmanager
def _session_ctx(factory):
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def test_trim_silence_for_stt_trims_leading_and_trailing_dead_air():
    sr = 16000
    # 1.2s leading silence + 1.5s speech + 1.2s trailing silence = 3.9s
    leading = np.zeros(int(1.2 * sr), dtype=np.float32)
    speech = np.full(int(1.5 * sr), 0.25, dtype=np.float32)
    trailing = np.zeros(int(1.2 * sr), dtype=np.float32)
    audio = np.concatenate([leading, speech, trailing])

    trimmed = WhisperSTTService._trim_silence_for_stt(audio, sample_rate=sr)

    # Should save well over 1.5s of dead air while preserving speech + ~320ms margins.
    assert len(trimmed) < len(audio) - int(1.5 * sr)
    assert len(trimmed) >= int(1.5 * sr)
    assert float(np.max(np.abs(trimmed))) == pytest.approx(0.25)


def test_trim_silence_for_stt_keeps_short_clip_intact():
    sr = 16000
    short_clip = np.zeros(int(1.1 * sr), dtype=np.float32)
    short_clip[sr // 2 : sr // 2 + 1600] = 0.2
    result = WhisperSTTService._trim_silence_for_stt(short_clip, sample_rate=sr)
    assert len(result) == len(short_clip)


@pytest.mark.asyncio
async def test_ptt_release_prewarms_tts_connection_before_stt():
    svc = WhisperSTTService.__new__(WhisperSTTService)
    svc._ptt_buffer_accumulator = [b"\x00\x10" * 16000]
    svc._is_dictating = False
    svc._is_hands_free = False
    svc._stt_cancelled = False
    tts_mock = MagicMock()
    svc._tts_service = tts_mock
    svc.push_frame = AsyncMock()

    async def fake_run_stt(_audio_bytes):
        if False:
            yield None

    svc.run_stt = fake_run_stt
    svc._emit_empty_ptt_transcription = AsyncMock()

    await svc._process_ptt_buffer_immediate("downstream")

    tts_mock.prepare_reply_connection.assert_called_once()


def test_ptt_stop_skips_warmup_deferral_when_audio_already_buffered():
    loop = MagicMock()
    loop.is_running.return_value = True
    session = SimpleNamespace(
        _ptt_started_at=time.monotonic(),
        ptt_active=True,
        is_hands_free=False,
        stt_service=SimpleNamespace(_ptt_buffer_accumulator=[b"\x01\x02" * 320]),
        runner=SimpleNamespace(_loop=loop),
        _ptt_release_handle=None,
        logger=MagicMock(),
    )

    with patch("distr.core.agent.command_handler._finish_ptt_stop") as finish_mock:
        _cmd_push_to_talk_stop(session, {})
        finish_mock.assert_called_once_with(session)
        loop.call_later.assert_not_called()


def test_ptt_stop_still_defers_when_buffer_is_empty():
    loop = MagicMock()
    loop.is_running.return_value = True
    session = SimpleNamespace(
        _ptt_started_at=time.monotonic(),
        ptt_active=True,
        is_hands_free=False,
        stt_service=SimpleNamespace(_ptt_buffer_accumulator=[]),
        runner=SimpleNamespace(_loop=loop),
        _ptt_release_handle=None,
        logger=MagicMock(),
    )

    with patch("distr.core.agent.command_handler._finish_ptt_stop") as finish_mock:
        _cmd_push_to_talk_stop(session, {})
        finish_mock.assert_not_called()
        loop.call_later.assert_called_once()


def test_get_chat_limit_slices_messages_and_sets_pagination_metadata(monkeypatch):
    engine, factory = _make_db()
    try:
        with factory() as session:
            root = Chat(title="Long thread", provider="Ollama", model_name="test-model")
            session.add(root)
            session.commit()
            root_id = root.id
            for idx in range(50):
                session.add(
                    Chat(
                        parent_id=root_id,
                        input=f"user message {idx + 1}",
                        response=f"assistant reply {idx + 1}",
                    )
                )
            session.commit()

        from distr.core import chat_turns

        monkeypatch.setattr(crud_routes, "get_session", lambda: _session_ctx(factory))
        monkeypatch.setattr(chat_turns, "get_session", lambda: _session_ctx(factory))
        monkeypatch.setattr(crud_routes, "load_settings_from_db", lambda: {})
        monkeypatch.setattr(crud_routes, "_voice_model_to_display_name", lambda *a, **k: "default")

        from fastapi import APIRouter

        router = APIRouter()
        crud_routes.register_crud_routes(router)
        app = FastAPI()
        app.include_router(router, prefix="/api")
        client = TestClient(app)

        limited = client.get(f"/api/agent-conversations/{root_id}?limit=20")
        assert limited.status_code == 200
        data = limited.json()
        assert data["total_messages"] == 100
        assert data["has_more_messages"] is True
        assert len(data["messages"]) == 20
        assert data["messages"][0]["content"] == "user message 41"
        assert data["messages"][-1]["content"] == "assistant reply 50"

        full = client.get(f"/api/agent-conversations/{root_id}")
        assert full.status_code == 200
        full_data = full.json()
        assert full_data["total_messages"] == 100
        assert full_data["has_more_messages"] is False
        assert len(full_data["messages"]) == 100
    finally:
        engine.dispose()
