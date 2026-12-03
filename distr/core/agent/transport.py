import asyncio
import logging
from typing import Optional
import numpy as np

logger = logging.getLogger(__name__)
import threading
import uuid
import time
from distr.core.audio.stream_resampler import LinearStreamResampler
from distr.core.audio.time_stretcher import TimeStretcher
from .libs import (
    LocalAudioTransport, LocalAudioInputTransport, LocalAudioOutputTransport, AudioRawFrame, InputAudioRawFrame, EndFrame, TTSStoppedFrame, LLMFullResponseStartFrame, LLMFullResponseEndFrame, TTSStartedFrame, InterruptionFrame,
    librosa, pyaudio, sd
)
from enum import IntEnum, auto

class AudioPlaybackState(IntEnum):
    IDLE = auto()           # No active session
    SYNTHESIZING = auto()   # TTS started, waiting for audio
    PLAYING = auto()        # Receiving and playing audio frames
    DRAINING = auto()       # TTS finished, waiting for buffer/hardware to finish
    COMPLETED = auto()      # Playback finished, safe to close


def _normalize_output_device_name(device_name: Optional[str]) -> str:
    if not device_name:
        return "System Default"
    text = str(device_name).strip()
    if not text or text.lower() in {"system default", "system_default", "default"}:
        return "System Default"
    return text


def _stream_already_closed(exc: BaseException) -> bool:
    """PortAudio raises this when close/stop is called on an already-closed stream."""
    return "stream not open" in str(exc).lower()


class HotSwappableLocalAudioInputTransport(LocalAudioInputTransport):
    """Local audio input transport that supports hot-swapping devices."""

    _STALE_INPUT_CALLBACK_SECS = 2.0

    def __init__(self, py_audio, params):
        super().__init__(py_audio, params)
        self._input_callback_count = 0
        self._input_callback_bytes = 0
        self._input_callback_errors = 0
        self._input_idle_callback_count = 0
        self._input_last_callback_at = 0.0
        self._input_last_callback_peak = 0
        self._input_stream_opened_at = 0.0

    @staticmethod
    def _pa_continue():
        return getattr(pyaudio, "paContinue", 0)

    def _ensure_audio_task_ready(self):
        """Ensure Pipecat's downstream audio queue exists after an idle resume."""
        self._paused = False
        task = getattr(self, "_audio_task", None)
        if task is not None and getattr(task, "done", lambda: False)():
            try:
                exc = task.exception()
            except Exception as exc:
                logger.warning("Audio input task ended unexpectedly and will be recreated: %s", exc)
            else:
                if exc:
                    logger.warning("Audio input task failed and will be recreated: %s", exc)
                else:
                    logger.info("Audio input task ended and will be recreated")
            self._audio_task = None

        if getattr(self, "_audio_task", None) is not None and getattr(self, "_audio_in_queue", None) is None:
            logger.warning("Audio input task is alive but its queue is missing; recreating task")
            self._audio_task = None

        if getattr(self._params, "audio_in_enabled", True) and getattr(self, "_audio_task", None) is None:
            self._create_audio_task()

    def _input_stream_is_active(self) -> bool:
        if not self._in_stream:
            return False
        try:
            return bool(self._in_stream.is_active())
        except Exception:
            return False

    def _input_stream_callback_age(self) -> Optional[float]:
        reference = float(getattr(self, "_input_last_callback_at", 0.0) or 0.0)
        if reference <= 0:
            reference = float(getattr(self, "_input_stream_opened_at", 0.0) or 0.0)
        if reference <= 0:
            return None
        return max(0.0, time.time() - reference)

    def _input_stream_callbacks_stale(self) -> bool:
        age = self._input_stream_callback_age()
        return age is not None and age > self._STALE_INPUT_CALLBACK_SECS

    def _open_input_stream(self):
        """Open and start the PortAudio input stream if it is not already active."""
        if self._in_stream:
            if self._input_stream_is_active() and not self._input_stream_callbacks_stale():
                return
            if self._input_stream_is_active():
                logger.warning(
                    "Audio input stream reports active but callbacks are stale; reopening stream: %s",
                    self.get_input_health(),
                )
            else:
                logger.info("Audio input stream is inactive; reopening stream: %s", self.get_input_health())
            self._close_input_stream()

        if not self._sample_rate:
            self._sample_rate = getattr(self._params, "audio_in_sample_rate", None) or 16000
        num_frames = int(self._sample_rate / 100) * 2  # 20ms of audio
        logger.info(
            "Opening audio input stream: device=%s rate=%s channels=%s frames=%s",
            self._params.input_device_index,
            self._sample_rate,
            self._params.audio_in_channels,
            num_frames,
        )
        try:
            self._in_stream = self._py_audio.open(
                format=self._py_audio.get_format_from_width(2),
                channels=self._params.audio_in_channels,
                rate=self._sample_rate,
                frames_per_buffer=num_frames,
                stream_callback=self._audio_in_callback,
                input=True,
                input_device_index=self._params.input_device_index,
            )
            self._in_stream.start_stream()
        except Exception as e:
            logger.error("Error opening audio input stream: %s", e)
            # open() may have succeeded before start_stream() raised; close it so
            # the device handle is not leaked.
            try:
                if self._in_stream is not None:
                    self._in_stream.stop_stream()
                    self._in_stream.close()
            except Exception:
                pass
            self._in_stream = None
            return
        self._input_stream_opened_at = time.time()
        self._input_last_callback_at = 0.0

    def _audio_in_callback(self, in_data, frame_count, time_info, status):
        """PortAudio callback with health logging around Pipecat enqueue."""
        self._input_callback_count += 1
        self._input_callback_bytes += len(in_data or b"")
        timing = getattr(self, "_audio_timing", None)
        if timing is not None and in_data:
            timing.mark("capture")
        self._input_last_callback_at = time.time()
        if status:
            logger.warning("Audio input callback status: %s", status)

        # Keep CoreAudio warm for instant PTT, but do no Python audio work while
        # capture is logically idle.  Without this guard we converted every
        # buffer with NumPy and scheduled about 50 coroutines per second even
        # though Pipecat would later discard the frames.
        if not bool(getattr(self._params, "audio_in_enabled", True)):
            self._input_idle_callback_count += 1
            self._input_last_callback_peak = 0
            return (None, self._pa_continue())

        if in_data:
            try:
                audio_data = np.frombuffer(in_data, dtype=np.int16)
                self._input_last_callback_peak = int(np.max(np.abs(audio_data))) if audio_data.size else 0
            except Exception:
                self._input_last_callback_peak = 0

        try:
            loop = self.get_event_loop()
            if loop is None or getattr(loop, "is_closed", lambda: False)():
                logger.debug("Audio input callback ignored during shutdown: event loop is closed")
                return (None, self._pa_continue())

            frame = InputAudioRawFrame(
                audio=in_data,
                sample_rate=self._sample_rate,
                num_channels=self._params.audio_in_channels,
            )
            coro = self.push_audio_frame(frame)
            future = asyncio.run_coroutine_threadsafe(
                coro,
                loop,
            )

            def _log_enqueue_failure(done_future):
                try:
                    done_future.result()
                except Exception as exc:
                    if "event loop is closed" in str(exc).lower():
                        logger.debug("Audio input callback enqueue ignored during shutdown: %s", exc)
                        return
                    self._input_callback_errors += 1
                    logger.error("Audio input callback could not enqueue frame: %s", exc, exc_info=True)

            future.add_done_callback(_log_enqueue_failure)
        except Exception as exc:
            if "event loop is closed" in str(exc).lower():
                self._close_unawaited_coro(locals().get("coro"))
                logger.debug("Audio input callback ignored during shutdown: %s", exc)
                return (None, self._pa_continue())
            self._input_callback_errors += 1
            logger.error("Audio input callback failed before enqueue: %s", exc, exc_info=True)

        return (None, self._pa_continue())

    @staticmethod
    def _close_unawaited_coro(coro):
        if coro is None:
            return
        close = getattr(coro, "close", None)
        if close:
            try:
                close()
            except Exception:
                pass

    def _close_input_stream(self):
        """Close the PortAudio input stream if it is open."""
        old_stream = self._in_stream
        self._in_stream = None
        if old_stream:
            try:
                if old_stream.is_active():
                    old_stream.stop_stream()
                old_stream.close()
            except Exception as e:
                logger.error(f"Error closing input stream: {e}")

    def pause_idle_input(self):
        """Stop forwarding mic frames while keeping CoreAudio warm for instant capture."""
        self._params.audio_in_enabled = False
        logger.info("Audio input forwarding paused while idle: %s", self.get_input_health())

    def resume_input(self):
        """Ensure the mic/CoreAudio input stream is ready for capture."""
        was_idle_paused = not bool(getattr(self._params, "audio_in_enabled", True))
        self._params.audio_in_enabled = True
        # Pipecat sets _paused on StopFrame; ensure capture is not stuck paused.
        self._paused = False
        try:
            self._ensure_audio_task_ready()
            if was_idle_paused and self._input_stream_is_active():
                # While idle-paused, callbacks may legitimately stop updating.
                # Trust the warm active stream on resume and let fresh callbacks
                # prove health before deciding to reopen on a later check.
                self._input_last_callback_at = time.time()
            self._open_input_stream()
            logger.info("Audio input stream resumed: %s", self.get_input_health())
        except Exception as e:
            logger.error(f"Error opening input stream: {e}")
            self._in_stream = None

    def get_input_health(self):
        stream_active = self._input_stream_is_active()
        task = getattr(self, "_audio_task", None)
        task_alive = bool(task) and not getattr(task, "done", lambda: False)()
        callback_age = self._input_stream_callback_age()
        return {
            "enabled": bool(getattr(self._params, "audio_in_enabled", False)),
            "stream_active": stream_active,
            "sample_rate": self._sample_rate,
            "device_index": self._params.input_device_index,
            "callbacks": self._input_callback_count,
            "bytes": self._input_callback_bytes,
            "last_peak": self._input_last_callback_peak,
            "last_callback_age_ms": None if callback_age is None else int(callback_age * 1000),
            "callback_errors": self._input_callback_errors,
            "idle_callbacks": self._input_idle_callback_count,
            "stream_callbacks_stale": bool(stream_active and self._input_stream_callbacks_stale()),
            "audio_task_alive": task_alive,
        }

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)

    def _reopen_input_stream(self, device_index: Optional[int]) -> None:
        """Recreate the PortAudio input stream (must run off the asyncio event loop)."""
        self._params.input_device_index = device_index
        self._close_input_stream()
        try:
            if getattr(self._params, "audio_in_enabled", True):
                self._ensure_audio_task_ready()
                self._open_input_stream()
                logger.info(
                    "Input device switched successfully to index %s",
                    device_index,
                )
            else:
                logger.info(
                    "Input device updated to index %s; stream remains paused",
                    device_index,
                )
        except Exception as e:
            logger.error(f"Error opening new input stream: {e}")
            self._in_stream = None

    def set_device(self, device_index: Optional[int], force_refresh: bool = False):
        """Switch the input device on the fly."""
        if self._params.input_device_index == device_index and not force_refresh:
            return

        logger.info(
            "Switching input device to index %s (force_refresh=%s)",
            device_index,
            force_refresh,
        )
        self._reopen_input_stream(device_index)

    def refresh_system_default(self):
        """Re-open the input stream when configured to follow the OS default route."""
        if self._params.input_device_index is not None:
            return
        logger.info("Refreshing input stream for unchanged System Default selection")
        self.set_device(None, force_refresh=True)

    def refresh_device(self, device_index: Optional[int]):
        """A reconnect can reuse the same PortAudio index with a dead stream."""
        self.set_device(device_index, force_refresh=True)

