"""
Config loader - pure functions for parsing configuration from settings.

Extracted from session.py to reduce duplication (STT parsing appears 2x)
and to make config logic testable independently.
"""

import functools
import json
import logging
import subprocess
import sys
import time
from typing import Any, Optional, List, Tuple

from .constants import (
    DEFAULT_ASSEMBLYAI_MODEL, DEFAULT_OPENAI_WHISPER_MODEL,
    VALID_ASSEMBLYAI_MODELS, VALID_OPENAI_TRANSCRIPTION_MODELS,
)

logger = logging.getLogger(__name__)


_VIRTUAL_OUTPUT_NAME_MARKERS = (
    "microsoft teams audio",
    "zoomaudiodevice",
    "zoom audio",
    "blackhole",
    "soundflower",
    "vb-cable",
    "loopback",
    "obs",
)

_PREFERRED_AUDIBLE_OUTPUT_MARKERS = (
    "macbook",
    "built-in",
    "speaker",
    "headphone",
    "airpods",
    "jbl",
)


def _is_virtual_output_name(name: str | None) -> bool:
    lowered = (name or "").strip().lower()
    return any(marker in lowered for marker in _VIRTUAL_OUTPUT_NAME_MARKERS)


def _audible_output_sort_key(device: Tuple[int, str, int, int]) -> tuple[int, int, str]:
    index, name, _max_in, _max_out = device
    lowered = (name or "").strip().lower()
    preferred = any(marker in lowered for marker in _PREFERRED_AUDIBLE_OUTPUT_MARKERS)
    return (0 if preferred else 1, int(index), lowered)


def _fallback_audible_output_from_fresh_list(
    devices: List[Tuple[int, str, int, int]],
) -> Tuple[Optional[int], Optional[str]]:
    candidates = [
        device
        for device in devices
        if int(device[3] or 0) > 0 and not _is_virtual_output_name(device[1])
    ]
    if not candidates:
        return None, None
    index, name, _max_in, _max_out = sorted(candidates, key=_audible_output_sort_key)[0]
    return int(index), str(name or "").strip() or None


def resolve_stt_config(transcription_model: str) -> dict:
    """Parse a transcription_model string into an STT config dict.

    Returns ``{'engine': ..., 'model': ...}`` (model key only present for
    engines that require it).

    Used by both ``_load_config`` and the ``update_stt_model`` command handler
    so the parsing logic lives in one place.
    """
    result = {}
    from distr.core.audio.onnx_local_speech import normalize_onnx_spec

    onnx_spec = normalize_onnx_spec(transcription_model)
    if onnx_spec is not None:
        result['engine'] = 'onnx_local'
        result['model'] = onnx_spec
    elif 'Vosk' in transcription_model:
        result['engine'] = 'vosk'
    elif 'AssemblyAI' in transcription_model:
        result['engine'] = 'assemblyai'
        if '(' in transcription_model and ')' in transcription_model:
            start = transcription_model.find('(') + 1
            end = transcription_model.find(')')
            model_part = transcription_model[start:end].strip()
            result['model'] = model_part if model_part in VALID_ASSEMBLYAI_MODELS else DEFAULT_ASSEMBLYAI_MODEL
        else:
            result['model'] = DEFAULT_ASSEMBLYAI_MODEL
    elif 'OpenAI' in transcription_model:
        result['engine'] = 'openai_whisper'
        if '(' in transcription_model and ')' in transcription_model:
            start = transcription_model.find('(') + 1
            end = transcription_model.find(')')
            model_part = transcription_model[start:end].split('+', 1)[0].strip()
            result['model'] = (
                model_part
                if model_part in VALID_OPENAI_TRANSCRIPTION_MODELS
                else DEFAULT_OPENAI_WHISPER_MODEL
            )
        else:
            result['model'] = DEFAULT_OPENAI_WHISPER_MODEL
    elif 'Whisper' in transcription_model or 'whisper' in transcription_model.lower():
        result['engine'] = 'whisper'
    else:
        # Caller should handle the fallback (check input_speech setting, etc.)
        result['engine'] = None

    return result


