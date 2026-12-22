"""Decisions Live audio through the native macOS ''macos_vpio_helper'' (Apple VoiceProcessingIO AEC).

One helper process is shared by Live's microphone capture and Live's spoken
replies, so the speaker output is the echo reference Apple's AEC subtracts from
the mic. Live no longer hears itself and cuts itself off via barge-in.

Helper wire format (see distr/core/audio/native/macos_vpio_helper.c):
    48 kHz mono int16 PCM both ways, 20 ms mic frames (960 samples = 1920 bytes).
    Header [uint8 type][uint32_le len]; helper to parent 0x01 MIC, 0x02 READY, 0x03 STATS;
    parent to helper 0x01 SPK, 0x02 FLUSH, 0x03 VOL, 0x04 QUIT, 0x05 VOICE_PROCESSING.

Live rates: mic into Live is 16 kHz mono PCM16 (48k to 16k), spoken replies from
Gemini Live are 24 kHz mono PCM16 (24k to 48k). Both conversions use the
phase-continuous LinearStreamResampler.
"""

from __future__ import annotations

import asyncio
import logging
import queue
import struct
import subprocess
import sys
import threading
import time
from typing import Any, AsyncIterator, Callable, Optional

import numpy as np

from distr.core.audio.stream_resampler import LinearStreamResampler

logger = logging.getLogger(__name__)

VPIO_SAMPLE_RATE = 48_000
LIVE_MIC_RATE = 16_000
LIVE_OUT_RATE = 24_000

MSG_AUDIO = 0x01
MSG_READY = 0x02
MSG_FLUSH = 0x02
MSG_STATS = 0x03
MSG_QUIT = 0x04
MSG_VOICE_PROCESSING = 0x05

_MIC_SENTINEL = object()


def pack_packet(msg_type: int, payload: bytes = b"") -> bytes:
    return struct.pack("<BI", int(msg_type), len(payload)) + payload


