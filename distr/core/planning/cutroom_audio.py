"""Local ONNX Parakeet/Whisper VTT transcription and FFmpeg silence detection for Cutroom."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any


def format_vtt_timestamp(seconds: float) -> str:
    ms_total = max(0, int(round(float(seconds) * 1000)))
    secs, ms = divmod(ms_total, 1000)
    mins, secs = divmod(secs, 60)
    hrs, mins = divmod(mins, 60)
    return f"{hrs:02d}:{mins:02d}:{secs:02d}.{ms:03d}"


def build_vtt_text(lines: list[list[Any]]) -> str:
    blocks = ["WEBVTT\n"]
    for item in lines:
        if len(item) < 3:
            continue
        start_s, end_s, text = float(item[0]), float(item[1]), str(item[2] or "").strip()
        if not text or end_s <= start_s:
            continue
        blocks.append(f"{format_vtt_timestamp(start_s)} --> {format_vtt_timestamp(end_s)}\n{text}\n")
    return "\n".join(blocks).rstrip("\n") + "\n"


def detect_silence_ranges(
    media_path: Path | str,
    *,
    noise_db: float = -38.0,
    min_silence_s: float = 0.45,
) -> list[dict[str, float]]:
    """Detect silent spans in an audio or video file using FFmpeg `silencedetect`."""
    ffmpeg = shutil.which("ffmpeg")
    src = Path(media_path)
    if not ffmpeg or not src.is_file():
        return []
    proc = subprocess.run(
        [
            ffmpeg, "-hide_banner", "-nostats",
            "-i", str(src),
            "-af", f"silencedetect=noise={float(noise_db):.1f}dB:d={max(0.05, float(min_silence_s)):.2f}",
            "-f", "null", "-",
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    stderr = proc.stderr or ""
    starts = [float(m.group(1)) for m in re.finditer(r"silence_start:\s*([-0-9.]+)", stderr)]
    ends = [
        (float(m.group(1)), float(m.group(2)))
        for m in re.finditer(r"silence_end:\s*([-0-9.]+)\s*\|\s*silence_duration:\s*([-0-9.]+)", stderr)
    ]
    spans: list[dict[str, float]] = []
    for idx, (e_t, dur) in enumerate(ends):
        s_t = starts[idx] if idx < len(starts) else max(0.0, e_t - dur)
        if e_t > s_t:
            spans.append({
                "start_s": round(max(0.0, s_t), 3),
                "end_s": round(e_t, 3),
                "duration_s": round(max(0.0, dur), 3),
            })
    return spans


def _decode_pcm_16k_float32(media_path: Path) -> tuple[Any, float]:
    import numpy as np

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("FFmpeg is required to decode media for local transcription.")
    proc = subprocess.run(
        [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(media_path),
            "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "-",
        ],
        capture_output=True,
        timeout=120,
        check=True,
    )
    pcm = proc.stdout or b""
    arr = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
    duration_s = round(len(arr) / 16000.0, 3)
    return arr, duration_s


def transcribe_media_to_vtt(
    media_path: Path | str,
    *,
    output_vtt_path: Path | str | None = None,
    stt_spec: str = "parakeet:v3",
    engine: Any | None = None,
) -> dict[str, Any]:
    """Transcribe a Cutroom audio/video clip offline using local ONNX speech and write WebVTT cues."""
    src = Path(media_path)
    if not src.is_file():
        raise FileNotFoundError(f"Media file not found: {src}")

    arr, duration_s = _decode_pcm_16k_float32(src)
    if len(arr) == 0 or duration_s < 0.05:
        lines: list[list[Any]] = []
    else:
        if engine is None:
            from distr.core.audio.onnx_local_speech import OnnxSpeechEngine

            engine = OnnxSpeechEngine(stt_spec)
        silences = detect_silence_ranges(src, noise_db=-38.0, min_silence_s=0.45)
        # Split speech intervals between detected silences so every sentence gets tight cue boundaries.
        speech_ranges: list[tuple[float, float]] = []
        cursor = 0.0
        for sp in silences:
            if sp["start_s"] - cursor >= 0.25:
                speech_ranges.append((cursor, sp["start_s"]))
            cursor = max(cursor, sp["end_s"])
        if duration_s - cursor >= 0.25:
            speech_ranges.append((cursor, duration_s))
        if not speech_ranges:
            speech_ranges = [(0.0, duration_s)]

        lines = []
        for seg_start, seg_end in speech_ranges:
            i0 = max(0, int(seg_start * 16000))
            i1 = min(len(arr), int(seg_end * 16000))
            if i1 - i0 < 800:
                continue
            text = str(engine.transcribe_float32(arr[i0:i1], sample_rate=16000) or "").strip()
            if text:
                lines.append([round(seg_start, 3), round(seg_end, 3), text])

    vtt_text = build_vtt_text(lines)
    written_vtt: str | None = None
    if output_vtt_path is not None:
        vpath = Path(output_vtt_path)
        vpath.parent.mkdir(parents=True, exist_ok=True)
        tmp = vpath.with_suffix(".vtt.tmp")
        tmp.write_text(vtt_text, encoding="utf-8")
        os.replace(tmp, vpath)
        written_vtt = str(vpath)

    return {
        "ok": True,
        "duration_s": duration_s,
        "cue_count": len(lines),
        "lines": lines,
        "vtt_text": vtt_text,
        "vtt_path": written_vtt,
    }
