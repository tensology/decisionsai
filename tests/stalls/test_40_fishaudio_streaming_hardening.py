"""Regression tests for Fish Audio WebSocket streaming hardening.

Verifies:
1. _connect_pcm_socket sets ping_interval=None so long TTS streams (>40s) are
   never self-killed by websockets' default 20s+20s keepalive ping timeout (1011).
2. iter_pcm_audio flushes each complete sentence chunk immediately without
   emitting a duplicate flush at stop.
3. iter_pcm_audio times out quickly via _LIVE_REPLY_FIRST_AUDIO_TIMEOUT if
   Fish Audio stalls before emitting its first audio byte (triggering fast HTTP fallback).
"""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import msgpack
import pytest


def test_connect_pcm_socket_disables_client_keepalive_ping_kill() -> None:
    from distr.core.agent.services.tts import fishaudio_client as fc

    captured: dict = {}

    def _fake_connect(url, **kwargs):
        captured["url"] = url
        captured.update(kwargs)
        return "socket_cm"

    with patch.object(fc.websockets, "connect", side_effect=_fake_connect):
        fc._connect_pcm_socket("test_key", "s1", live_reply=True)

    assert captured["ping_interval"] == fc._WS_PING_INTERVAL
    assert captured["ping_timeout"] == fc._WS_PING_TIMEOUT
    assert captured["open_timeout"] == fc._WS_OPEN_TIMEOUT


def test_iter_pcm_audio_flushes_every_sentence_without_double_flush() -> None:
    from distr.core.agent.services.tts import fishaudio_client as fc

    sent_events: list[str] = []

    class _FakeWS:
        def __init__(self):
            self._replies = iter([
                msgpack.packb({"event": "audio", "audio": b"\x00\x01" * 10}, use_bin_type=True),
                msgpack.packb({"event": "finish", "reason": "stop"}, use_bin_type=True),
            ])
            self._done = asyncio.Event()

        async def send(self, raw: bytes) -> None:
            ev = msgpack.unpackb(raw, raw=False)["event"]
            sent_events.append(ev)
            if ev == "stop":
                self._done.set()

        async def close(self) -> None:
            pass

        def __aiter__(self):
            return self

        async def __anext__(self):
            await self._done.wait()
            try:
                return next(self._replies)
            except StopIteration:
                raise StopAsyncIteration

    async def _gen():
        yield "First sentence here."
        yield "Second sentence here."
        yield "Third sentence here."

    async def _run():
        chunks = []
        async for pcm in fc.iter_pcm_audio("k", _gen(), connection=_FakeWS()):
            chunks.append(pcm)
        return chunks

    chunks = asyncio.run(_run())
    assert len(chunks) == 1
    # Every sentence flushed immediately, and NO duplicate flush before stop
    assert sent_events == ["start", "text", "flush", "text", "flush", "text", "flush", "stop"]


def test_iter_pcm_audio_times_out_quickly_when_first_audio_stalls(monkeypatch) -> None:
    from distr.core.agent.services.tts import fishaudio_client as fc

    monkeypatch.setattr(fc, "_LIVE_REPLY_FIRST_AUDIO_TIMEOUT", 0.08)

    class _StalledWS:
        async def send(self, raw: bytes) -> None:
            pass

        async def close(self) -> None:
            pass

        def __aiter__(self):
            return self

        async def __anext__(self):
            await asyncio.sleep(5.0)
            raise StopAsyncIteration

    async def _slow_gen():
        yield "Opening sentence."
        await asyncio.sleep(5.0)  # LLM still thinking while Fish Audio stalled on first sentence

    async def _run():
        async for _ in fc.iter_pcm_audio("k", _slow_gen(), connection=_StalledWS()):
            pass

    with pytest.raises(TimeoutError):
        asyncio.run(_run())