class HotSwappableLocalAudioOutputTransport(LocalAudioOutputTransport):
    """Local audio output transport that supports hot-swapping devices."""
    
    _librosa_available = None
    
    @classmethod
    def _check_librosa(cls):
        """Check if librosa is available and working."""
        if cls._librosa_available is None:
            try:
                if librosa is None:
                    raise ImportError("librosa not imported")
                test_audio = np.array([0.0, 0.1, 0.2, 0.1, 0.0], dtype=np.float32)
                librosa.effects.time_stretch(test_audio, rate=1.0)
                cls._librosa_available = True
            except Exception:
                cls._librosa_available = False
        return cls._librosa_available

    def __init__(self, py_audio, params, event_queue=None, aec_reference_buffer=None, output_device_name=None, aec_filter=None):
        super().__init__(py_audio, params)
        self.event_queue = event_queue
        self._aec_filter = aec_filter
        self._volume = 1.0
        self._speed = 1.0
        self._output_device_name = _normalize_output_device_name(output_device_name)
        self._resolved_output_device_index = getattr(params, 'output_device_index', None)
        self._output_channels = max(1, int(getattr(params, 'audio_out_channels', 1) or 1))
        
        # AEC reference buffer — output audio is pushed here so the input
        # filter can subtract it from the mic signal.
        self._aec_ref_buf = aec_reference_buffer
        
        # Reference to input transport — set by HotSwappableLocalAudioTransport
        # after both transports are created. Kept for diagnostics / future use;
        # hands-free barge-in now relies on Pipecat native interruptions + AEC
        # rather than clearing _allow_interruptions during TTS.
        self._input_transport = None
        
        self._original_sample_rate = getattr(params, 'audio_out_sample_rate', None) or getattr(params, 'output_sample_rate', 24000)
        self._last_frame_sample_rate = self._original_sample_rate
        
        # Initialize TimeStretcher
        self._time_stretcher = TimeStretcher(sample_rate=self._original_sample_rate)
        self._pcm_resampler = LinearStreamResampler()
        self._pcm_resampler.configure(self._original_sample_rate, self._original_sample_rate)
        
        # Playback tracking
        self._total_output_bytes = 0
        self._total_audio_duration = 0.0
        self._tts_session_start_time = None
        self._last_audio_frame_time = None
        self._pending_playback_finished_task = None
        self._playback_task_id = 0
        self._software_audio_start_time = None
        self._stream_start_time = None
        self._hardware_check_disabled = False
        self._resolved_default_output_name = None
        self._last_opened_default_output_name = None
        self._last_output_route_audit_at = 0.0
        self._last_burst_output_bytes = 0  # bytes queued since last TTSStartedFrame
        self._burst_needs_reset = False  # reset burst counter on next audio frame
        self._tts_started_event_emitted = False
        self._playback_id = None
        # Playback watermark: the wall-clock time at which all currently-queued
        # audio will have finished playing.  Accounts for generation gaps
        # (silence between sentences while Kokoro generates the next one).
        self._playback_watermark = 0.0
        
        # Interruption state — on interrupt we drop all audio frames until the
        # next response starts.
        self._pipeline_cut = False
        self._force_silence = False  # When True, write silence instead of audio
        # Response-start timestamp kept for diagnostics. The previous 2s
        # stale-InterruptionFrame bypass was removed so hands-free barge-in
        # is immediate; PTT races are handled by the idle-state guard below.
        self._tts_response_started_at = 0.0
        
        # Stream health tracking — detect dead PortAudio streams and recover
        self._stream_error_count = 0
        self._stream_error_logged = False  # Only log the first error per failure burst
        self._failed_output_device_index = None
        # The parent transport owns the PyAudio instance created at startup.
        # When CoreAudio's device registry changes, output may adopt a fresh
        # instance without disturbing the input transport's live backend.
        self._owns_py_audio = False
        self._pending_output_backend_refresh_name = None
        
        # State machine
        self._state = AudioPlaybackState.IDLE
        self._playback_monitor_task = None
        self._output_idle_task = None
        self._output_shutting_down = False
        self._output_write_started_at = None
        self._output_write_timeout = 2.0
        self._last_output_write_at = None
        self._output_stall_count = 0
        self._output_recovery_count = 0
        self._output_underflow_count = 0
        self._output_opened_at = None

    async def start(self, frame):
        """Start Pipecat's queues without opening a continuously running speaker."""
        from pipecat.transports.base_output import BaseOutputTransport

        self._output_shutting_down = False
        self._output_channels = self._device_output_channels(self._params.output_device_index)
        self._params.audio_out_channels = self._output_channels
        await BaseOutputTransport.start(self, frame)
        await self.set_transport_ready(frame)

    def _close_output_stream(self, *, abort=False):
        """Run only on the output executor, after any outstanding native write.

        Closing an already-closed stream is a no-op (logged at debug, not error).
        """
        stream, self._out_stream = self._out_stream, None
        if stream is None:
            return
        try:
            try:
                active = bool(stream.is_active())
            except Exception as e:
                if _stream_already_closed(e):
                    logger.debug("Output stream already closed: %s", e)
                    return
                raise
            if active:
                abort_stream = getattr(stream, "abort_stream", None)
                if abort and callable(abort_stream):
                    abort_stream()
                else:
                    stream.stop_stream()
        except Exception as e:
            if _stream_already_closed(e):
                logger.debug("Error stopping output stream: %s", e)
            else:
                logger.error("Error stopping output stream: %s", e)
        try:
            stream.close()
        except Exception as e:
            if _stream_already_closed(e):
                logger.debug("Error closing output stream: %s", e)
            else:
                logger.error("Error closing output stream: %s", e)

    async def _close_output_stream_async(self, *, abort=False):
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(self._executor, lambda: self._close_output_stream(abort=abort))

    _OUTPUT_IDLE_SECS = 0.5
    _OUTPUT_WRITE_STALL_SECS = 2.0

    def _schedule_idle_output_release(self):
        task = getattr(self, "_output_idle_task", None)
        if task is None or task.done():
            self._output_idle_task = asyncio.create_task(self._release_idle_output())

    async def _release_idle_output(self):
        """Release after hardware drain, including speech without an end frame."""
        try:
            while self._out_stream is not None:
                await asyncio.sleep(self._OUTPUT_IDLE_SECS)
                queued = any(
                    getattr(sender, "_audio_queue", None) is not None
                    and not sender._audio_queue.empty()
                    for sender in getattr(self, "_media_senders", {}).values()
                )
                last_write = getattr(self, "_last_output_write_at", None)
                last_activity = last_write or getattr(self, "_output_opened_at", None)
                if queued or self._output_write_started_at is not None or last_activity is None:
                    continue
                if time.monotonic() - last_activity < self._OUTPUT_IDLE_SECS:
                    continue
                loop = asyncio.get_running_loop()
                idle_stream = self._out_stream

                def close_if_idle():
                    # A newer write may arrive while release waits on the executor.
                    if (self._out_stream is idle_stream
                            and self._last_output_write_at == last_write
                            and self._output_write_started_at is None):
                        self._close_output_stream()

                await loop.run_in_executor(self._executor, close_if_idle)
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("Transport: Could not release idle output stream")

    async def cancel(self, frame):
        await super().cancel(frame)
        await self._close_output_stream_async(abort=True)

    async def stop(self, frame):
        await super().stop(frame)
        await self._close_output_stream_async()

    def _get_default_output_device_index(self) -> Optional[int]:
        from distr.core.agent.config_loader import resolve_system_default_output_device

        fresh_index, fresh_name = resolve_system_default_output_device()
        if fresh_name:
            self._resolved_default_output_name = fresh_name
            current_index = self._find_output_device_index_by_name(fresh_name)
            if current_index is not None:
                return current_index
            self._pending_output_backend_refresh_name = fresh_name
            logger.warning(
                "Transport: Fresh system default '%s' (index %s) is not present in the "
                "active PyAudio device list; scheduling an output backend refresh",
                fresh_name,
                fresh_index,
            )

        try:
            info = self._py_audio.get_default_output_device_info()
            index = int(info.get("index")) if info is not None else None
            if index is not None and not fresh_name:
                self._resolved_default_output_name = str(info.get("name") or "").strip() or None
            return index
        except Exception as exc:
            logger.warning("Transport: Could not resolve system default output device: %s", exc)
            return None

    def _iter_output_devices(self, py_audio_backend=None):
        backend = py_audio_backend or self._py_audio
        try:
            count = backend.get_device_count()
        except Exception as exc:
            logger.warning("Transport: Could not enumerate output devices: %s", exc)
            return
        for index in range(count):
            try:
                info = backend.get_device_info_by_index(index)
            except Exception:
                continue
            if int(info.get("maxOutputChannels") or 0) > 0:
                yield int(info.get("index", index)), str(info.get("name") or ""), info

    def _find_output_device_index_by_name(
        self,
        configured_name: str,
        py_audio_backend=None,
    ) -> Optional[int]:
        wanted = configured_name.strip().lower()
        output_devices = list(self._iter_output_devices(py_audio_backend))
        for index, name, _info in output_devices:
            if name == configured_name:
                return index
        for index, name, _info in output_devices:
            if name.strip().lower() == wanted:
                return index
        for index, name, _info in output_devices:
            lname = name.strip().lower()
            if wanted in lname or lname in wanted:
                logger.info(
                    "Transport: Output device match (substring): requested '%s' -> using '%s' (index %d)",
                    configured_name,
                    name,
                    index,
                )
                return index
        return None

    def _resolve_configured_output_device_index(self) -> Optional[int]:
        configured_name = _normalize_output_device_name(self._output_device_name)
        if configured_name == "System Default":
            return self._get_default_output_device_index()

        current_index = self._find_output_device_index_by_name(configured_name)
        if current_index is not None:
            return current_index

        try:
            from distr.core.agent.config_loader import resolve_device_index

            fresh_index = resolve_device_index(configured_name, is_input=False, sd_module=sd)
            if fresh_index is not None:
                self._pending_output_backend_refresh_name = configured_name
                logger.warning(
                    "Transport: Output device '%s' exists only in the fresh device list at index %d; "
                    "scheduling an output backend refresh",
                    configured_name,
                    fresh_index,
                )
        except Exception as exc:
            logger.debug("Transport: Fresh output resolver failed for '%s': %s", configured_name, exc)

        logger.warning(
            "Transport: Configured output device '%s' is unavailable; falling back to system default",
            configured_name,
        )
        return self._get_default_output_device_index()

    def _reopen_with_refreshed_output_backend(self, device_name: str) -> Optional[int]:
        """Refresh PortAudio's device registry and open the requested route.

        A PyAudio instance keeps the CoreAudio device list it observed when it
        was created. Bluetooth devices connected later therefore cannot be
        addressed by that instance, even though a fresh sounddevice query sees
        them. Output gets its own refreshed PyAudio instance so input capture
        can continue using the parent transport's original instance.
        """
        try:
            refreshed_backend = pyaudio.PyAudio()
        except Exception as exc:
            logger.error("Transport: Could not refresh the output audio backend: %s", exc)
            return None

        refreshed_index = self._find_output_device_index_by_name(
            device_name,
            py_audio_backend=refreshed_backend,
        )
        if refreshed_index is None:
            try:
                refreshed_backend.terminate()
            except Exception:
                pass
            logger.warning(
                "Transport: Refreshed output backend still does not contain '%s'",
                device_name,
            )
            return None

        previous_backend = self._py_audio
        previous_backend_owned = bool(getattr(self, "_owns_py_audio", False))
        self._py_audio = refreshed_backend
        self._owns_py_audio = True
        self._params.output_device_index = refreshed_index

        if self._reopen_output_stream(refreshed_index):
            self._pending_output_backend_refresh_name = None
            if previous_backend_owned:
                try:
                    previous_backend.terminate()
                except Exception as exc:
                    logger.debug("Transport: Could not close superseded output backend: %s", exc)
            logger.info(
                "Transport: Refreshed output backend and adopted '%s' at index %s",
                device_name,
                refreshed_index,
            )
            return refreshed_index

        self._py_audio = previous_backend
        self._owns_py_audio = previous_backend_owned
        try:
            refreshed_backend.terminate()
        except Exception:
            pass
        return None

    def _describe_output_device(self, device_index: Optional[int]) -> str:
        if device_index is None:
            return "System Default"
        try:
            info = self._py_audio.get_device_info_by_index(device_index)
            return str(info.get("name") or f"index {device_index}")
        except Exception:
            return f"index {device_index}"

    def _output_stream_is_active(self) -> bool:
        if not self._out_stream:
            return False
        try:
            return bool(self._out_stream.is_active())
        except Exception:
            return False

    def _active_output_route(self) -> dict:
        device_index = getattr(self, "_resolved_output_device_index", None)
        started = getattr(self, "_output_write_started_at", None)
        last_write = getattr(self, "_last_output_write_at", None)
        now = time.monotonic()
        state = getattr(self, "_state", AudioPlaybackState.IDLE)
        stalled = started is not None and now - started > getattr(self, "_output_write_timeout", 2.0)
        return {
            "configured_output": _normalize_output_device_name(getattr(self, "_output_device_name", None)),
            "output_device_index": device_index,
            "output_device_name": self._describe_output_device(device_index),
            "system_default_output": getattr(self, "_resolved_default_output_name", None),
            "output_channels": int(getattr(self, "_output_channels", 1) or 1),
            "stream_active": self._output_stream_is_active(),
            "playback_state": state.name,
            "write_in_flight": started is not None,
            "write_stalled": stalled,
            "last_write_age_ms": None if last_write is None else int(max(0, now - last_write) * 1000),
            "write_errors": getattr(self, "_stream_error_count", 0),
            "stall_count": getattr(self, "_output_stall_count", 0),
            "recovery_count": getattr(self, "_output_recovery_count", 0),
            "underflow_count": getattr(self, "_output_underflow_count", 0),
        }

    def _log_output_route(self, *, reason: str, force: bool = False) -> None:
        now = time.time()
        if not force and now - getattr(self, "_last_output_route_audit_at", 0.0) < 1.0:
            return
        self._last_output_route_audit_at = now
        route = self._active_output_route()
        logger.info(
            "Transport: output route for %s: configured='%s' device=%s (%s) "
            "system_default='%s' channels=%s stream_active=%s",
            reason,
            route["configured_output"],
            route["output_device_index"],
            route["output_device_name"],
            route["system_default_output"],
            route["output_channels"],
            route["stream_active"],
        )

    def _ensure_output_stream_for_configured_device(self, *, reason: str) -> None:
        target_index = self._resolve_configured_output_device_index()
        pending_refresh_name = getattr(self, "_pending_output_backend_refresh_name", None)
        if pending_refresh_name:
            refreshed_index = self._reopen_with_refreshed_output_backend(pending_refresh_name)
            if refreshed_index is not None:
                target_index = refreshed_index
        current_index = self._resolved_output_device_index
        target_channels = self._device_output_channels(target_index)
        configured_name = _normalize_output_device_name(self._output_device_name)
        default_name_changed = False
        if configured_name == "System Default":
            resolved_name = getattr(self, "_resolved_default_output_name", None)
            if resolved_name and resolved_name != getattr(self, "_last_opened_default_output_name", None):
                default_name_changed = True
        channel_count_changed = (
            int(getattr(self, "_output_channels", 1) or 1) != target_channels
            or int(getattr(self._params, "audio_out_channels", 1) or 1) != target_channels
        )
        if (
            self._output_stream_is_active()
            and current_index == target_index
            and self._params.output_device_index == target_index
            and not default_name_changed
            and not channel_count_changed
            and not getattr(self, "_pending_output_backend_refresh_name", None)
        ):
            return
        if (
            self._output_stream_is_active()
            and getattr(self, "_failed_output_device_index", None) == target_index
            and not default_name_changed
        ):
            return

        logger.info(
            "Transport: Refreshing output stream for %s: configured='%s' current=%s target=%s (%s) "
            "channels=%s current_channels=%s",
            reason,
            self._output_device_name,
            current_index,
            target_index,
            self._describe_output_device(target_index),
            target_channels,
            getattr(self, "_output_channels", None),
        )
        self._params.output_device_index = target_index
        if not self._reopen_output_stream(target_index):
            self._failed_output_device_index = target_index
            self._try_fallback_output_stream(target_index)
        if configured_name == "System Default":
            self._last_opened_default_output_name = getattr(self, "_resolved_default_output_name", None)

    async def _ensure_output_stream_ready_async(self, *, reason: str):
        if hasattr(self, '_executor'):
            loop = asyncio.get_event_loop()
            await loop.run_in_executor(
                self._executor,
                lambda: self._ensure_output_stream_for_configured_device(reason=reason),
            )
            return
        self._ensure_output_stream_for_configured_device(reason=reason)

    async def _abort_output_stream_async(self) -> None:
        """Flush and release the speaker without restarting an idle stream."""
        if getattr(self, "_out_stream", None) is not None:
            await self._close_output_stream_async(abort=True)

    async def _ready_to_emit_confirmed_tts_started(self) -> bool:
        """Confirm the output stream is alive before surfacing playback UI."""
        if self._output_stream_is_active():
            return True

        logger.warning(
            "Transport: Output stream inactive when audible audio arrived; refreshing before tts_started",
        )
        await self._ensure_output_stream_ready_async(reason="audible audio before tts_started")
        if self._output_stream_is_active():
            self._schedule_idle_output_release()
            return True

        logger.warning(
            "Transport: Output stream still inactive after refresh; deferring confirmed tts_started",
        )
        return False

    def set_base_vad_confidence(self, confidence: float):
        """No-op — echo gate in STT service handles suppression."""
        pass

    def set_volume(self, volume: float):
        """Set volume multiplier (0.0 to 1.0)."""
        self._volume = max(0.0, min(1.0, volume))
        logger.debug(f"Transport output volume set to {self._volume:.2f}")
    
    def _map_speed(self, ui_speed: float) -> float:
        """Map UI speed (0.5-2.0) to narrower internal effective speed (0.8-1.4)."""
        return 1.0 + (ui_speed - 1.0) * 0.4

    def _effective_playback_speed(self) -> float:
        return self._map_speed(self._speed)

    def _uses_time_stretch(self) -> bool:
        return abs(self._effective_playback_speed() - 1.0) >= 0.01

    async def _process_playback_audio(self, audio_data: np.ndarray) -> np.ndarray:
        """Apply time-stretch only when playback speed is not 1.0x (avoids block-edge crackle)."""
        if len(audio_data) == 0:
            return audio_data
        if not self._uses_time_stretch():
            return audio_data
        return await self._time_stretcher.async_process(audio_data, self._effective_playback_speed())

    async def _flush_playback_tail(self) -> np.ndarray:
        if not self._uses_time_stretch():
            return np.array([], dtype=np.float32)
        return await self._time_stretcher.async_flush()

    def set_speed(self, speed: float):
        """Set playback speed multiplier (0.5 to 2.0)."""
        self._speed = max(0.5, min(2.0, speed))
        mapped_speed = self._map_speed(self._speed)
        logger.debug(f"Transport output speed set to {self._speed:.2f}x (Mapped: {mapped_speed:.2f}x)")

    def _begin_tts_response(self):
        """Unmute for a new spoken response."""
        self._pipeline_cut = False
        self._force_silence = False
        self._tts_response_started_at = time.monotonic()

    def _ensure_frame_attributes(self, frame):
        """Ensure frame has required attributes for BaseOutputTransport."""
        if not hasattr(frame, 'transport_destination'):
            frame.transport_destination = None
        if not hasattr(frame, 'pts'):
            frame.pts = None
        if not hasattr(frame, 'id'):
            frame.id = str(uuid.uuid4())

    @staticmethod
    def _decode_pcm16_mono(
        audio: bytes,
        source_channels: int,
    ) -> np.ndarray:
        """Decode a PCM16 frame to mono float32 without resampling."""
        audio_data = np.frombuffer(audio, dtype=np.int16).astype(np.float32) / 32768.0
        channels = max(1, int(source_channels or 1))
        if channels > 1:
            usable = (len(audio_data) // channels) * channels
            audio_data = audio_data[:usable].reshape(-1, channels).mean(axis=1)
        return audio_data

    def _decode_and_resample_frame(
        self,
        audio: bytes,
        source_rate: int,
        source_channels: int,
    ) -> np.ndarray:
        """Decode PCM16 and resample continuously to the transport output rate."""
        source_rate = int(source_rate or self._original_sample_rate)
        if source_rate != self._last_frame_sample_rate:
            self._pcm_resampler.reset()
            self._last_frame_sample_rate = source_rate

        decoded = self._decode_pcm16_mono(audio, source_channels)
        if len(decoded) == 0:
            return decoded

        self._pcm_resampler.configure(source_rate, self._original_sample_rate)
        if source_rate == self._original_sample_rate:
            return decoded
        return self._pcm_resampler.process(decoded)

    def _flush_resampler_tail(self) -> np.ndarray:
        """Flush any buffered resampler samples at sentence/response boundaries."""
        if self._original_sample_rate <= 0:
            return np.array([], dtype=np.float32)
        self._pcm_resampler.configure(self._last_frame_sample_rate, self._original_sample_rate)
        return self._pcm_resampler.flush()

    def _output_buffer_frames(self) -> int:
        """PortAudio output buffer size (~40ms) to reduce Bluetooth underruns."""
        rate = int(getattr(self, "_sample_rate", None) or self._original_sample_rate or 24000)
        return max(512, int(rate * 0.04))

    def _device_output_channels(self, device_index: Optional[int]) -> int:
        """Choose a channel count accepted by the current CoreAudio device."""
        try:
            if device_index is None:
                info = self._py_audio.get_default_output_device_info()
            else:
                info = self._py_audio.get_device_info_by_index(device_index)
            max_channels = int(info.get("maxOutputChannels") or 0)
        except Exception:
            max_channels = int(getattr(self._params, "audio_out_channels", 1) or 1)
        return 2 if max_channels >= 2 else 1

    def _pcm16_bytes_for_output_channels(self, mono_audio: np.ndarray) -> bytes:
        """Encode mono float audio as PCM16 matching the active output stream."""
        channels = max(1, int(getattr(self, "_output_channels", 1) or 1))
        clipped = np.clip(mono_audio, -1.0, 1.0)
        if channels >= 2:
            clipped = np.repeat(clipped[:, None], channels, axis=1)
        return (clipped * 32767.0).astype(np.int16).tobytes()

    async def write_audio_frame(self, frame) -> bool:
        """Serialize open/write/recovery and detect native writes that stop progressing."""
        if getattr(self, "_output_shutting_down", False):
            return False
        if self._force_silence:
            # Interrupted sink frames must not reopen the speaker with silence.
            return False
        if not frame.audio:
            return True
        if self._out_stream is None and not any(frame.audio):
            return True
        channels = max(1, int(getattr(frame, "num_channels", 1) or 1))
        duration = len(frame.audio) / (2 * channels * max(1, self._sample_rate))
        self._output_write_timeout = max(self._OUTPUT_WRITE_STALL_SECS, duration * 2)
        self._output_write_started_at = time.monotonic()

        def write():
            try:
                if not self._output_stream_is_active():
                    self._ensure_output_stream_for_configured_device(reason="playback write")
                if self._out_stream is None:
                    raise OSError("No output stream could be opened")
                # PyAudio otherwise silently ignores output underflows.
                self._out_stream.write(frame.audio, exception_on_underflow=True)
                self._last_output_write_at = time.monotonic()
                return True
            except Exception as exc:
                if isinstance(exc, OSError) and exc.errno == getattr(pyaudio, "paOutputUnderflowed", -9980):
                    # Pa_WriteStream transferred this buffer; the error reports
                    # an earlier gap. Do not replay or discard the current chunk.
                    self._output_underflow_count = getattr(self, "_output_underflow_count", 0) + 1
                    self._last_output_write_at = time.monotonic()
                    if self._output_underflow_count == 1 or self._output_underflow_count % 50 == 0:
                        logger.warning("Transport: Output underflow (count=%d)", self._output_underflow_count)
                    return True
                self._stream_error_count += 1
                logger.warning("Transport: Output write failed: %s; releasing stream", exc)
                self._close_output_stream(abort=True)
                self._output_recovery_count = getattr(self, "_output_recovery_count", 0) + 1
                return False
            finally:
                self._output_write_started_at = None

        future = asyncio.get_running_loop().run_in_executor(self._executor, write)

        def write_finished(completed):
            # The caller may be cancelled while the native write is still
            # running. It still needs an idle release once that write returns.
            try:
                completed.result()
            except (Exception, asyncio.CancelledError):
                return
            if self._out_stream is not None and not getattr(self, "_output_shutting_down", False):
                self._schedule_idle_output_release()

        future.add_done_callback(write_finished)
        done, _ = await asyncio.wait({future}, timeout=self._output_write_timeout)
        if not done:
            self._output_stall_count = getattr(self, "_output_stall_count", 0) + 1
            logger.error("Transport: Output write stalled for %.2fs; native stream still reports active=%s",
                         self._output_write_timeout, self._output_stream_is_active())
            # Never close PortAudio concurrently with a stuck native write. The
            # heartbeat remains responsive and reports write_stalled until it returns.
        result = await asyncio.shield(future)
        if result:
            self._stream_error_count = 0
            self._stream_error_logged = False
        return result

    async def _recover_output_stream(self):
        """Release an unhealthy stream; actual playback will reopen it."""
        def recover():
            self._close_output_stream(abort=True)
            self._output_recovery_count = getattr(self, "_output_recovery_count", 0) + 1

        await asyncio.get_running_loop().run_in_executor(self._executor, recover)

    async def _transition_to(self, new_state: AudioPlaybackState):
        """Handle state transitions and side effects."""
        if self._state == new_state:
            return
            
        old_state = self._state
        self._state = new_state
        logger.debug(f"Transport: {old_state.name} -> {new_state.name}")
        
        if new_state == AudioPlaybackState.IDLE:
            if self._playback_monitor_task and not self._playback_monitor_task.done():
                self._playback_monitor_task.cancel()
                self._playback_monitor_task = None
            self._total_output_bytes = 0
            self._total_audio_duration = 0.0
            self._tts_session_start_time = None
            self._software_audio_start_time = None
            self._stream_start_time = None
            self._playback_watermark = 0.0
            self._tts_started_event_emitted = False
            
        elif new_state == AudioPlaybackState.SYNTHESIZING:
            if self._playback_monitor_task and not self._playback_monitor_task.done():
                self._playback_monitor_task.cancel()
                self._playback_monitor_task = None
            # Always clear pipeline cut — new TTS session means new response.
            self._pipeline_cut = False
            # Always reset trackers on new TTS session — even if the previous
            # response was still DRAINING.  Stale counters cause the duration
            # to accumulate across responses ("stacking").
            self._total_output_bytes = 0
            self._total_audio_duration = 0.0
            self._tts_session_start_time = time.time()
            self._software_audio_start_time = None
            self._stream_start_time = None
            self._playback_watermark = 0.0
            self._tts_started_event_emitted = False
            
        elif new_state == AudioPlaybackState.DRAINING:
            if self._playback_monitor_task and not self._playback_monitor_task.done():
                self._playback_monitor_task.cancel()
            loop = asyncio.get_event_loop()
            self._playback_monitor_task = loop.create_task(self._wait_for_playback_complete())

    # Hardware buffer drain margin.  PyAudio's blocking write() returns once
    # the data is accepted into the OS/driver buffer (often ~100–250 ms).
    # Keep a small tail so AEC/mic does not open on speaker echo; avoid long
    # “dead air” after TTS ends (player + idle UX).
    _PLAYBACK_BUFFER_MARGIN = 0.35
    # Floor only when the watermark is already in the past (no queued audio).
    _PLAYBACK_MIN_WAIT = 0.22

    async def _wait_for_playback_complete(self):
        """Wait for playback to finish using the playback watermark.
        
        The watermark tracks the wall-clock time at which all queued audio
        will have finished playing, correctly accounting for generation gaps
        (silence between sentences while Kokoro synthesises the next one).
        """
        task_id = getattr(self, '_playback_task_id', 0) + 1
        self._playback_task_id = task_id

        try:
            now = time.time()
            remaining = self._playback_watermark - now
            # Wait for queued audio + driver buffer; do not add a second large
            # floor on top of a positive remaining (that doubled tail latency).
            sleep_secs = remaining + self._PLAYBACK_BUFFER_MARGIN
            if sleep_secs < self._PLAYBACK_MIN_WAIT:
                sleep_secs = self._PLAYBACK_MIN_WAIT

            logger.debug(
                f"Transport: [Complete {task_id}] output_bytes={self._total_output_bytes}, "
                f"total_audio={self._total_audio_duration:.3f}s, "
                f"watermark_remaining={remaining:.3f}s, "
                f"sleep={sleep_secs:.3f}s"
            )
            await asyncio.sleep(sleep_secs)

            # NOW deactivate AEC — the speaker hardware has finished draining.
            # Before this point, echo from the tail-end of TTS playback could
            # leak into the mic and trigger false VAD → STT transcription.
            if self._aec_ref_buf is not None:
                self._aec_ref_buf.set_active(False)

            await self._transition_to(AudioPlaybackState.COMPLETED)
            if self.event_queue:
                self.event_queue.put(
                    ('playback_finished', {'playback_id': self._playback_id}),
                    block=False,
                )
            logger.debug(f"Transport: [Complete {task_id}] Emitted playback_finished")

        except asyncio.CancelledError:
            logger.debug(f"Transport: [Complete {task_id}] Cancelled")
            # AEC deactivation handled by InterruptionFrame handler
        except Exception as e:
            logger.error(f"Transport: [Complete {task_id}] Error: {e}", exc_info=True)
            # Deactivate AEC on error to avoid stuck state
            if self._aec_ref_buf is not None:
                self._aec_ref_buf.set_active(False)
            if self.event_queue:
                self.event_queue.put(
                    ('playback_finished', {'playback_id': self._playback_id}),
                    block=False,
                )

    async def wait_for_playback_idle(self, timeout: float = 10.0) -> None:
        """Block until current TTS playback has drained (or timeout)."""
        deadline = time.time() + max(0.5, float(timeout or 10.0))
        poll = 0.05

        while time.time() < deadline:
            state = self._state
            if state in (AudioPlaybackState.IDLE, AudioPlaybackState.COMPLETED):
                break

            if state == AudioPlaybackState.DRAINING:
                remaining = self._playback_watermark - time.time()
                sleep_secs = remaining + self._PLAYBACK_BUFFER_MARGIN
                if sleep_secs < self._PLAYBACK_MIN_WAIT:
                    sleep_secs = self._PLAYBACK_MIN_WAIT
                sleep_secs = min(sleep_secs, max(0.0, deadline - time.time()))
                if sleep_secs > 0:
                    await asyncio.sleep(sleep_secs)
                break

            if state in (AudioPlaybackState.SYNTHESIZING, AudioPlaybackState.PLAYING):
                remaining = self._playback_watermark - time.time()
                if remaining > 0:
                    await asyncio.sleep(min(remaining + self._PLAYBACK_BUFFER_MARGIN, poll))
                else:
                    await asyncio.sleep(poll)
                continue

            await asyncio.sleep(poll)

        tail = min(self._PLAYBACK_MIN_WAIT, max(0.0, deadline - time.time()))
        if tail > 0:
            await asyncio.sleep(tail)

    async def process_frame(self, frame, direction):
        self._ensure_frame_attributes(frame)

        # ── LLMFullResponseStartFrame ───────────────────────────────────
        # Control frame (not SystemFrame): can sit behind a delayed PTT
        # InterruptionFrame. Mark the response now so that interrupt is stale.
        if isinstance(frame, LLMFullResponseStartFrame):
            self._begin_tts_response()
            await super().process_frame(frame, direction)
            return
        
        # ── TTSStartedFrame ─────────────────────────────────────────────
        if isinstance(frame, TTSStartedFrame):
            logger.debug(
                "Transport: TTSStartedFrame state=%s pipeline_cut=%s",
                self._state.name, self._pipeline_cut,
            )
            # Signal AEC that speaker is active
            if self._aec_ref_buf is not None:
                self._aec_ref_buf.set_active(True)
            # Keep Pipecat native interruptions enabled during TTS so
            # hands-free barge-in is authoritative (AEC cleans the mic path).

            # New response starting — clear any leftover interrupt state
            self._pipeline_cut = False
            self._force_silence = False
            self._stream_error_count = 0
            self._stream_error_logged = False

            # Only reset session counters for a genuinely NEW response
            # (IDLE/COMPLETED/DRAINING).  Kokoro yields TTSStartedFrame
            # per-sentence, so mid-response (SYNTHESIZING/PLAYING) we must
            # NOT wipe the accumulated counters — that would make
            # _wait_for_playback_complete think only the last sentence
            # exists, causing premature player close.
            if self._state in (AudioPlaybackState.IDLE, AudioPlaybackState.COMPLETED, AudioPlaybackState.DRAINING):
                self._playback_id = str(uuid.uuid4())
                await self._transition_to(AudioPlaybackState.SYNTHESIZING)
                self._pcm_resampler.reset()
                self._last_frame_sample_rate = self._original_sample_rate
            else:
                # Mid-response sentence boundary — just reset the burst
                # counter so it tracks only this sentence's bytes.
                logger.debug("Transport: TTSStartedFrame mid-response (state=%s) — keeping session counters", self._state.name)

            # Reset per-burst byte counter so we can measure the last sentence
            self._last_burst_output_bytes = 0
            self._burst_needs_reset = False
        
        # ── InterruptionFrame ───────────────────────────────────────────
        elif isinstance(frame, InterruptionFrame):
            timing = getattr(self, "_audio_timing", None)
            if timing is not None:
                timing.mark("interruption_acknowledged")
            if self._state in (AudioPlaybackState.IDLE, AudioPlaybackState.COMPLETED):
                # PTT always broadcasts InterruptionFrame, even when nothing is
                # playing. Dumping the process queue here deletes the
                # LLMFullResponseStartFrame / audio for the command just captured.
                logger.debug("Transport: InterruptionFrame while idle — keeping queued response frames")
                self._force_silence = False
                return
            logger.debug("Transport: Interrupted")
            # Signal AEC that speaker stopped
            if self._aec_ref_buf is not None:
                self._aec_ref_buf.set_active(False)
            
            # Cancel pending playback_finished
            if self._pending_playback_finished_task and not self._pending_playback_finished_task.done():
                self._pending_playback_finished_task.cancel()
                self._pending_playback_finished_task = None

            # Flush TimeStretcher (discard buffered audio)
            try:
                await self._flush_playback_tail()
            except Exception as e:
                logger.error(f"Transport: Error flushing TimeStretcher: {e}")
            self._pcm_resampler.reset()
            self._last_frame_sample_rate = self._original_sample_rate

            # Drop all audio frames until the next response starts.
            self._pipeline_cut = True
            self._force_silence = True
            await self._transition_to(AudioPlaybackState.IDLE)

            # Abort the PyAudio output stream to kill any buffered audio
            # that's still playing in the OS/driver buffer. The await is
            # intentional: scheduling this in the background closes the UI,
            # but lets already-buffered TTS continue playing after barge-in.
            # Running the operation on the same executor as writes avoids a
            # concurrent PortAudio stop/write and lets the interrupt complete
            # only after the stream has been flushed.
            self._stream_error_count = 0
            self._stream_error_logged = False
            try:
                await self._abort_output_stream_async()
            except Exception:
                pass

            # CRITICAL: Pass InterruptionFrame to Pipecat's base transport so it
            # clears its internal frame queue (_start_interruption → __reset_process_queue).
            # Without this, queued audio frames from the old response survive and
            # play on top of the next response ("stacking" / overlapping audio).
            await super().process_frame(frame, direction)
        
        # ── TTSStoppedFrame / EndFrame / LLMFullResponseEndFrame ────────
        elif isinstance(frame, (TTSStoppedFrame, EndFrame, LLMFullResponseEndFrame)):
            # Keep AEC reference buffer active until playback actually finishes.
            # The speaker hardware buffer still has audio draining — if we
            # deactivate AEC now, the mic picks up the tail-end echo as
            # "user speech" (the agent transcribes its own TTS output).
            if isinstance(frame, (EndFrame, LLMFullResponseEndFrame)):
                # DON'T deactivate AEC here — do it in _wait_for_playback_complete
                # after the hardware has finished draining.
                pass

        # ── Flush audio buffer on TTS lifecycle frames ──────────────────
        if isinstance(frame, (TTSStoppedFrame, EndFrame, LLMFullResponseEndFrame)):
            frame_type = type(frame).__name__
            
            if isinstance(frame, TTSStoppedFrame):
                # Per-sentence — flush buffer, consume frame (don't pass through)
                remaining_audio = await self._flush_playback_tail()
                resample_tail = self._flush_resampler_tail()
                if len(resample_tail) > 0:
                    remaining_audio = (
                        resample_tail
                        if len(remaining_audio) == 0
                        else np.concatenate((remaining_audio, resample_tail))
                    )
                if len(remaining_audio) > 0:
                    tail_duration = len(remaining_audio) / self._original_sample_rate
                    if self._volume != 1.0:
                        remaining_audio = remaining_audio * self._volume
                    remaining_audio = np.clip(remaining_audio, -1.0, 1.0)
                    output_bytes = self._pcm16_bytes_for_output_channels(remaining_audio)
                    self._total_output_bytes += len(output_bytes)
                    self._last_burst_output_bytes += len(output_bytes)
                    self._total_audio_duration += tail_duration
                    # Advance watermark for flushed tail audio
                    now_wm = time.time()
                    if self._playback_watermark < now_wm:
                        self._playback_watermark = now_wm + tail_duration
                    else:
                        self._playback_watermark += tail_duration
                    tail_frame = AudioRawFrame(
                        audio=output_bytes,
                        sample_rate=self._original_sample_rate,
                        num_channels=self._output_channels
                    )
                    tail_frame.id = str(uuid.uuid4())
                    tail_frame.transport_destination = getattr(frame, 'transport_destination', None)
                    tail_frame.pts = getattr(frame, 'pts', None)
                    await super().process_frame(tail_frame, direction)
                # Mark that a sentence boundary passed — the burst counter
                # will be reset when the *next* sentence's first audio frame
                # arrives.  We can't reset here because _wait_for_playback_complete
                # needs the last sentence's byte count, and TTSStoppedFrame fires
                # AFTER that sentence's audio frames.
                self._burst_needs_reset = True
                return  # Consume TTSStoppedFrame
            else:
                # End of full response
                logger.debug(
                    "Transport: %s - vol=%.2f, pipeline_cut=%s, total_audio=%.3f, state=%s",
                    frame_type, self._volume, self._pipeline_cut,
                    self._total_audio_duration, self._state.name,
                )
            
            # Flush remaining audio
            remaining_audio = await self._flush_playback_tail()
            resample_tail = self._flush_resampler_tail()
            if len(resample_tail) > 0:
                remaining_audio = (
                    resample_tail
                    if len(remaining_audio) == 0
                    else np.concatenate((remaining_audio, resample_tail))
                )
            if len(remaining_audio) > 0:
                tail_duration = len(remaining_audio) / self._original_sample_rate
                if self._volume != 1.0:
                    remaining_audio = remaining_audio * self._volume
                remaining_audio = np.clip(remaining_audio, -1.0, 1.0)
                output_bytes = self._pcm16_bytes_for_output_channels(remaining_audio)
                self._total_output_bytes += len(output_bytes)
                self._last_burst_output_bytes += len(output_bytes)
                self._total_audio_duration += tail_duration
                # Advance watermark for flushed tail audio
                now_wm = time.time()
                if self._playback_watermark < now_wm:
                    self._playback_watermark = now_wm + tail_duration
                else:
                    self._playback_watermark += tail_duration
                tail_frame = AudioRawFrame(
                    audio=output_bytes,
                    sample_rate=self._original_sample_rate,
                    num_channels=self._output_channels
                )
                tail_frame.id = str(uuid.uuid4())
                tail_frame.transport_destination = getattr(frame, 'transport_destination', None)
                tail_frame.pts = getattr(frame, 'pts', None)
                await super().process_frame(tail_frame, direction)
            
            # Schedule playback_finished on full response end
            if isinstance(frame, (LLMFullResponseEndFrame, EndFrame)):
                if self._total_output_bytes <= 0:
                    # Common when a response is interrupted before any audio is emitted.
                    if self._pipeline_cut or self._state == AudioPlaybackState.IDLE:
                        logger.debug("Transport: No audio produced after interruption, finishing immediately")
                    else:
                        logger.warning("Transport: No audio produced, finishing immediately")
                    if self._aec_ref_buf is not None:
                        self._aec_ref_buf.set_active(False)
                    await self._transition_to(AudioPlaybackState.COMPLETED)
                    if self.event_queue:
                        self.event_queue.put(
                            ('playback_finished', {'playback_id': self._playback_id}),
                            block=False,
                        )
                else:
                    await self._transition_to(AudioPlaybackState.DRAINING)

        # ── Audio frames ────────────────────────────────────────────────
        is_audio_frame = (hasattr(frame, 'audio') and isinstance(frame.audio, bytes) and len(frame.audio) > 0 and 
            hasattr(frame, 'sample_rate') and hasattr(frame, 'num_channels'))
        
        # Drop audio while pipeline is cut (interrupted).
        # If TTSStartedFrame was missed, the first audio frame of a new
        # response clears the cut automatically.
        if is_audio_frame and self._pipeline_cut:
            # Check if this looks like a new response (state is IDLE/COMPLETED
            # after interrupt). TTS services sometimes don't push TTSStartedFrame.
            if self._state in (AudioPlaybackState.IDLE, AudioPlaybackState.COMPLETED):
                logger.debug("Transport: First audio after interrupt — treating as new session")
                self._pipeline_cut = False
                self._force_silence = False
                await self._transition_to(AudioPlaybackState.SYNTHESIZING)
                # Fall through to process the frame
            else:
                return  # Still in old response, drop
            
        if is_audio_frame and self._state in (AudioPlaybackState.IDLE, AudioPlaybackState.COMPLETED):
            # TTS can push EndFrame before queued audio frames are processed (pipecat
            # ordering). Audio still plays but the player never opened because we
            # already marked the response COMPLETED with zero bytes.
            logger.debug(
                "Transport: First audio in %s — starting playback session",
                self._state.name,
            )
            self._pipeline_cut = False
            self._force_silence = False
            self._tts_started_event_emitted = False
            self._playback_id = str(uuid.uuid4())
            # Some TTS paths skipped TTSStartedFrame; mirror its side effects here.
            await self._ensure_output_stream_ready_async(reason="first audio frame")
            self._log_output_route(reason="first audio frame", force=True)
            if self._aec_ref_buf is not None:
                self._aec_ref_buf.set_active(True)
            if self._state == AudioPlaybackState.COMPLETED:
                self._total_output_bytes = 0
                self._total_audio_duration = 0.0
                self._playback_watermark = 0.0
                self._tts_session_start_time = time.time()
                self._software_audio_start_time = None
                self._stream_start_time = None
            await self._transition_to(AudioPlaybackState.SYNTHESIZING)
            
        if is_audio_frame:
            try:
                # If a sentence boundary passed (TTSStoppedFrame), reset the
                # burst counter now — this audio frame is the first of the
                # next sentence.
                if self._burst_needs_reset:
                    self._last_burst_output_bytes = 0
                    self._burst_needs_reset = False

                channels = max(1, int(getattr(frame, 'num_channels', 1) or 1))
                sample_rate = int(getattr(frame, 'sample_rate', self._original_sample_rate) or self._original_sample_rate)
                audio_data = self._decode_and_resample_frame(
                    frame.audio,
                    sample_rate,
                    channels,
                )
                
                if len(audio_data) > 0:
                    frame_duration = len(audio_data) / self._original_sample_rate
                    self._total_audio_duration += frame_duration
                    self._last_audio_frame_time = time.time()
                    
                    if self._tts_session_start_time is None:
                        self._tts_session_start_time = time.time()
                        
                    if self._state == AudioPlaybackState.SYNTHESIZING:
                        await self._transition_to(AudioPlaybackState.PLAYING)
                
                processed_audio = await self._process_playback_audio(audio_data)
                
                if len(processed_audio) > 0:
                    if self._volume != 1.0:
                        processed_audio = processed_audio * self._volume
                    
                    processed_audio = np.clip(processed_audio, -1.0, 1.0)
                    output_bytes = self._pcm16_bytes_for_output_channels(processed_audio)
                    
                    # Compute actual output duration (after time-stretching)
                    output_duration = len(processed_audio) / self._original_sample_rate
                    
                    # Advance playback watermark using output duration.
                    # If the queue was empty (generation gap), start from now.
                    now_wm = time.time()
                    if self._playback_watermark < now_wm:
                        self._playback_watermark = now_wm + output_duration
                    else:
                        self._playback_watermark += output_duration
                    
                    frame.audio = output_bytes
                    frame.sample_rate = self._original_sample_rate
                    frame.num_channels = self._output_channels
                    self._total_output_bytes += len(output_bytes)
                    self._last_burst_output_bytes += len(output_bytes)
                    
                    has_audible_samples = bool(np.max(np.abs(processed_audio)) > 1e-4)
                    should_emit_tts_started = (
                        not self._tts_started_event_emitted
                        and self.event_queue
                        and has_audible_samples
                        and self._state not in (AudioPlaybackState.DRAINING, AudioPlaybackState.COMPLETED)
                    )
                    ready_to_confirm_tts_started = (
                        should_emit_tts_started
                        and await self._ready_to_emit_confirmed_tts_started()
                    )
                    
                    await super().process_frame(frame, direction)

                    # Stamp the reference after the output transport accepts
                    # the frame. Pushing before the blocking device write
                    # makes the reference lead the acoustic signal by the
                    # driver's queued audio, which breaks AEC alignment.
                    if self._aec_ref_buf is not None:
                        self._aec_ref_buf.push(processed_audio)

                    if (
                        ready_to_confirm_tts_started
                        and self._output_stream_is_active()
                        and not self._tts_started_event_emitted
                    ):
                        try:
                            route = self._active_output_route()
                            self.event_queue.put(
                                (
                                    'tts_started',
                                    {
                                        'source': 'transport',
                                        'playback_id': self._playback_id,
                                        'bytes': len(output_bytes),
                                        'sample_rate': self._original_sample_rate,
                                        **route,
                                    },
                                ),
                                block=False,
                            )
                            self._tts_started_event_emitted = True
                            logger.info(
                                "Transport: emitted confirmed tts_started after output write "
                                "bytes=%d sample_rate=%s device=%s (%s) channels=%s",
                                len(output_bytes),
                                self._original_sample_rate,
                                route["output_device_index"],
                                route["output_device_name"],
                                route["output_channels"],
                            )
                        except Exception as e:
                            logger.debug("Transport: could not emit confirmed tts_started: %s", e)
                    
                    if self._stream_start_time is None:
                        try:
                            if self._out_stream and self._out_stream.is_active():
                                self._stream_start_time = self._out_stream.get_time()
                        except Exception:
                            pass
                    if self._software_audio_start_time is None:
                         self._software_audio_start_time = time.time()

            except Exception as e:
                logger.error(f"Error processing audio frame: {e}")
                await super().process_frame(frame, direction)
        else:
            await super().process_frame(frame, direction)

    def _fallback_output_device_indices(self, preferred_index: Optional[int]):
        seen = {preferred_index}
        for index, _name, _info in self._iter_output_devices():
            if index in seen:
                continue
            seen.add(index)
            yield index

    def _try_fallback_output_stream(self, preferred_index: Optional[int]) -> bool:
        for fallback_index in self._fallback_output_device_indices(preferred_index):
            logger.warning(
                "Transport: Output device %s failed; trying fallback %s (%s)",
                preferred_index,
                fallback_index,
                self._describe_output_device(fallback_index),
            )
            self._params.output_device_index = fallback_index
            if self._reopen_output_stream(fallback_index):
                return True
        logger.error("Transport: No fallback output device could be opened")
        self._params.output_device_index = preferred_index
        return False

    def _reopen_output_stream(self, device_index: Optional[int]) -> bool:
        """Recreate the PortAudio output stream (must run off the asyncio event loop)."""
        if not self._sample_rate:
            self._sample_rate = (
                getattr(self._params, 'audio_out_sample_rate', None)
                or getattr(self._params, 'output_sample_rate', None)
                or self._original_sample_rate
                or 24000
            )
        self._close_output_stream()

        try:
            output_channels = self._device_output_channels(device_index)
            self._output_channels = output_channels
            self._params.audio_out_channels = output_channels
            self._out_stream = self._py_audio.open(
                format=self._py_audio.get_format_from_width(2),
                channels=output_channels,
                rate=self._sample_rate,
                frames_per_buffer=self._output_buffer_frames(),
                output=True,
                output_device_index=self._params.output_device_index,
            )
            self._out_stream.start_stream()
            self._output_opened_at = time.monotonic()
            self._last_output_write_at = None
            self._stream_error_count = 0
            self._stream_error_logged = False
            self._resolved_output_device_index = device_index
            if getattr(self, "_failed_output_device_index", None) == device_index:
                self._failed_output_device_index = None
            configured_name = _normalize_output_device_name(getattr(self, "_output_device_name", None))
            if configured_name == "System Default":
                self._last_opened_default_output_name = getattr(self, "_resolved_default_output_name", None)
            logger.info(
                "Output device switched successfully to %s (%d channel%s)",
                self._describe_output_device(device_index),
                output_channels,
                "" if output_channels == 1 else "s",
            )
            return True
        except Exception as e:
            logger.error(f"Error opening new output stream: {e}")
            # open() may have succeeded before start_stream() raised; close it so
            # the device handle is not leaked.
            try:
                if self._out_stream is not None:
                    self._out_stream.stop_stream()
                    self._out_stream.close()
            except Exception:
                pass
            self._out_stream = None
            return False

    def set_device(self, device_index: Optional[int], device_name: Optional[str] = None):
        """Switch the output device on the fly."""
        logger.debug(f"set_device called on thread: {threading.current_thread().name}")

        if device_name is not None:
            self._output_device_name = _normalize_output_device_name(device_name)
        elif device_index is None:
            self._output_device_name = "System Default"
        self._failed_output_device_index = None
        if self._out_stream is None:
            self._params.output_device_index = device_index
            return

        target_index = self._resolve_configured_output_device_index()

        configured_name = _normalize_output_device_name(self._output_device_name)
        default_name_changed = False
        if configured_name == "System Default":
            resolved_name = getattr(self, "_resolved_default_output_name", None)
            if resolved_name and resolved_name != getattr(self, "_last_opened_default_output_name", None):
                default_name_changed = True

        if (
            self._params.output_device_index == target_index
            and self._resolved_output_device_index == target_index
            and self._output_stream_is_active()
            and not default_name_changed
            and not getattr(self, "_pending_output_backend_refresh_name", None)
        ):
            return

        self._hardware_check_disabled = True

        logger.info(
            "Switching output device: configured='%s' target=%s (%s)",
            self._output_device_name,
            target_index,
            self._describe_output_device(target_index),
        )
        self._params.output_device_index = target_index

        # Reopen on the PortAudio executor so we never close the stream while a
        # write is in flight (causes crackling / PortAudio -9986 errors).
        def _switch_output_stream():
            if self._out_stream is None:
                return  # An idle release won the race; defer opening to playback.
            pending_refresh_name = getattr(self, "_pending_output_backend_refresh_name", None)
            if pending_refresh_name:
                refreshed_index = self._reopen_with_refreshed_output_backend(pending_refresh_name)
                if refreshed_index is not None:
                    return
            if self._reopen_output_stream(target_index):
                return
            self._failed_output_device_index = target_index
            self._try_fallback_output_stream(target_index)

        if hasattr(self, '_executor'):
            try:
                loop = asyncio.get_running_loop()
                loop.run_in_executor(
                    self._executor,
                    _switch_output_stream,
                )
                return
            except RuntimeError:
                pass

        _switch_output_stream()

    async def cleanup(self):
        self._output_shutting_down = True
        task = getattr(self, "_output_idle_task", None)
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await self._close_output_stream_async(abort=True)
        await super().cleanup()
        if getattr(self, "_owns_py_audio", False):
            try:
                self._py_audio.terminate()
            except Exception as exc:
                logger.debug("Transport: Could not close refreshed output backend: %s", exc)
            self._owns_py_audio = False


class HotSwappableLocalAudioTransport(LocalAudioTransport):
    """Complete local audio transport with hot-swapping capabilities."""
    
    def __init__(self, params, event_queue=None, aec_reference_buffer=None, output_device_name=None, aec_filter=None):
        super().__init__(params)
        self.event_queue = event_queue
        self._aec_ref_buf = aec_reference_buffer
        self._aec_filter = aec_filter
        self._output_device_name = _normalize_output_device_name(output_device_name)

    def set_voice_processing(self, enabled: bool) -> None:
        if self._aec_filter is not None:
            self._aec_filter.set_voice_processing(enabled)

    def input(self) -> HotSwappableLocalAudioInputTransport:
        if not self._input:
            self._input = HotSwappableLocalAudioInputTransport(self._pyaudio, self._params)
        return self._input

    def output(self) -> HotSwappableLocalAudioOutputTransport:
        if not self._output:
            self._output = HotSwappableLocalAudioOutputTransport(
                self._pyaudio, self._params,
                event_queue=self.event_queue,
                aec_reference_buffer=self._aec_ref_buf,
                output_device_name=self._output_device_name,
                aec_filter=self._aec_filter,
            )
            # Give output transport a reference to input (diagnostics / future use).
            self._output._input_transport = self.input()
        return self._output