def _find_device_in_list(devices, device_name: str, is_input: bool):
    """Find device index in list. Returns (index, None) if found, (None, available_names) if not."""
    device_name_lower = device_name.lower()
    for i, device in enumerate(devices):
        if device['name'] == device_name:
            if is_input and device['max_input_channels'] > 0:
                return i, None
            if not is_input and device['max_output_channels'] > 0:
                return i, None
    for i, device in enumerate(devices):
        if device['name'].strip().lower() == device_name_lower:
            if is_input and device['max_input_channels'] > 0:
                return i, None
            if not is_input and device['max_output_channels'] > 0:
                return i, None
    for i, device in enumerate(devices):
        dname = device['name'].strip()
        if is_input and device['max_input_channels'] <= 0:
            continue
        if not is_input and device['max_output_channels'] <= 0:
            continue
        if device_name_lower in dname.lower() or dname.lower() in device_name_lower:
            logger.info("Audio device match (substring): requested '%s' -> using '%s' (index %d)", device_name, dname, i)
            return i, None
    available = [d['name'] for d in devices if (d['max_input_channels'] > 0 if is_input else d['max_output_channels'] > 0)]
    return None, available


# Probing PortAudio costs a subprocess, and on a machine where the audio stack is
# wedged it hangs until the timeout. These were called on a short refresh loop, so
# every call burned the full timeout and kept the agent permanently busy probing
# audio instead of handling the user's turn. Cache successes, and back off hard
# from failures.
_PROBE_CACHE: dict[str, tuple[float, Any]] = {}
_PROBE_TTL_SECONDS = 300.0
_PROBE_FAILURE_TTL_SECONDS = 900.0
_PROBE_TIMEOUT_SECONDS = 4


def clear_probe_cache() -> None:
    """Drop cached audio-probe results.

    Tests and explicit re-scans need a fresh probe; the cache otherwise serves
    the previous answer for its TTL.
    """
    _PROBE_CACHE.clear()


def _cached_probe(ttl: float = _PROBE_TTL_SECONDS, failure_ttl: float = _PROBE_FAILURE_TTL_SECONDS):
    """Cache a probe result so a hung PortAudio query is not repeated constantly.

    The TTL is per function: the device *list* is stable enough to cache for
    minutes, but the *default* device changes when you plug in headphones, so it
    must refresh quickly or TTS keeps playing into whatever was selected before.
    """

    def decorator(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            force_refresh = kwargs.pop('force_refresh', False)
            entry = _PROBE_CACHE.get(func.__name__)
            if entry is not None:
                stamp, value = entry
                failed = value is None or value == (None, None)
                limit = failure_ttl if failed else ttl
                if time.monotonic() - stamp < limit and (failed or not force_refresh):
                    return value
            value = func(*args, **kwargs)
            _PROBE_CACHE[func.__name__] = (time.monotonic(), value)
            return value

        return wrapper

    return decorator


@_cached_probe(ttl=15.0, failure_ttl=30.0)
def resolve_system_default_input_device() -> Tuple[Optional[int], Optional[str]]:
    """Resolve the OS default input device from a fresh PortAudio init."""
    script = """
import json
import sounddevice as sd
try:
    dev = sd.query_devices(kind='input')
    print(json.dumps({"index": dev.get("index"), "name": dev.get("name", "")}))
except Exception as exc:
    print(json.dumps({"error": str(exc)}))
"""
    try:
        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            timeout=_PROBE_TIMEOUT_SECONDS,
        )
        if result.returncode != 0:
            logger.warning(
                "Fresh default input query subprocess failed: %s",
                result.stderr or result.stdout,
            )
            return None, None
        payload = json.loads(result.stdout.strip())
        if payload.get("error"):
            logger.warning("Fresh default input query error: %s", payload["error"])
            return None, None
        index = payload.get("index")
        name = (payload.get("name") or "").strip() or None
        if index is None:
            return None, name
        return int(index), name
    except (subprocess.TimeoutExpired, json.JSONDecodeError, TypeError, ValueError, OSError) as exc:
        logger.warning("Could not query default input via subprocess: %s", exc)
        return None, None


