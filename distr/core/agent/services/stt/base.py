"""Base STT service with shared state, PTT, hands-free, and frame handling."""
import asyncio
import logging
import re
import string
import time
import numpy as np
from collections import deque
from contextvars import ContextVar

from distr.core.agent.libs import (
    STTService,
    InterruptionFrame, UserStartedSpeakingFrame, TranscriptionFrame,
    SpeakingStartedFrames, SpeakingStoppedFrames,
)
from distr.core.agent.constants import (
    VAD_DEFAULT_THRESHOLD,
    VAD_BARGEIN_MULTIPLIER_MIN,
    VAD_BARGEIN_MULTIPLIER_MAX,
    VAD_BARGEIN_FLOOR_MIN,
    VAD_BARGEIN_FLOOR_MAX,
    VAD_BARGEIN_CONSECUTIVE_MIN,
    VAD_BARGEIN_CONSECUTIVE_MAX,
    HANDS_FREE_BARGEIN_RESIDUAL_FRAMES,
)

logger = logging.getLogger(__name__)
_ptt_frame_capture = ContextVar("ptt_frame_capture", default=None)

# Shared across all STT services - no need to duplicate per-service
_FILLER_WORDS = {
    "um", "uh", "er", "ah", "hmm", "hmmm", "mm", "mmhmm", "huh",
    "like", "you know", "well", "so", "actually", "basically",
}
_AUDIO_ARTIFACTS = {a.lower() for a in [
    "(clears throat)", "[blank audio]", "[no audio]",
    "[clapping]", "(clapping)", "[laughter]", "[laugh]",
    "(laughter)", "(laugh)", "[music]", "(music)",
    "[bleep]", "(bleep)", "[beep]", "(beep)",
    "[bell]", "(bell)", "(bell ringing)", "(bell dings)",
    "[static]", "[popping]", "(popping)",
    "[silence]", "(silence)", "[sigh]", "(sigh)",
    "(sighs)", "[sighing]", "(sighing)", "[applause]",
    "(applause)", "(clicking)", "(coughing)", "(knocking)",
    "[coughing]", "[tapping]", "(beatboxing)", "(tapping)",
    "[dog barks]", "(cough)", "(breathing heavily)",
    "[BLANK_AUDIO]", "[BLANK]", "blank_audio", "blankaudio", "blank",
    "thank you", "thanks", "thank you very much", "thanks so much", "thank you so much",
    "thanks for watching", "thank you for watching", "thanks for listening",
    "subscribe", "like and subscribe", "please subscribe", "see you next time",
    "subtitles by", "captions by", "you", "bye", "bye bye",
    "(dramatic music)", "(soft music)",
    "(gentle music)", "(background music)", "(upbeat music)",
    "(calm music)", "(intro music)", "(outro music)",
    "dramatic music", "soft music", "gentle music", "background music",
    "upbeat music", "calm music", "intro music", "outro music",
]}

_CAPTIONED_AUDIO_ARTIFACT_RE = re.compile(
    r"^\s*[\[\(]?\s*"
    r"(?:"
    r"(?:gentle|dramatic|soft|background|upbeat|calm|intro|outro|theme|"
    r"ambient|relaxing|suspenseful|emotional|sad|happy|tense)\s+music|"
    r"music|applause|laughter|laughing|clapping|silence|static|noise|"
    r"beep|bleep|bell|clicking|tapping|coughing|sighing|breathing"
    r")"
    r"\s*[\]\)]?\s*[\.\!\?]*\s*$",
    re.IGNORECASE,
)


