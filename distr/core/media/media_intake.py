"""Authorized media downloader, FFmpeg audio stripper, and local transcriber.

Supports public or user-authorized HTTP(S) media URLs (YouTube, podcasts,
social video links) via ``yt-dlp``, ``ffmpeg``, and DecisionsAI's local STT.
Explicitly rejects non-HTTP(S) schemes (e.g. ``magnet:``) and torrent files.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any, Callable, Literal, Optional
from urllib.parse import urlparse

MediaMode = Literal["video", "audio", "transcribe"]

DEFAULT_MEDIA_DIR = Path.home() / "Downloads" / "DecisionsAI" / "media"
TELEGRAM_SAFE_VIDEO_MB = 45

_DISALLOWED_URL_TERMS = ("thepiratebay", "piratebay", "1337x.", "rarbg", ".torrent")
_SAFE_URL_CHARS_RE = re.compile(r"^[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+$")


@dataclass(frozen=True)
class MediaIntakeResult:
    ok: bool
    mode: MediaMode
    url: str
    output_dir: str
    video_path: Optional[str] = None
    audio_path: Optional[str] = None
    transcript_path: Optional[str] = None
    transcript_preview: str = ""
    error: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


def validate_media_url(url: str) -> tuple[bool, str]:
    """Validate that ``url`` is a clean HTTP(S) URL and not a torrent/magnet/piracy link."""
    raw = (url or "").strip()
    if not raw:
        return False, "URL is empty."
    if not _SAFE_URL_CHARS_RE.match(raw):
        return False, "URL contains unsupported characters."
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False, "Only http:// and https:// URLs are supported."
    low = raw.lower()
    if any(term in low for term in _DISALLOWED_URL_TERMS):
        return False, "Torrent and piracy sites are not supported."
    return True, raw


def run_media_intake(
    url: str,
    *,
    mode: MediaMode = "video",
    output_dir: Optional[Path | str] = None,
    audio_format: str = "mp3",
    upload_to_telegram: bool = False,
    on_progress: Optional[Callable[[str], None]] = None,
    runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
    transcriber: Optional[Callable[[Path], str]] = None,
) -> MediaIntakeResult:
    """Download, strip audio from, or transcribe an authorized HTTP(S) media URL."""
    ok, clean_or_err = validate_media_url(url)
    target_dir = Path(output_dir).expanduser() if output_dir else DEFAULT_MEDIA_DIR
    if not ok:
        return MediaIntakeResult(ok=False, mode=mode, url=url, output_dir=str(target_dir), error=clean_or_err)

    target_dir.mkdir(parents=True, exist_ok=True)
    exec_fn = runner if runner is not None else subprocess.run

    yt_dlp = shutil.which("yt-dlp") if runner is None else "yt-dlp"
    if not yt_dlp:
        return MediaIntakeResult(
            ok=False,
            mode=mode,
            url=clean_or_err,
            output_dir=str(target_dir),
            error="yt-dlp is not installed on this machine.",
        )

    def _progress(msg: str) -> None:
        if on_progress is not None:
            try:
                on_progress(msg)
            except Exception:
                pass

    template = str(target_dir / "%(title).80s [%(id)s].%(ext)s")
    fmt = audio_format if audio_format in ("mp3", "m4a", "wav") else "mp3"

    if mode == "video":
        _progress("Downloading video via yt-dlp...")
        cmd = [
            yt_dlp,
            "--no-playlist",
            "-f",
            "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
            "--merge-output-format",
            "mp4",
            "--print",
            "after_move:filepath",
            "-o",
            template,
            clean_or_err,
        ]
        proc = exec_fn(cmd, capture_output=True, text=True, timeout=600)
        if proc.returncode != 0:
            return MediaIntakeResult(
                ok=False,
                mode=mode,
                url=clean_or_err,
                output_dir=str(target_dir),
                error=(proc.stderr or proc.stdout or "yt-dlp failed").strip()[:400],
            )
        lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
        out_path = lines[-1] if lines else None
        _progress("Download complete.")
        return MediaIntakeResult(
            ok=True,
            mode=mode,
            url=clean_or_err,
            output_dir=str(target_dir),
            video_path=out_path,
            metadata={"upload_to_telegram": bool(upload_to_telegram)},
        )

    # Audio strip or transcribe both extract clean audio first
    _progress(f"Extracting {fmt} audio via yt-dlp + FFmpeg...")
    cmd = [
        yt_dlp,
        "--no-playlist",
        "-x",
        "--audio-format",
        fmt,
        "--print",
        "after_move:filepath",
        "-o",
        template,
        clean_or_err,
    ]
    proc = exec_fn(cmd, capture_output=True, text=True, timeout=600)
    if proc.returncode != 0:
        return MediaIntakeResult(
            ok=False,
            mode=mode,
            url=clean_or_err,
            output_dir=str(target_dir),
            error=(proc.stderr or proc.stdout or "Audio extraction failed").strip()[:400],
        )
    lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    audio_path = lines[-1] if lines else None

    if mode == "audio":
        _progress("Audio extraction complete.")
        return MediaIntakeResult(
            ok=True,
            mode=mode,
            url=clean_or_err,
            output_dir=str(target_dir),
            audio_path=audio_path,
        )

    # Transcribe mode
    _progress("Transcribing audio locally...")
    if not audio_path:
        return MediaIntakeResult(
            ok=False,
            mode=mode,
            url=clean_or_err,
            output_dir=str(target_dir),
            error="Audio file path was not returned by yt-dlp.",
        )

    audio_file = Path(audio_path)
    transcript_text = ""
    if transcriber is not None:
        transcript_text = str(transcriber(audio_file) or "").strip()
    else:
        try:
            from distr.core.agent.tools.media.audio_transcriber import AudioTranscriberTool

            transcript_text = str(AudioTranscriberTool()._run(file_path=str(audio_file)) or "").strip()
        except Exception as exc:
            return MediaIntakeResult(
                ok=False,
                mode=mode,
                url=clean_or_err,
                output_dir=str(target_dir),
                audio_path=audio_path,
                error=f"Local transcription unavailable: {exc}",
            )

    transcript_file = audio_file.with_suffix(".transcript.md")
    transcript_file.write_text(
        f"# Transcript\n\nSource: {clean_or_err}\n\n{transcript_text}\n",
        encoding="utf-8",
    )
    _progress("Transcription complete.")
    return MediaIntakeResult(
        ok=True,
        mode=mode,
        url=clean_or_err,
        output_dir=str(target_dir),
        audio_path=audio_path,
        transcript_path=str(transcript_file),
        transcript_preview=transcript_text[:800],
    )


__all__ = [
    "DEFAULT_MEDIA_DIR",
    "MediaIntakeResult",
    "MediaMode",
    "TELEGRAM_SAFE_VIDEO_MB",
    "run_media_intake",
    "validate_media_url",
]