def _pcm16_to_float(pcm: bytes) -> np.ndarray:
    usable = (len(pcm) // 2) * 2
    if usable <= 0:
        return np.zeros(0, dtype=np.float32)
    return np.frombuffer(pcm[:usable], dtype=np.int16).astype(np.float32) / 32768.0


def _float_to_pcm16(arr: np.ndarray) -> bytes:
    if arr is None or len(arr) == 0:
        return b""
    return np.clip(np.rint(np.asarray(arr, dtype=np.float32) * 32768.0), -32768, 32767).astype(np.int16).tobytes()


class Pcm16StreamConverter:
    """Stateful mono PCM16 sample-rate converter (phase-continuous across chunks)."""

    def __init__(self, source_rate: int, target_rate: int) -> None:
        self.source_rate = int(source_rate)
        self.target_rate = int(target_rate)
        self._r = LinearStreamResampler()
        self._r.configure(self.source_rate, self.target_rate)

    def process(self, pcm: bytes) -> bytes:
        data = _pcm16_to_float(pcm)
        if data.size == 0:
            return b""
        return _float_to_pcm16(self._r.process(data))

    def reset(self) -> None:
        self._r.reset()


def _clean_device(name: Optional[str]) -> str:
    text = str(name or "").strip()
    return "" if not text or text.lower() == "system default" else text


def vpio_helper_available() -> bool:
    """True on macOS when the native helper binary can be located or built."""
    if sys.platform != "darwin":
        return False
    try:
        from distr.core.agent.macos_vpio_transport import ensure_vpio_helper_binary

        return bool(ensure_vpio_helper_binary())
    except Exception as exc:
        logger.info("Decisions Live: macOS VPIO helper unavailable (%s); using sounddevice", exc)
        return False


class LiveVpioDuplex:
    """Owns one macos_vpio_helper --voice-processing process for a Live session."""

    def __init__(
        self,
        *,
        input_device: Optional[str] = None,
        output_device: Optional[str] = None,
        helper_binary: Optional[str] = None,
        popen: Callable[..., Any] = subprocess.Popen,
    ) -> None:
        self.input_device = _clean_device(input_device)
        self.output_device = _clean_device(output_device)
        self._helper_binary = helper_binary
        self._popen = popen
        self._proc: Any = None
        self._lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._mic_q: "queue.Queue[Any]" = queue.Queue(maxsize=200)
        self._reader: Optional[threading.Thread] = None
        self._stderr_reader: Optional[threading.Thread] = None
        self._closed = False
        self._started = False
        self._users = 0
        self.ready_info: Optional[str] = None
        self.helper_args: list[str] = []
        self.playback_packets = 0
        self.flush_packets = 0
        self.mic_frames = 0
        self._down = Pcm16StreamConverter(VPIO_SAMPLE_RATE, LIVE_MIC_RATE)
        self._up = Pcm16StreamConverter(LIVE_OUT_RATE, VPIO_SAMPLE_RATE)

    @property
    def pid(self) -> Optional[int]:
        proc = self._proc
        return getattr(proc, "pid", None) if proc is not None else None

    @property
    def is_alive(self) -> bool:
        proc = self._proc
        return proc is not None and proc.poll() is None

    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            if self._closed:
                raise RuntimeError("Live VPIO duplex already closed")
            binary = self._helper_binary
            if not binary:
                from distr.core.agent.macos_vpio_transport import ensure_vpio_helper_binary

                binary = ensure_vpio_helper_binary()
            args = [binary, "--voice-processing"]
            if self.input_device:
                args += ["--input-device", self.input_device]
            if self.output_device:
                args += ["--output-device", self.output_device]
            self.helper_args = list(args)
            self._proc = self._popen(
                args,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
            self._started = True
            self._reader = threading.Thread(target=self._read_stdout, name="live-vpio-mic", daemon=True)
            self._reader.start()
            self._stderr_reader = threading.Thread(target=self._drain_stderr, name="live-vpio-stderr", daemon=True)
            self._stderr_reader.start()
        logger.info("Decisions Live: VPIO helper started (pid=%s, AEC on)", self.pid)

    def acquire(self) -> None:
        with self._lock:
            self._users += 1
        self.start()

    def release(self) -> None:
        with self._lock:
            self._users = max(0, self._users - 1)
            done = self._users == 0
        if done:
            self.close()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            proc = self._proc
        if proc is not None:
            try:
                if proc.stdin is not None and proc.poll() is None:
                    with self._write_lock:
                        proc.stdin.write(pack_packet(MSG_QUIT))
                        proc.stdin.flush()
            except Exception:
                pass
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.terminate()
                    proc.wait(timeout=1.0)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=1.0)
                    except Exception:
                        pass
            for stream_name in ("stdout", "stderr"):
                try:
                    stream = getattr(proc, stream_name, None)
                    if stream is not None:
                        stream.close()
                except Exception:
                    pass
        try:
            self._mic_q.put_nowait(_MIC_SENTINEL)
        except Exception:
            pass
        logger.info(
            "Decisions Live: VPIO helper stopped (pid=%s, exit=%s)",
            getattr(proc, "pid", None),
            getattr(proc, "returncode", None) if proc is not None else None,
        )

    @staticmethod
    def _read_exact(stream, n: int) -> Optional[bytes]:
        buf = bytearray()
        while len(buf) < n:
            chunk = stream.read(n - len(buf))
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf)

    def _read_stdout(self) -> None:
        proc = self._proc
        stream = getattr(proc, "stdout", None)
        try:
            while stream is not None and not self._closed:
                hdr = self._read_exact(stream, 5)
                if hdr is None:
                    break
                mtype, mlen = struct.unpack("<BI", hdr)
                body = self._read_exact(stream, mlen) if mlen else b""
                if mlen and body is None:
                    break
                if mtype == MSG_READY:
                    self.ready_info = (body or b"").decode("utf-8", "replace")
                    continue
                if mtype != MSG_AUDIO or not body:
                    continue
                self.mic_frames += 1
                try:
                    self._mic_q.put_nowait(body)
                except queue.Full:
                    try:
                        self._mic_q.get_nowait()
                    except queue.Empty:
                        pass
                    try:
                        self._mic_q.put_nowait(body)
                    except queue.Full:
                        pass
        except Exception as exc:
            if not self._closed:
                logger.debug("Decisions Live: VPIO mic reader ended: %s", exc)
        finally:
            try:
                self._mic_q.put_nowait(_MIC_SENTINEL)
            except Exception:
                pass

    def _drain_stderr(self) -> None:
        stream = getattr(self._proc, "stderr", None)
        try:
            while stream is not None:
                line = stream.readline()
                if not line:
                    break
                msg = line.decode("utf-8", "replace").rstrip()
                if msg.startswith("vpio_helper: AEC "):
                    logger.info("Decisions Live %s", msg)
                else:
                    logger.debug("Decisions Live VPIO helper: %s", msg)
        except Exception:
            pass

    def read_mic_frame(self, timeout: float = 0.1) -> Optional[bytes]:
        """Next raw 48 kHz helper mic frame, or None on timeout / end."""
        try:
            item = self._mic_q.get(True, timeout)
        except queue.Empty:
            return None
        if item is _MIC_SENTINEL:
            try:
                self._mic_q.put_nowait(_MIC_SENTINEL)
            except Exception:
                pass
            return None
        return item

    def mic_frame_to_16k(self, frame48: bytes) -> bytes:
        return self._down.process(frame48)

    async def mic_stream(self, stop_flag: threading.Event) -> AsyncIterator[bytes]:
        """Yield 16 kHz mono PCM16 chunks (post-AEC) from the shared helper."""
        self.acquire()
        try:
            while not stop_flag.is_set() and not self._closed:
                frame = await asyncio.to_thread(self.read_mic_frame, 0.1)
                if frame is None:
                    if self._closed or not self.is_alive:
                        break
                    continue
                pcm16 = self.mic_frame_to_16k(frame)
                if pcm16:
                    yield pcm16
        finally:
            self.release()

    def _write_packet(self, msg_type: int, payload: bytes = b"") -> bool:
        proc = self._proc
        if self._closed or proc is None or proc.stdin is None or proc.poll() is not None:
            return False
        try:
            with self._write_lock:
                proc.stdin.write(pack_packet(msg_type, payload))
                proc.stdin.flush()
            return True
        except Exception as exc:
            logger.debug("Decisions Live: VPIO write failed: %s", exc)
            return False

    def write_playback_24k(self, pcm24: bytes) -> bool:
        if not pcm24 or self._closed:
            return False
        pcm48 = self._up.process(pcm24)
        if not pcm48:
            return False
        ok = self._write_packet(MSG_AUDIO, pcm48)
        if ok:
            self.playback_packets += 1
        return ok

    def flush_playback(self) -> None:
        """Drop speaker audio the helper has not played yet (barge-in)."""
        self._up.reset()
        if self._write_packet(MSG_FLUSH):
            self.flush_packets += 1