class BaseSTTService(STTService):
    """
    Common base for all STT services.

    Centralises state management, PTT activation/deactivation, hands-free
    interruption, filler/artifact filtering, and the SpeakingStarted/Stopped
    frame handling that was previously copy-pasted in every service.

    Subclasses must implement:
        run_stt(audio: bytes) -> AsyncGenerator[Frame]
        process_frame(frame, direction)  (call super helpers from within)

    Subclasses may override:
        _on_speaking_started(frame, direction)  - service-specific setup
        _on_speaking_stopped(frame, direction)   - service-specific teardown
    """

    # Barge-in policy while TTS is playing:
    #   'smart'  (default) - suppress VAD onsets explained by speaker echo,
    #                        allow real double-talk to interrupt.
    #   'always'           - legacy energy-only behaviour (more sensitive,
    #                        more prone to self-interruption).
    #   'off'              - never interrupt the agent's own TTS.
    _bargein_mode: str = 'smart'

    # Smart mode: consecutive user-classified frames required before a
    # hands-free barge-in is confirmed. A single echo/transient frame cannot
    # cut the agent's own speech. 3 frames ≈ 60 ms of sustained speech.
    _SMART_BARGEIN_CONSECUTIVE_FRAMES: int = 2

    # Smart mode: minimum current-frame mic RMS to treat as a possible user
    # barge-in. Below this the frame is background noise, never speech.
    _SMART_BARGEIN_MIN_INPUT_RMS: float = 0.04

    # Hardware AEC (macOS VoiceProcessingIO) suppresses noise down to ~0.0005
    # and cancels speaker echo at the CoreAudio HAL boundary, so user speech
    # starts cleanly around 0.012-0.02 RMS.
    _HARDWARE_AEC_BARGEIN_MIN_RMS: float = 0.012

    # ------------------------------------------------------------------
    # Initialisation
    # ------------------------------------------------------------------

    def __init__(self, *, event_queue=None, is_hands_free: bool = False, aec_ref_buf=None, **kwargs):
        super().__init__(**kwargs)

        # Audio buffers
        self._audio_buffer: list = []
        self._ptt_buffer_accumulator: list = []
        self._pre_buffer: deque = deque(maxlen=15)  # ~300 ms rolling buffer

        # State flags
        self._user_speaking: bool = False
        self._ptt_active: bool = False
        self._is_hands_free: bool = is_hands_free
        self._is_dictating: bool = False
        self._stt_cancelled: bool = False
        self._pending_interruption: bool = False
        self._pending_ptt_process: bool = False
        self._ptt_flush_scheduled: bool = False
        self._ptt_capture = {"valid": True}
        # Invalidates VAD/dictation work that was started in a continuous mode.
        # PTT flushes use their own accumulator and are intentionally allowed to
        # finish after the physical key is released.
        self._continuous_capture_epoch: int = 0

        # AEC reference buffer — marks when TTS is playing (ref_buf.is_active).
        # WebRTC AEC cleans residual echo before VAD; barge-in no longer uses
        # an STT-side energy deaf-gate.
        self._aec_ref_buf = aec_ref_buf
        self._aec_filter = None
        self._audio_timing = None
        self._echo_dominance_history: deque[bool | None] = deque(maxlen=15)

        # --- Adaptive echo floor tracking ---
        # Instead of a fixed RMS threshold, we track the actual echo residual
        # level during TTS playback (after the grace period) and set the
        # barge-in threshold dynamically above it. This adapts to different
        # speaker volumes, room acoustics, and AEC convergence quality.
        #
        # Echo floor = exponential moving average of mic RMS during TTS playback.
        # Barge-in threshold = echo_floor * multiplier (with a minimum floor).
        # This way if echo residual is 0.035, threshold becomes ~0.063 (1.8x),
        # and real speech (typically 0.08+) still passes comfortably.
        self._echo_floor_rms: float = 0.035  # initial estimate (conservative — real echo residual is often 0.02-0.04)
        self._echo_floor_alpha: float = 0.08  # EMA smoothing (faster adaptation to catch real residual level quickly)
        self._echo_floor_multiplier: float = 1.8  # threshold = floor * this (wider margin to avoid false barge-in)
        self._echo_floor_min: float = 0.04  # absolute minimum threshold (echo residual is rarely below this)
        self._echo_floor_samples: int = 0  # how many samples contributed
        # Hands-free echo gate: recent post-AEC mic RMS (20 ms frames).
        self._recent_residual_rms: deque = deque(maxlen=HANDS_FREE_BARGEIN_RESIDUAL_FRAMES)

        # Legacy consecutive-chunk counters retained for set_vad_threshold()
        # compatibility / metrics; the energy deaf-gate no longer uses them.
        self._bargein_consecutive_required: int = 10
        self._bargein_consecutive_count: int = 0

        # Deferred barge-in flag (kept for compatibility; rarely set now that
        # SpeakingStartedFrames are not energy-suppressed).
        self._pending_bargein_check: bool = False

        # Callback to cancel the welcome message task on barge-in.
        # Set by the session after pipeline creation.
        self._cancel_welcome_callback = None

        # Track whether we already fired an interruption for the current TTS
        # session. Reset when TTS stops (ref_buf deactivates). This prevents
        # firing repeated interruptions every audio frame while the user is
        # still speaking and TTS hasn't stopped yet.
        self._tts_interrupted: bool = False

        # Pipeline references (set at runtime)
        self._pipeline_direction = None
        self._event_loop = None
        self._current_stt_task = None

        # Event queue for GUI feedback
        self.event_queue = event_queue

        # Minimum audio duration before transcription (subclasses may override)
        self._min_audio_duration_ms: int = 1000

        # Filler / artifact filtering (shared module-level sets)
        self._filler_words = _FILLER_WORDS
        self._audio_artifacts = _AUDIO_ARTIFACTS

        self._vad_threshold: int = VAD_DEFAULT_THRESHOLD
        self.set_vad_threshold(self._vad_threshold)

    # ------------------------------------------------------------------
    # Text filtering
    # ------------------------------------------------------------------

    def _is_meaningful_text(self, text: str) -> bool:
        if not text:
            return False
        text_lower = text.strip().lower()
        if _CAPTIONED_AUDIO_ARTIFACT_RE.match(text_lower):
            return False
        if text_lower in self._audio_artifacts:
            return False
        # Also check after stripping trailing punctuation (e.g. "[BLANK_AUDIO].")
        text_stripped = text_lower.rstrip(string.punctuation).strip()
        if text_stripped in self._audio_artifacts:
            return False
        text_no_punct = text_lower.translate(
            str.maketrans("", "", string.punctuation + "\u2014\u2013\u2022\u2026")
        ).strip()
        text_no_punct = re.sub(r"\s+", " ", text_no_punct)
        if not text_no_punct:
            return False
        if text_no_punct in self._filler_words or text_no_punct in self._audio_artifacts:
            return False
        if text_no_punct.startswith(("subtitles by ", "captions by ", "transcribed by ")):
            return False
        # Catch bracket-wrapped artifacts not in the list (e.g. "[inaudible]", "(noise)")
        if text_stripped.startswith(('[', '(')) and text_stripped.endswith((']', ')')):
            return False
        return True

    # ------------------------------------------------------------------
    # Mode setters
    # ------------------------------------------------------------------

    def set_hands_free(self, enabled: bool):
        """Set hands-free mode.  Override in subclasses that need to
        connect/disconnect a streaming API when the mode changes."""
        old = self._is_hands_free
        self._is_hands_free = enabled
        if not enabled and not self._is_dictating and not self._ptt_active:
            self._cancel_continuous_capture("hands-free disabled")
        logger.info(f"STT hands-free mode: {old} -> {enabled}")

    def set_dictating(self, enabled: bool):
        old = self._is_dictating
        self._is_dictating = enabled
        if not enabled and not self._is_hands_free and not self._ptt_active:
            self._cancel_continuous_capture("dictation disabled")
        logger.info(f"STT dictation mode: {old} -> {enabled}")

    def _cancel_continuous_capture(self, reason: str):
        """Invalidate and clear any VAD capture that no longer has a voice mode."""
        self._continuous_capture_epoch += 1
        had_audio = bool(self._audio_buffer or self._pre_buffer or self._user_speaking)
        self._audio_buffer = []
        self._pre_buffer.clear()
        self._user_speaking = False
        self._pending_bargein_check = False
        self._bargein_consecutive_count = 0
        self._tts_interrupted = False
        if had_audio:
            logger.info("STT: Discarded stale continuous capture (%s)", reason)

    def set_vad_threshold(self, threshold: int):
        """Tune hands-free echo-gate sensitivity from the shared VAD slider.

        Lower values make continuous-mode barge-in more sensitive.
        Higher values demand stronger, more sustained speech before we
        treat mic energy during TTS playback as real user speech.
        """
        threshold = max(0, min(100, int(threshold)))
        strictness = threshold / 100.0
        self._vad_threshold = threshold
        self._echo_floor_multiplier = (
            VAD_BARGEIN_MULTIPLIER_MIN
            + ((VAD_BARGEIN_MULTIPLIER_MAX - VAD_BARGEIN_MULTIPLIER_MIN) * strictness)
        )
        self._echo_floor_min = (
            VAD_BARGEIN_FLOOR_MIN
            + ((VAD_BARGEIN_FLOOR_MAX - VAD_BARGEIN_FLOOR_MIN) * strictness)
        )
        span = VAD_BARGEIN_CONSECUTIVE_MAX - VAD_BARGEIN_CONSECUTIVE_MIN
        self._bargein_consecutive_required = (
            VAD_BARGEIN_CONSECUTIVE_MIN + round(span * strictness)
        )
        logger.info(
            "STT VAD threshold set to %s -> barge-in multiplier=%.2f floor=%.3f chunks=%s",
            threshold,
            self._echo_floor_multiplier,
            self._echo_floor_min,
            self._bargein_consecutive_required,
        )

    def set_bargein_mode(self, mode: str):
        """Set the TTS-time barge-in policy: 'smart' | 'always' | 'off'.

        'smart' keeps barge-in for the user while suppressing the agent's own
        echo; 'always' is the legacy energy-only gate; 'off' never interrupts.
        """
        mode = str(mode or '').strip().lower()
        if mode not in ('smart', 'always', 'off'):
            logger.warning(
                "STT: invalid barge-in mode %r; keeping %s", mode, self._bargein_mode
            )
            return
        self._bargein_mode = mode
        logger.info("STT: barge-in mode set to %s", mode)

    # ------------------------------------------------------------------
    # PTT activation / deactivation
    # ------------------------------------------------------------------

    def set_ptt_active(self, active: bool, *, queue_interruption: bool = True):
        """Full PTT state machine — shared across all STT services."""
        was_active = self._ptt_active
        self._ptt_active = active
        if active == was_active:
            return

        if not active:
            # PTT released — clear interrupt flag and cancelled so next PTT cycle is clean
            self._pending_interruption = False
            self._stt_cancelled = False

        logger.debug(f"STT: PTT state changed: {was_active} -> {active} (pipeline_direction={self._pipeline_direction is not None}, event_loop={self._event_loop is not None})")

        if self.event_queue is None:
            logger.debug("STT: event_queue is None, skipping GUI events")

        if active:
            # --- PTT just activated ---
            logger.debug("STT: PTT ACTIVATED - capturing audio")
            self._ptt_capture["valid"] = False
            self._ptt_capture = {"valid": True}
            self._ptt_buffer_accumulator = []
            self._ptt_flush_scheduled = False
            self._pending_ptt_process = False
            # Dictation must keep capturing; only agent PTT clears in-flight STT.
            self._stt_cancelled = bool(queue_interruption)
            self._audio_buffer = []
            self._pending_interruption = bool(queue_interruption)

            try:
                self.event_queue.put(("stt_capture_started", {}), block=False)
            except Exception as e:
                logger.debug(f"Could not emit stt_capture_started: {e}")

            if queue_interruption:
                # Fallback for STT restore paths that do not go through command_handler.
                if (self._pipeline_direction is not None
                        and self._event_loop is not None
                        and isinstance(self._event_loop, asyncio.AbstractEventLoop)
                        and self._event_loop.is_running() is True):
                    coro = None
                    try:
                        coro = self._send_interruption(self._pipeline_direction)
                        asyncio.run_coroutine_threadsafe(
                            coro,
                            self._event_loop,
                        )
                        logger.debug("STT: Scheduled immediate InterruptionFrame on PTT activation")
                    except Exception as e:
                        if coro is not None:
                            coro.close()
                        logger.warning(f"STT: Could not send immediate interruption: {e}")
                else:
                    if self._pipeline_direction is None:
                        logger.debug(
                            "STT: PTT activated but pipeline_direction not set yet - "
                            "InterruptionFrame will be sent when first frame arrives"
                        )
                    elif self._event_loop is None or not (getattr(self._event_loop, "is_running", lambda: False)()):
                        logger.debug("STT: event_loop not available for immediate InterruptionFrame")
        else:
            # --- PTT just released ---
            try:
                self.event_queue.put(("stt_capture_stopped", {}), block=False)
            except Exception as e:
                logger.debug(f"Could not emit stt_capture_stopped: {e}")

            self._merge_pre_buffer_into_ptt_on_release()

            if self._ptt_buffer_accumulator:
                self._pending_ptt_process = True
                n = len(self._ptt_buffer_accumulator)
                total = sum(len(c) for c in self._ptt_buffer_accumulator)
                dur = (total / (16000 * 2)) * 1000
                logger.info(
                    "STT: PTT released, buffer has %s chunks (~%.0fms) — flushing immediately",
                    n,
                    dur,
                )
                self._schedule_immediate_ptt_buffer_flush()
            else:
                logger.warning(
                    "STT: PTT released but buffer empty — no audio captured "
                    "(dictating=%s, hands_free=%s)",
                    self._is_dictating,
                    self._is_hands_free,
                )
                self._schedule_empty_ptt_transcription_feedback()

    def discard_voice_capture(self):
        """Drop audio recorded before a chat switch, including delayed results."""
        self._ptt_capture["valid"] = False
        was_active = self._ptt_active
        self._ptt_active = False
        self._pending_interruption = False
        self._pending_ptt_process = False
        self._ptt_flush_scheduled = False
        self._ptt_buffer_accumulator = []
        self._cancel_continuous_capture("chat switch")
        if was_active and self.event_queue:
            try:
                self.event_queue.put(("stt_capture_stopped", {}), block=False)
            except Exception as exc:
                logger.debug("Could not emit stt_capture_stopped on chat switch: %s", exc)

    async def push_frame(self, frame, direction=None):
        capture = _ptt_frame_capture.get()
        if capture is not None:
            if not capture["valid"]:
                return
            frame.metadata["ptt_capture"] = capture
        if direction is None:
            await super().push_frame(frame)
        else:
            await super().push_frame(frame, direction)

    async def _flush_ptt_capture(self, direction, capture):
        if not capture["valid"]:
            return
        token = _ptt_frame_capture.set(capture)
        try:
            await self._process_ptt_buffer_immediate(direction)
        finally:
            _ptt_frame_capture.reset(token)

    def _merge_pre_buffer_into_ptt_on_release(self):
        """Fold rolling pre-buffer frames collected during dictation/PTT hand-off."""
        if not self._pre_buffer:
            return
        merged = len(self._pre_buffer)
        self._ptt_buffer_accumulator[:0] = list(self._pre_buffer)
        self._pre_buffer.clear()
        logger.info("STT: Prepended %s pre-buffer chunk(s) into PTT buffer on release", merged)

    def _schedule_immediate_ptt_buffer_flush(self):
        """Run PTT transcription on the pipeline loop (do not wait for another mic frame)."""
        direction = self._pipeline_direction
        loop = self._event_loop
        if direction is None:
            logger.warning(
                "STT: PTT buffer flush deferred — pipeline_direction not set yet "
                "(will retry on next frame)"
            )
            return
        if loop is None or not getattr(loop, "is_running", lambda: False)():
            logger.warning(
                "STT: PTT buffer flush deferred — event loop not running "
                "(will retry on next frame)"
            )
            return
        if not hasattr(self, "_process_ptt_buffer_immediate"):
            return
        if self._ptt_flush_scheduled:
            return

        self._ptt_flush_scheduled = True
        capture = self._ptt_capture

        async def _flush_ptt_buffer():
            if not capture["valid"]:
                return
            self._ptt_flush_scheduled = False
            if not self._ptt_buffer_accumulator:
                self._pending_ptt_process = False
                return
            self._pending_ptt_process = False
            try:
                await self._flush_ptt_capture(direction, capture)
            except Exception as exc:
                logger.error("STT: PTT buffer flush failed: %s", exc, exc_info=True)

        try:
            asyncio.run_coroutine_threadsafe(_flush_ptt_buffer(), loop)
        except Exception as exc:
            self._ptt_flush_scheduled = False
            logger.warning("STT: Could not schedule PTT buffer flush: %s", exc)

    async def _emit_empty_ptt_transcription(self, direction):
        """Terminate an agent PTT capture that produced no usable transcript."""
        try:
            frame = TranscriptionFrame(text="", user_id="", timestamp=time.time())
            await self.push_frame(frame, direction)
            logger.info("STT: Sent empty TranscriptionFrame for unsuccessful PTT capture")
        except Exception as exc:
            logger.warning("STT: Could not emit empty PTT transcription: %s", exc)

    def _schedule_empty_ptt_transcription_feedback(self):
        """Send a terminal empty transcript when PTT captured no audio."""
        direction = self._pipeline_direction
        loop = self._event_loop
        if direction is None or loop is None or not getattr(loop, "is_running", lambda: False)():
            logger.warning(
                "STT: Empty PTT feedback skipped because the pipeline is not ready"
            )
            return
        capture = self._ptt_capture

        async def emit_empty():
            token = _ptt_frame_capture.set(capture)
            try:
                await self._emit_empty_ptt_transcription(direction)
            finally:
                _ptt_frame_capture.reset(token)

        coro = emit_empty()
        try:
            asyncio.run_coroutine_threadsafe(coro, loop)
        except Exception as exc:
            coro.close()
            logger.warning("STT: Could not schedule empty PTT feedback: %s", exc)

    # ------------------------------------------------------------------
    # Interruption helper
    # ------------------------------------------------------------------

    async def _send_interruption(self, direction):
        """Push an InterruptionFrame downstream to kill current TTS/LLM."""
        try:
            await self._push_marked_interruption(direction)
            logger.debug("STT: InterruptionFrame sent")
        except Exception as e:
            logger.error(f"Error sending InterruptionFrame: {e}", exc_info=True)

    async def _push_marked_interruption(self, direction):
        """Push an InterruptionFrame downstream (legacy marked path)."""
        output = getattr(self, "_audio_output_transport", None)
        tts = getattr(self, "_tts_service", None)
        if output is not None:
            output._accept_bargein_interrupt = True
        if tts is not None:
            tts._accept_bargein_interrupt = True
            mark = getattr(tts, "mark_bargein", None)
            if callable(mark):
                mark()
        try:
            await self.push_frame(InterruptionFrame(), direction)
        finally:
            if output is not None:
                output._accept_bargein_interrupt = False
            if tts is not None:
                tts._accept_bargein_interrupt = False

    async def _push_bargein_interruption(self):
        """Interrupt TTS and mark the frame as an intentional barge-in."""
        # Continuous-mode interruption has two consumers: the pipeline and
        # the desktop player. Close the player at the same moment as the
        # interruption, rather than waiting for a later transport callback.
        # The event handler deduplicates the provider/transport cleanup burst.
        if (self._is_hands_free or self._is_dictating) and self._is_tts_playing():
            self._notify_tts_interrupted()
        output = getattr(self, "_audio_output_transport", None)
        tts = getattr(self, "_tts_service", None)
        if output is not None:
            output._accept_bargein_interrupt = True
        if tts is not None:
            tts._accept_bargein_interrupt = True
            mark = getattr(tts, "mark_bargein", None)
            if callable(mark):
                mark()
        try:
            await self.push_interruption_task_frame_and_wait()
        finally:
            if output is not None:
                output._accept_bargein_interrupt = False
            if tts is not None:
                tts._accept_bargein_interrupt = False

    # ------------------------------------------------------------------
    # Common frame-processing helpers  (called from subclass process_frame)
    # ------------------------------------------------------------------

    def _store_pipeline_context(self, direction):
        """Store direction and event loop for use in set_ptt_active (thread-safe)."""
        self._pipeline_direction = direction
        if self._event_loop is None:
            try:
                self._event_loop = asyncio.get_running_loop()
            except RuntimeError:
                # PTT commands arrive on a non-loop thread. Do not create a
                # private loop here; the command handler binds the pipeline loop.
                self._event_loop = None

    async def _handle_pending_interruption(self, direction):
        """Send pending InterruptionFrame if PTT was just activated."""
        if not self._pending_interruption:
            return
        logger.debug("STT: Sending pending InterruptionFrame (from PTT activation)")
        self._pending_interruption = False
        try:
            await self._send_interruption(direction)
        except Exception as e:
            logger.error(f"STT: pending interruption failed: {e}")
            self._pending_interruption = True  # retry next frame

    def _should_filter_interruption(self, frame) -> bool:
        """Return True if an incoming InterruptionFrame should be swallowed.
        In PTT mode (hands-free off), VAD-generated InterruptionFrames are
        unexpected — filter them as a safety net. Hands-free / dictation
        let Pipecat native interruptions through."""
        if not isinstance(frame, InterruptionFrame):
            return False
        if self._is_hands_free or self._is_dictating:
            if self._is_tts_playing():
                tts = getattr(self, "_tts_service", None)
                intentional = bool(
                    getattr(self, "_tts_interrupted", False)
                    or getattr(tts, "_accept_bargein_interrupt", False)
                )
                if not intentional and not self._is_dictating and not getattr(self, "_ptt_active", False):
                    if getattr(self, "_bargein_mode", "smart") == "off":
                        logger.debug("STT: Filtering InterruptionFrame during TTS (bargein_mode=off)")
                        return True
                    recent_rms = getattr(self, "_recent_residual_rms", None)
                    if (
                        recent_rms is not None
                        and getattr(recent_rms, "maxlen", 0)
                        and len(recent_rms) >= recent_rms.maxlen
                        and not self._residual_clears_echo_floor()
                    ):
                        logger.debug(
                            "STT: Filtering echo-only InterruptionFrame during hands-free TTS"
                        )
                        return True
                # VAD or another processor may deliver the interruption
                # directly, bypassing the speaking-started helper. Preserve
                # the same player-close invariant for that path too.
                self._notify_tts_interrupted()
            return False
        if self._ptt_active:
            # PTT sends its own InterruptionFrame — let it through
            return False
        logger.debug("STT: Filtering unexpected InterruptionFrame (PTT mode, no active PTT)")
        return True

    # ------------------------------------------------------------------
    # Barge-in gate (echo suppression during TTS playback)
    # ------------------------------------------------------------------

    def _is_tts_playing(self) -> bool:
        """Return True if TTS audio is currently being played through the speaker."""
        if self._aec_ref_buf is not None:
            return self._aec_ref_buf.is_active
        return False

    def _get_adaptive_threshold(self) -> float:
        """Return the current barge-in RMS threshold based on the echo floor.

        The threshold adapts to the actual echo residual level measured during
        TTS playback. This handles varying speaker volumes, room acoustics,
        and AEC convergence quality without manual tuning.

        Returns echo_floor * multiplier, clamped to a minimum.
        """
        threshold = max(
            self._echo_floor_rms * self._echo_floor_multiplier,
            self._echo_floor_min,
        )
        return threshold

    def _is_reference_dominated(self) -> bool:
        """Return whether the latest frame is strongly explained by TTS.

        RMS alone cannot distinguish loud speaker echo from a person talking.
        The AEC records the normalized reference correlation for the same
        frame, so the gate can reject reference-dominated frames while leaving
        double-talk frames available to the VAD.
        """
        if not self._is_tts_playing():
            return False
        aec_filter = getattr(self, "_aec_filter", None)
        metrics = getattr(aec_filter, "last_metrics", {}) or {}
        current = self._reference_dominance_from_metrics(metrics)
        if current is False and self._is_measured_double_talk(metrics):
            # A VAD SpeakingStartedFrame already represents sustained speech
            # energy. Do not let earlier AEC warm-up frames turn a current,
            # measured double-talk frame back into an echo classification.
            return False
        if current is not True:
            recent = list(getattr(self, "_echo_dominance_history", ()))
            # A single uncorrelated frame is not enough to call barge-in. If
            # the latest three measured frames, including this frame, are all
            # non-echo, the user has established sustained double-talk and
            # should be allowed through even when earlier frames were echo.
            sequence = recent + [current]
            if len(sequence) >= 3 and sequence[-3:] == [False, False, False]:
                return False
            # Once playback has produced measured echo, keep the gate closed
            # until the three-frame confirmed non-echo streak is complete.
            # Unknown alignment is deliberately conservative here. It cannot
            # approve an interruption while TTS is active.
            if recent:
                return True
        return current is True

    @staticmethod
    def _reference_dominance_from_metrics(metrics: dict) -> bool | None:
        correlation = metrics.get("reference_correlation")
        reference_rms = float(metrics.get("reference_rms", 0.0) or 0.0)
        input_rms = float(metrics.get("input_rms", 0.0) or 0.0)
        residual_rms = float(metrics.get("residual_rms", 0.0) or 0.0)

        # During the first few frames of a new utterance the adaptive filter
        # may not have a stable correlation estimate yet. If the residual is
        # several times larger than the known speaker reference and the raw
        # input is at speech level, that is measured double-talk evidence, not
        # an unknown echo frame. This keeps the initial user word interruptible
        # while the temporal streak below still prevents a one-frame transient.
        if (
            correlation is not None
            and float(correlation) < 0.35
            and reference_rms > 0.0
            and input_rms >= 0.12
            and residual_rms >= reference_rms * 2.5
        ):
            return False

        if correlation is None or float(correlation) < 0.35:
            if (
                reference_rms > 0.0
                and input_rms >= 0.07
                and residual_rms >= reference_rms * 1.35
                and residual_rms <= reference_rms * 2.0
            ):
                return False
            return None

        # Correlation is evidence of a shared component, not proof that the
        # whole frame is echo. Double-talk can remain correlated because the
        # user's voice is mixed with the speaker signal. Only suppress when
        # the measured speaker reference is also large enough to explain the
        # microphone frame relative to the AEC residual.
        if reference_rms <= 0.0 or input_rms <= 0.0:
            # Preserve compatibility with lightweight test doubles and older
            # filters that only exposed correlation.
            return float(correlation) >= 0.7
        return (
            float(correlation) >= 0.45
            and reference_rms >= residual_rms * 1.15
            and reference_rms >= input_rms * 0.55
        )

    @staticmethod
    def _is_measured_double_talk(metrics: dict) -> bool:
        correlation = metrics.get("reference_correlation")
        reference_rms = float(metrics.get("reference_rms", 0.0) or 0.0)
        input_rms = float(metrics.get("input_rms", 0.0) or 0.0)
        residual_rms = float(metrics.get("residual_rms", 0.0) or 0.0)
        if correlation is None or reference_rms <= 0.0:
            return False
        correlation = float(correlation)
        if correlation < 0.35:
            return bool(
                input_rms >= 0.07
                and residual_rms >= reference_rms * 1.35
                and residual_rms <= reference_rms * 2.0
            )

        # Double-talk can retain moderate correlation because both voices are
        # present in the mic frame. In that band, require the mic to be above
        # the reference while keeping the residual below the large, poorly
        # cancelled echo spikes seen in the TTS-only room test.
        return bool(
            correlation < 0.60
            and input_rms >= max(0.07, reference_rms * 1.35)
            and residual_rms >= reference_rms * 1.15
            and residual_rms <= reference_rms * 1.60
        )

    def _record_echo_frame_metrics(self) -> None:
        """Keep a short history of measured echo dominance for VAD decisions."""
        if not self._is_tts_playing():
            self._echo_dominance_history.clear()
            return
        metrics = getattr(getattr(self, "_aec_filter", None), "last_metrics", {}) or {}
        self._echo_dominance_history.append(
            self._reference_dominance_from_metrics(metrics)
        )

    def _update_echo_floor(self, chunk_rms: float):
        """Update the echo floor estimate with a new mic RMS sample.

        Uses an exponential moving average so the floor adapts slowly.

        Only frames the speaker reference explains are learned from, so user
        double-talk cannot inflate the floor. There is no upper RMS clamp:
        loud laptop-speaker echo is exactly the level the floor must track.
        The old 0.06 ceiling left the floor blind to real echo, which is why
        a fixed threshold kept letting echo through as a false barge-in.
        """
        if not self._is_tts_playing():
            return
        if not self._is_reference_dominated():
            return

        self._echo_floor_samples += 1
        if self._echo_floor_samples <= 5:
            # Bootstrap: use a faster alpha for the first few samples
            alpha = 0.3
        else:
            alpha = self._echo_floor_alpha
        self._echo_floor_rms = (1 - alpha) * self._echo_floor_rms + alpha * chunk_rms

    def _turn_taking_metrics(self) -> dict[str, float]:
        """Expose the raw and filtered levels used by the turn-taking gate."""
        metrics = getattr(getattr(self, "_aec_filter", None), "last_metrics", {}) or {}
        return {
            "input_rms": float(metrics.get("input_rms", 0.0) or 0.0),
            "residual_rms": float(metrics.get("residual_rms", 0.0) or 0.0),
            "reference_rms": float(metrics.get("reference_rms", 0.0) or 0.0),
            "reference_correlation": float(metrics.get("reference_correlation", 0.0) or 0.0),
            "threshold": float(self._get_adaptive_threshold()),
        }

    def _check_bargein_energy(self) -> bool:
        """Legacy hook — always allows barge-in.

        The previous 800ms grace period and N-consecutive-chunk energy gate
        made hands-free feel deaf. WebRTC AEC + Pipecat VAD are now the
        authority for turn-taking; this method remains only so older call
        sites / tests keep a stable name.
        """
        return True

    def _hands_free_echo_gate_active(self) -> bool:
        """Echo gate applies only to hands-free (not dictation/PTT) while TTS plays."""
        return (
            self._is_hands_free
            and not self._is_dictating
            and not self._ptt_active
            and self._is_tts_playing()
        )

    def _residual_clears_echo_floor(self) -> bool:
        """True when sustained post-AEC mic energy is above the echo floor.

        Leaked speaker echo after AEC sits around 0.01-0.05 RMS; a person
        talking over TTS produces a residual well above that. Uses the mean of
        the last few frames so one echo spike cannot open the gate.
        """
        hist = self._recent_residual_rms
        if len(hist) < hist.maxlen:
            return False
        return (sum(hist) / len(hist)) >= self._get_adaptive_threshold()

    def _trace_bargein(self, decision: str, reason: str, *, level: str = "info") -> None:
        """One-line decision trace for hands-free barge-in (grep: bargein-trace).

        Records exactly what the gate saw, so a self-cut can be diagnosed from
        the log without guesswork.
        """
        try:
            aec = getattr(self, '_aec_filter', None)
            metrics = getattr(aec, 'last_metrics', {}) or {}
            hist = list(getattr(self, '_recent_residual_rms', ()))
            resid_mean = (sum(hist) / len(hist)) if hist else 0.0
            log = logger.debug if level == "debug" else logger.info
            log(
                "STT bargein-trace: decision=%s reason=%s mode=%s calibrated=%s "
                "corr=%.2f ref=%.3f in=%.3f res=%.3f resid_mean=%.3f thr=%.3f "
                "floor=%.3f dominated=%s streak=%d",
                decision,
                reason,
                getattr(self, '_bargein_mode', '?'),
                bool(getattr(aec, 'calibrated', True)),
                float(metrics.get('reference_correlation', 0.0) or 0.0),
                float(metrics.get('reference_rms', 0.0) or 0.0),
                float(metrics.get('input_rms', 0.0) or 0.0),
                float(metrics.get('residual_rms', 0.0) or 0.0),
                resid_mean,
                self._get_adaptive_threshold(),
                float(getattr(self, '_echo_floor_rms', 0.0) or 0.0),
                self._is_reference_dominated(),
                int(getattr(self, '_bargein_consecutive_count', 0)),
            )
        except Exception:
            pass

    def _should_hold_bargein(self) -> bool:
        """True when a VAD speech onset during TTS must NOT interrupt the agent.

        The VAD cannot tell the user's voice from the agent's own speaker echo;
        this is the discriminator that can. It is deliberately conservative:
        when unsure we hold (miss a quiet barge-in) rather than fire (cut the
        agent off mid-sentence).
        """
        mode = getattr(self, '_bargein_mode', 'smart')
        if mode == 'off':
            return True
        if mode == 'smart':
            aec = getattr(self, '_aec_filter', None)
            if aec is None:
                # External AEC (e.g. rtc.MediaDevices APM) already cleans the
                # mic, so the VAD is authoritative — no in-process
                # discriminator is available or needed.
                return False
            if bool(getattr(aec, 'is_hardware_aec', False)):
                # OS-level hardware AEC (macOS VoiceProcessingIO) cancels echo
                # at the CoreAudio HAL boundary; only filter out quiet clicks/
                # noise floor below real speech level.
                metrics = getattr(aec, 'last_metrics', {}) or {}
                resid_rms = float(
                    metrics.get('residual_rms', metrics.get('input_rms', 0.0)) or 0.0
                )
                return resid_rms < self._HARDWARE_AEC_BARGEIN_MIN_RMS
            # Until the per-device delay is measured the reference is
            # misaligned, so correlation cannot be trusted — hold instead of
            # risking a self-interruption on the first response.
            if not bool(getattr(aec, 'calibrated', True)):
                return True
            metrics = getattr(aec, 'last_metrics', {}) or {}
            in_rms = float(metrics.get('input_rms', 0.0) or 0.0)
            # A quiet frame is never a barge-in. The old floor tie-breaker used
            # a rolling residual average that stayed high after the mic went
            # quiet, which confirmed cuts on in_rms≈0.02 frames.
            if in_rms < self._SMART_BARGEIN_MIN_INPUT_RMS:
                return True
            # The frame correlates with the speaker reference -> it is the
            # agent's own echo. Never override this with energy; the previous
            # floor tie-breaker did, and confirmed barge-ins on dominated frames.
            if self._is_reference_dominated():
                # Echo-like frame. Only a speech-level mic that also clears the
                # learned echo floor counts as the user. The live log showed
                # confirms at in_rms≈0.02 (near silence) where the rolling
                # residual mean was still high; the in_rms guard stops those.
                return not (in_rms >= self._SMART_BARGEIN_MIN_INPUT_RMS and self._residual_clears_echo_floor())
            # Speech-level and not explained by the speaker -> the user.
            return False
        # 'always' = legacy energy-only behaviour
        return not self._residual_clears_echo_floor()

    async def _check_pending_bargein(self, audio_bytes, direction):
        """Complete a deferred barge-in if a SpeakingStartedFrame was held.

        With the energy deaf-gate removed this flag is rarely set. When it is,
        confirm immediately (no grace / consecutive-chunk debounce).
        """
        if audio_bytes:
            try:
                chunk_f32 = np.frombuffer(audio_bytes, dtype=np.int16).astype(np.float32) / 32768.0
                erms = float(np.sqrt(np.mean(chunk_f32 ** 2)))
                self._recent_residual_rms.append(erms)
                if not self._pending_bargein_check:
                    self._update_echo_floor(erms)
            except Exception:
                pass

        if not self._pending_bargein_check:
            return

        if self._ptt_active:
            self._pending_bargein_check = False
            self._bargein_consecutive_count = 0
            return

        if self._is_hands_free and not self._is_dictating:
            mode = getattr(self, '_bargein_mode', 'smart')
            if mode == 'off':
                # Policy forbids interrupting the agent's own TTS.
                return
            if mode == 'smart':
                if self._should_hold_bargein():
                    self._bargein_consecutive_count = 0
                    self._trace_bargein("hold", "echo_or_unknown")
                    return
                # Frame looks like the user — require a sustained run so a
                # single echo/transient frame cannot cut the agent.
                self._bargein_consecutive_count += 1
                if self._bargein_consecutive_count < self._SMART_BARGEIN_CONSECUTIVE_FRAMES:
                    self._trace_bargein("wait", f"streak={self._bargein_consecutive_count}", level="debug")
                    return
            elif not self._residual_clears_echo_floor():
                # 'always' (legacy): energy-only gate.
                self._bargein_consecutive_count = 0
                return

        if not (self._is_hands_free or self._is_dictating):
            self._pending_bargein_check = False
            return

        self._pending_bargein_check = False
        self._bargein_consecutive_count = 0
        mode = "dictation" if self._is_dictating else "hands-free"
        self._trace_bargein("confirm", mode)
        logger.info("STT: Deferred barge-in confirmed (%s) — sustained user speech", mode)

        self._user_speaking = True
        self._audio_buffer = []
        self._pre_buffer.clear()

        synthetic_frame = UserStartedSpeakingFrame()
        await self._on_speaking_started(synthetic_frame, direction)
        if self._is_tts_playing():
            await self._push_bargein_interruption()

            if self._cancel_welcome_callback:
                self._cancel_welcome_callback()

            await self.push_frame(synthetic_frame, direction)

    # ------------------------------------------------------------------
    # Continuous-speech re-interruption
    # ------------------------------------------------------------------

    def _notify_tts_interrupted(self) -> None:
        """Close the desktop player immediately for VAD-driven cut-offs.

        Push-to-talk interruption goes through the command handler, which
        already emits this terminal event. Hands-free interruption originates
        here, so it must publish the same event before the asynchronous
        pipeline interruption is processed.
        """
        if self.event_queue is None:
            return
        try:
            self.event_queue.put(
                ("tts_stopped", {"duration": 0.0, "interrupted": True}),
                block=False,
            )
        except Exception as exc:
            logger.debug("STT: Could not notify player of interrupted TTS: %s", exc)

    async def _check_continuous_speech_interruption(self, audio_bytes, direction):
        """Re-interrupt if the user is still speaking when a new TTS response starts.

        After a barge-in, the user's speech is transcribed and a new LLM response
        begins. If the user keeps talking without pausing, VAD never fires a new
        SpeakingStartedFrame. Interrupt immediately (no energy deaf-gate).
        """
        if not self._user_speaking:
            self._tts_interrupted = False
            return

        if not self._is_tts_playing():
            self._tts_interrupted = False
            return

        if getattr(self, '_bargein_mode', 'smart') == 'off':
            # Policy forbids interrupting the agent's own TTS.
            return

        if self._tts_interrupted or self._ptt_active:
            return

        if not (self._is_hands_free or self._is_dictating):
            return

        logger.info("STT: User still speaking during new TTS — re-interrupting pipeline")
        self._tts_interrupted = True
        self._notify_tts_interrupted()
        await self._push_bargein_interruption()

    # ------------------------------------------------------------------
    # SpeakingStarted / Stopped  (template-method pattern)
    # ------------------------------------------------------------------

    async def _handle_speaking_started(self, frame, direction):
        """Common handling when VAD detects speech onset.

        Returns True if the frame was handled (caller should return).
        Returns False if not applicable (e.g. wrong frame type).
        """
        if not isinstance(frame, SpeakingStartedFrames):
            return False

        # Ignore VAD frames during PTT
        if self._ptt_active:
            return True

        if not (self._is_hands_free or self._is_dictating):
            return True  # neither mode active — swallow

        # Hands-free while TTS plays: the echo gate decides on this frame. A
        # quiet frame (near silence) is never treated as the user, which stops
        # the stale-residual-mean false confirms seen in the live log.
        if self._hands_free_echo_gate_active() and self._should_hold_bargein():
            self._pending_bargein_check = True
            self._bargein_consecutive_count = 0
            self._trace_bargein("defer", "vad_onset")
            return True

        # Turn-taking: WebRTC AEC cleans the mic path; Pipecat VAD + native
        # interruptions are the authority. No energy deaf-gate here.
        mode = "dictation" if self._is_dictating else "hands-free"
        if self._audio_timing is not None:
            self._audio_timing.mark("vad_started")
        pre_buf_ms = len(self._pre_buffer) * 20
        logger.debug(f"STT: User started speaking ({mode}), seeding {pre_buf_ms}ms pre-buffer")

        self._user_speaking = True
        self._audio_buffer = list(self._pre_buffer)

        # Hook: let subclass do service-specific work (e.g. stream pre-buffer
        # to a WebSocket, reset a recognizer, etc.)
        await self._on_speaking_started(frame, direction)

        self._pre_buffer.clear()

        # Only interrupt if TTS is actually playing. When TTS isn't playing
        # (e.g. between responses, or LLM is still generating text), there's
        # nothing to interrupt — firing one just kills the LLM response before
        # any audio is produced. The _check_continuous_speech_interruption
        # method handles the case where TTS starts playing while the user is
        # still talking.
        tts_playing = self._is_tts_playing()
        logger.debug(f"STT: TTS playing check: {tts_playing} (ref_buf.is_active={self._aec_ref_buf.is_active if self._aec_ref_buf else 'N/A'})")
        if tts_playing:
            logger.info("STT: Barge-in confirmed — triggering pipeline interruption")
            self._notify_tts_interrupted()
            await self._push_bargein_interruption()

            # Cancel the welcome message task if it's still running — the pipeline
            # interruption sets _cancelled on the LLM (stops new TextFrames), but
            # the welcome task's asyncio.sleep keeps it alive. Cancel it so
            # LLMFullResponseEndFrame is sent immediately via the finally block.
            if self._cancel_welcome_callback:
                self._cancel_welcome_callback()
                logger.info("STT: Cancelled welcome task via callback (barge-in)")

            # Notify the rest of the pipeline that the user is speaking.
            # Only push when interrupting — the LLM cancels its generation
            # on UserStartedSpeakingFrame, which we don't want when TTS
            # isn't playing (user is just talking between responses).
            await self.push_frame(frame, direction)
        else:
            logger.debug("STT: User speaking but TTS not playing — accumulating audio (no interrupt needed)")

        return True

    async def _handle_speaking_stopped(self, frame, direction):
        """Common handling when VAD detects speech offset.

        Returns True if the frame was handled.
        """
        if not isinstance(frame, SpeakingStoppedFrames):
            return False

        # User stopped speaking — clear any pending barge-in check
        self._pending_bargein_check = False
        self._bargein_consecutive_count = 0

        if not ((self._is_hands_free or self._is_dictating)
                and self._user_speaking and not self._ptt_active):
            # Not in an active hands-free/dictation speaking session
            await self.push_frame(frame, direction)
            return True

        self._user_speaking = False
        if self._audio_timing is not None:
            self._audio_timing.mark("vad_stopped")

        # Hook: subclass processes the accumulated audio
        await self._on_speaking_stopped(frame, direction)

        await self.push_frame(frame, direction)
        return True

    # ------------------------------------------------------------------
    # Hooks for subclasses (override as needed)
    # ------------------------------------------------------------------

    async def _on_speaking_started(self, frame, direction):
        """Called after pre-buffer is seeded, before it's cleared.
        Override to stream pre-buffer to an API, reset recognizers, etc."""
        pass

    async def _on_speaking_stopped(self, frame, direction):
        """Called after _user_speaking is cleared.
        Override to process accumulated audio buffer, get final results, etc."""
        pass

    # ------------------------------------------------------------------
    # Shared PTT buffer & TTS pre-warm helpers
    # ------------------------------------------------------------------

    def _prewarm_tts_on_ptt_release(self) -> None:
        """Pre-warm the active TTS streaming socket immediately upon PTT release."""
        if getattr(self, "_is_dictating", False):
            return
        prepare_reply = getattr(getattr(self, "_tts_service", None), "prepare_reply_connection", None)
        if callable(prepare_reply):
            try:
                prepare_reply()
            except Exception as exc:
                logger.debug("STT: PTT TTS pre-warm skipped: %s", exc)

    def _collect_and_pad_ptt_audio(
        self,
        *,
        min_duration_ms: int = 1000,
        sample_rate: int = 16000,
    ) -> tuple[bytes, float]:
        """Drain ``_ptt_buffer_accumulator`` and pad short PCM clips to ``min_duration_ms``."""
        if not self._ptt_buffer_accumulator:
            return b"", 0.0
        audio_bytes = b"".join(self._ptt_buffer_accumulator)
        self._ptt_buffer_accumulator = []
        if not audio_bytes:
            return b"", 0.0
        bytes_per_second = sample_rate * 2
        duration_ms = (len(audio_bytes) / bytes_per_second) * 1000.0
        if min_duration_ms > 0 and duration_ms < min_duration_ms:
            silence_bytes = int(((min_duration_ms - duration_ms) / 1000.0) * bytes_per_second)
            silence_bytes -= silence_bytes % 2
            if silence_bytes > 0:
                audio_bytes = audio_bytes + (b"\x00" * silence_bytes)
                logger.debug("STT: Padded PTT audio from %.0fms to %dms", duration_ms, min_duration_ms)
        return audio_bytes, duration_ms
