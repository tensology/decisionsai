"""Capture-aware speech gate between the LLM and TTS processors.

While the user is dictating or holding PTT, response frames from the LLM are
buffered instead of spoken. A response that was already streaming/playing when
capture began is parked (including its earlier frames), and the complete
response is replayed after capture/processing finishes. Explicit Stop cancels
parked speech instead of replaying it.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from distr.core.agent.libs import (
    FrameProcessor,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    TextFrame,
)

logger = logging.getLogger(__name__)


class SpeechCueBuffer:
    """Pure frame-buffering state machine independent of Pipecat."""

    def __init__(self) -> None:
        self.current: list[Any] = []
        self.held: list[Any] = []
        self.queued_responses: list[list[Any]] = []
        self.capturing = False
        self.in_response = False
        self.parked = False

    def begin_capture(self, *, tts_busy: bool = False) -> None:
        self.capturing = True
        if self.held or self.parked:
            return
        if self.current and (self.in_response or tts_busy):
            self.held = list(self.current)
            self.parked = True

    def end_capture(self) -> None:
        self.capturing = False

    def cancel(self) -> None:
        self.current = []
        self.held = []
        self.queued_responses = []
        self.capturing = False
        self.in_response = False
        self.parked = False

    def _hold(self, frame: Any) -> None:
        if not self.parked:
            self.held = list(self.current[:-1]) if self.current else []
            self.parked = True
        self.held.append(frame)

    def feed(self, kind: str, frame: Any, *, capture_active: bool) -> list[Any]:
        """Feed one LLM response frame and return frames to forward now."""
        if kind == "start":
            if self.held and not self.in_response:
                self.queued_responses.append(list(self.held))
                self.held = []
            self.current = [frame]
            self.in_response = True
            if capture_active or self.parked:
                self.parked = True
                self.held = list(self.current)
                return []
            return [frame]
        if kind in {"text", "end"}:
            if not self.current:
                # Response without a StartFrame: treat it like a response start.
                self.current = [frame]
                self.in_response = kind != "end"
                if capture_active or self.parked:
                    self.parked = True
                    self.held = list(self.current)
                    return []
                return [frame]
            self.current.append(frame)
            if kind == "end":
                self.in_response = False
            if capture_active or self.parked:
                if not self.held:
                    self.held = list(self.current)
                else:
                    self.held.append(frame)
                self.parked = True
                return []
            return [frame]
        return [frame]

    def flush_ready(self) -> list[Any]:
        if self.capturing:
            return []
        frames: list[Any] = []
        for response in self.queued_responses:
            frames.extend(response)
        self.queued_responses = []
        if self.held:
            frames.extend(self.held)
        self.held = []
        self.parked = False
        self.capturing = False
        return frames


def _session_capture_active(session: Any) -> bool:
    return bool(
        getattr(session, "is_dictating", False)
        or getattr(session, "ptt_active", False)
    )


def _dictation_processing(session: Any) -> bool:
    llm = getattr(session, "llm_service", None)
    return bool(llm is not None and getattr(llm, "_dictation_release_pending", False))


def _tts_busy(session: Any) -> bool:
    tts = getattr(session, "tts_service", None)
    if tts is None:
        return False
    if getattr(tts, "_speak_busy", False):
        return True
    queue = getattr(tts, "_speak_queue", None)
    try:
        if queue is not None and not queue.empty():
            return True
    except Exception:
        pass
    if getattr(tts, "_tts_session_active", False):
        return True
    transport = getattr(session, "transport", None)
    out = None
    try:
        out = transport.output() if transport is not None and hasattr(transport, "output") else None
    except Exception:
        out = None
    state = str(getattr(getattr(out, "_state", None), "name", ""))
    return state in {"SYNTHESIZING", "PLAYING", "DRAINING"}


class TurnSpeechGateProcessor(FrameProcessor):
    """Pipecat processor sitting between the LLM and TTS processors."""

    def __init__(self, session: Any, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.session = session
        self.buffer = SpeechCueBuffer()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._flush_task: asyncio.Task | None = None
        self._direction: Any = None

    def _kind(self, frame: Any) -> str | None:
        if isinstance(frame, LLMFullResponseStartFrame):
            return "start"
        if isinstance(frame, TextFrame):
            return "text"
        if isinstance(frame, LLMFullResponseEndFrame):
            return "end"
        return None

    async def process_frame(self, frame: Any, direction: Any) -> None:
        self._loop = asyncio.get_running_loop()
        self._direction = direction
        await super().process_frame(frame, direction)
        kind = self._kind(frame)
        if kind is None:
            await self.push_frame(frame, direction)
            return
        frames = self.buffer.feed(
            kind, frame, capture_active=_session_capture_active(self.session),
        )
        for out in frames:
            await self.push_frame(out, direction)

    def on_capture_started(self, *, park: bool = True) -> None:
        if not park:
            self.buffer.cancel()
        self.buffer.begin_capture(tts_busy=_tts_busy(self.session))

    def on_capture_ended(self) -> None:
        self.buffer.end_capture()
        loop = self._loop
        if loop is None or not loop.is_running():
            loop = getattr(getattr(self.session, "runner", None), "_loop", None) or getattr(
                self.session, "_main_loop", None
            )
        if loop is not None and getattr(loop, "is_running", lambda: False)():
            try:
                asyncio.run_coroutine_threadsafe(self._flush_when_ready(), loop)
                return
            except Exception:
                logger.debug("TurnSpeechGate: could not schedule flush", exc_info=True)
        # No running loop (unit tests / shutdown): flush synchronously later.
        self._flush_sync_if_ready()

    def on_cancel(self) -> None:
        self.buffer.cancel()
        task = self._flush_task
        if task is not None and not task.done():
            try:
                task.cancel()
            except Exception:
                pass

    def _flush_sync_if_ready(self) -> list[Any]:
        if _session_capture_active(self.session) or _dictation_processing(self.session):
            return []
        return self.buffer.flush_ready()

    async def _flush_when_ready(self, *, timeout: float = 5.0) -> list[Any]:
        """Wait until release/transcript processing settles, then replay held frames."""
        current = asyncio.current_task()
        if current is not None:
            self._flush_task = current
        try:
            waited = 0.0
            while waited < timeout:
                if not _session_capture_active(self.session) and not _dictation_processing(self.session):
                    break
                await asyncio.sleep(0.05)
                waited += 0.05
            frames = self.buffer.flush_ready()
            if not frames:
                return []
            direction = self._direction
            if direction is None:
                direction = getattr(self, "_pipeline_direction", None)
            if direction is None:
                try:
                    from pipecat.processors.frame_processor import FrameDirection

                    direction = FrameDirection.DOWNSTREAM
                except Exception:
                    direction = None
            for frame in frames:
                await self.push_frame(frame, direction)
            return frames
        finally:
            if self._flush_task is current:
                self._flush_task = None

    def snapshot(self) -> dict[str, Any]:
        return {
            "capturing": _session_capture_active(self.session),
            "dictation_processing": _dictation_processing(self.session),
            "tts_busy": _tts_busy(self.session),
            "held": len(self.buffer.held),
            "current": len(self.buffer.current),
            "parked": self.buffer.parked,
            "queued_responses": len(self.buffer.queued_responses),
        }


def speech_gate_for(session: Any) -> TurnSpeechGateProcessor | None:
    gate = getattr(session, "speech_gate_processor", None)
    return gate if isinstance(gate, TurnSpeechGateProcessor) else None