@_cached_probe(ttl=15.0, failure_ttl=30.0)
def resolve_system_default_output_device() -> Tuple[Optional[int], Optional[str]]:
    """Resolve the OS default output device from a fresh PortAudio init.

    The agent's long-lived PyAudio instance can keep a stale default after the user
    switches Bluetooth or changes macOS system output. A subprocess query picks up
    the current default immediately without touching active streams.

    Returns ``(index, name)`` or ``(None, None)`` on failure.
    """
    script = """
import json
import sounddevice as sd
try:
    dev = sd.query_devices(kind='output')
    print(json.dumps({"index": dev.get("index"), "name": dev.get("name", "")}))
except Exception as exc:
    print(json.dumps({"error": str(exc)}))
"""
    try:
        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            timeout=_PROBE_TIMEOUT_SECONDS,
        )
        if result.returncode != 0:
            logger.warning(
                "Fresh default output query subprocess failed: %s",
                result.stderr or result.stdout,
            )
            return None, None
        payload = json.loads(result.stdout.strip())
        if payload.get("error"):
            logger.warning("Fresh default output query error: %s", payload["error"])
            return None, None
        index = payload.get("index")
        name = (payload.get("name") or "").strip() or None
        if index is None:
            return None, name
        if _is_virtual_output_name(name):
            fresh_devices = _query_devices_fresh_subprocess()
            if fresh_devices:
                fallback_index, fallback_name = _fallback_audible_output_from_fresh_list(fresh_devices)
                if fallback_index is not None:
                    logger.warning(
                        "Fresh default output resolved to virtual device '%s' (index %s); "
                        "using audible fallback '%s' (index %s)",
                        name,
                        index,
                        fallback_name,
                        fallback_index,
                    )
                    return fallback_index, fallback_name
        return int(index), name
    except (subprocess.TimeoutExpired, json.JSONDecodeError, TypeError, ValueError, OSError) as exc:
        logger.warning("Could not query default output via subprocess: %s", exc)
        return None, None


@_cached_probe(ttl=300.0, failure_ttl=120.0)
def _query_devices_fresh_subprocess() -> Optional[List[Tuple[int, str, int, int]]]:
    """Query devices from a fresh Python subprocess (own PortAudio init = fresh device list).
    Returns [(index, name, max_input_ch, max_output_ch), ...] or None on failure.
    Safe: does not touch main process PortAudio or active streams."""
    script = """
import json
import sounddevice as sd
devices = sd.query_devices()
out = [(i, d.get('name',''), d.get('max_input_channels',0), d.get('max_output_channels',0))
       for i, d in enumerate(devices)]
print(json.dumps(out))
"""
    try:
        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            timeout=_PROBE_TIMEOUT_SECONDS,
        )
        if result.returncode != 0:
            logger.warning("Fresh device query subprocess failed: %s", result.stderr or result.stdout)
            return None
        data = json.loads(result.stdout.strip())
        return [(int(x[0]), str(x[1]), int(x[2]), int(x[3])) for x in data]
    except (subprocess.TimeoutExpired, json.JSONDecodeError, Exception) as e:
        logger.warning("Could not query devices via subprocess: %s", e)
        return None


def _find_device_in_fresh_list(
    devices: List[Tuple[int, str, int, int]], device_name: str, is_input: bool
) -> Optional[int]:
    """Find device index in fresh subprocess device list."""
    device_name_lower = device_name.lower()
    for i, name, max_in, max_out in devices:
        if not name:
            continue
        if is_input and max_in <= 0:
            continue
        if not is_input and max_out <= 0:
            continue
        if (device_name == name or
            name.strip().lower() == device_name_lower or
            device_name_lower in name.lower() or
            name.lower() in device_name_lower):
            return i
    return None


def resolve_device_index(device_name: Optional[str], is_input: bool, sd_module=None) -> Optional[int]:
    """Get audio device index from device name.

    Pure function (no session state). Tries exact match, case-insensitive, then substring.
    If not found, queries devices from a fresh subprocess (own PortAudio init = picks up
    newly connected Bluetooth) and retries. Returns ``None`` for system default.
    """
    if not device_name or (isinstance(device_name, str) and device_name.strip() == '') or device_name == 'System Default':
        return None

    if sd_module is None:
        logger.warning("sounddevice not available, cannot get device index")
        return None

    device_name = device_name.strip()
    try:
        devices = sd_module.query_devices()
        idx, available = _find_device_in_list(devices, device_name, is_input)
        if idx is not None:
            return idx

        # Not found: query from fresh subprocess (own PortAudio = picks up newly connected Bluetooth)
        role = "input" if is_input else "output"
        logger.info("Requested %s device '%s' not in cached list. Querying fresh device list...", role, device_name)
        fresh = _query_devices_fresh_subprocess()
        if fresh:
            idx = _find_device_in_fresh_list(fresh, device_name, is_input)
            if idx is not None:
                logger.info("Found '%s' in fresh device list (index %d)", device_name, idx)
                return idx

        logger.warning(
            "Requested %s device '%s' not found. Using system default. Available: %s",
            role, device_name, available,
        )
    except Exception as e:
        logger.warning("Error finding device %s: %s", device_name, e)

    return None