class LiveVpioMicStream:
    """Callable matching Live's mic_stream_factory(mic, stop_flag)."""

    def __init__(self, duplex: LiveVpioDuplex) -> None:
        self.duplex = duplex

    def __call__(self, mic: Any, stop_flag: threading.Event) -> AsyncIterator[bytes]:
        return self.duplex.mic_stream(stop_flag)


class LiveVpioOutputSink:
    """24 kHz mono PCM16 sink matching LiveAudioOutputSink (start/write/flush/close)."""

    def __init__(self, duplex: LiveVpioDuplex) -> None:
        self.duplex = duplex
        self.sample_rate = LIVE_OUT_RATE
        self._started = False
        self._closed = False

    def start(self) -> None:
        if self._started or self._closed:
            return
        self.duplex.acquire()
        self._started = True

    def write(self, pcm_bytes: bytes) -> None:
        if self._closed or not pcm_bytes:
            return
        if not self._started:
            self.start()
        self.duplex.write_playback_24k(pcm_bytes)

    def flush(self) -> None:
        if not self._closed:
            self.duplex.flush_playback()

    def buffered_bytes(self) -> int:
        return 0

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.duplex.flush_playback()
        if self._started:
            self._started = False
            self.duplex.release()
        elif self.duplex._users == 0:
            self.duplex.close()

