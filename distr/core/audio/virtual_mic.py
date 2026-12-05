"""Route push-to-talk audio from the Remote App into a local virtual microphone."""
from __future__ import annotations

import base64
import logging
import os
import subprocess
import sys
import tempfile
import wave

logger = logging.getLogger(__name__)

VIRTUAL_MIC_KEYWORDS = (
    "blackhole",
    "decisions_remote_mic",
    "cable input",
    "vb-audio",
    "soundflower",
)


def find_virtual_mic_output_device() -> tuple[int | None, str | None]:
    """Return (device_index, device_name) for an output-capable virtual mic device."""
    try:
        import sounddevice as sd
    except Exception:
        return None, None

    preferred = os.environ.get("DECISIONS_VIRTUAL_MIC_DEVICE", "").strip().lower()
    try:
        devices = sd.query_devices()
    except Exception:
        return None, None

    for idx, dev in enumerate(devices):
        if int(dev.get("max_output_channels") or 0) <= 0:
            continue
        name = str(dev.get("name") or "")
        lower = name.lower()
        if preferred and preferred in lower:
            return idx, name
        if any(kw in lower for kw in VIRTUAL_MIC_KEYWORDS):
            return idx, name
    return None, None


def _decode_to_wav(audio_bytes: bytes, mime_type: str) -> str:
    ext = ".ogg" if "ogg" in (mime_type or "").lower() else (
        ".mp4" if "mp4" in (mime_type or "").lower() else ".webm"
    )
    src_fd, src_path = tempfile.mkstemp(suffix=ext, prefix="remote_mic_")
    wav_path = src_path + ".wav"
    try:
        with os.fdopen(src_fd, "wb") as handle:
            handle.write(audio_bytes)
        subprocess.run(
            ["ffmpeg", "-y", "-i", src_path, "-ar", "48000", "-ac", "2", "-f", "wav", wav_path],
            check=True,
            capture_output=True,
            timeout=15,
        )
        return wav_path
    finally:
        try:
            os.unlink(src_path)
        except OSError:
            pass


def _current_macos_input_device() -> str | None:
    if sys.platform != "darwin":
        return None
    try:
        proc = subprocess.run(
            ["SwitchAudioSource", "-c", "-t", "input"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode == 0:
            name = (proc.stdout or "").strip()
            return name or None
    except Exception:
        pass
    return None


def _set_macos_input_device(device_name: str) -> bool:
    if sys.platform != "darwin" or not device_name:
        return False
    try:
        proc = subprocess.run(
            ["SwitchAudioSource", "-s", device_name, "-t", "input"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return proc.returncode == 0
    except Exception:
        return False


def play_remote_mic_audio(
    audio_b64: str,
    mime_type: str = "audio/webm",
    *,
    auto_switch_input: bool = True,
    play_over_speakers: bool = False,
) -> tuple[bool, str]:
    """Decode base64 push-to-talk audio and play it into the virtual mic or speakers."""
    if not audio_b64:
        return False, "No audio data"

    try:
        audio_bytes = base64.b64decode(audio_b64)
    except Exception as exc:
        return False, f"Invalid base64 audio: {exc}"

    wav_path = None
    previous_input = None
    switched_input = False
    try:
        wav_path = _decode_to_wav(audio_bytes, mime_type)

        import numpy as np
        import sounddevice as sd

        with wave.open(wav_path, "rb") as wf:
            sample_rate = wf.getframerate()
            channels = wf.getnchannels()
            raw = wf.readframes(wf.getnframes())
        samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        if channels > 1:
            samples = samples.reshape(-1, channels)

        if play_over_speakers:
            sd.play(samples, samplerate=sample_rate, blocking=True)
            logger.info("Played remote push-to-talk audio over default speakers")
            return True, "default_speakers"

        if sys.platform.startswith("linux"):
            # On Linux/Ubuntu, paplay can target the native PulseAudio/PipeWire null sink directly.
            proc = subprocess.run(
                ["paplay", "--device=decisions_remote_mic", wav_path],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if proc.returncode == 0:
                return True, "decisions_remote_mic"

        device_idx, device_name = find_virtual_mic_output_device()
        if device_idx is None:
            hint = (
                "Install BlackHole 2ch (brew install --cask blackhole-2ch)"
                if sys.platform == "darwin"
                else (
                    "Install VB-Audio Virtual Cable"
                    if sys.platform == "win32"
                    else "Run Decisions setup to create the PulseAudio/PipeWire virtual mic"
                )
            )
            return False, f"No virtual microphone device found. {hint}."

        if auto_switch_input and sys.platform == "darwin" and device_name:
            previous_input = _current_macos_input_device()
            if previous_input and previous_input.lower() != device_name.lower():
                switched_input = _set_macos_input_device(device_name)

        sd.play(samples, samplerate=sample_rate, device=device_idx, blocking=True)
        logger.info("Streamed remote push-to-talk audio to virtual mic: %s", device_name)
        return True, str(device_name)
    except Exception as exc:
        logger.warning("Failed to play remote mic audio: %s", exc)
        return False, str(exc)
    finally:
        if switched_input and previous_input:
            _set_macos_input_device(previous_input)
        if wav_path and os.path.exists(wav_path):
            try:
                os.unlink(wav_path)
            except OSError:
                pass
