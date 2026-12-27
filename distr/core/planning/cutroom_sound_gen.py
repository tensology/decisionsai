"""Cutroom sound, music, SFX, and voiceover generation helper."""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from distr.core.media.sound_providers import (
    SoundGenerationRequest,
    generate_sound,
    list_sound_models,
)


def _safe_audio_slug(text: str, fallback: str = "clip") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", (text or "")[:40]).strip("_")
    return cleaned or fallback


def generate_cutroom_sound(
    project_folder: Path | str,
    *,
    prompt: str,
    kind: str = "sfx",
    duration_sec: float = 8.0,
    instrumental: bool = True,
    style: str = "",
    voice: str = "",
    language: str = "en",
    provider: str = "",
    model: str = "",
    filename: Optional[str] = None,
    normalize_lufs: Optional[float] = -14.0,
    allow_fallback: bool = True,
    settings: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Generate a sound/music/SFX/voiceover asset under `<project>/media/audio/` for Cutroom."""
    pfolder = Path(project_folder).expanduser().resolve()
    audio_dir = (pfolder / "media" / "audio").resolve()
    audio_dir.mkdir(parents=True, exist_ok=True)

    kind_clean = (kind or "sfx").strip().lower()
    if kind_clean not in {"music", "sfx", "voiceover"}:
        raise ValueError("kind must be one of: music, sfx, voiceover")

    if filename:
        stem = re.sub(r"[^A-Za-z0-9._-]", "_", Path(filename).stem)[:60] or kind_clean
    else:
        stem = f"{kind_clean}_{_safe_audio_slug(prompt, kind_clean)}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    out_path = (audio_dir / f"{stem}.mp3").resolve()
    if audio_dir not in out_path.parents:
        raise ValueError("Invalid audio output filename.")

    req = SoundGenerationRequest(
        prompt=prompt,
        kind=kind_clean,
        duration_sec=float(duration_sec or 8.0),
        instrumental=bool(instrumental),
        style=style,
        voice=voice,
        language=language,
        provider=provider,
        model=model,
        output_path=out_path,
        normalize_lufs=normalize_lufs,
        allow_fallback=bool(allow_fallback),
    )
    res = generate_sound(req, settings=settings)
    payload = res.to_dict()
    if res.ok and res.path:
        try:
            rel = str(Path(res.path).resolve().relative_to((pfolder / "media").resolve())).replace("\\", "/")
        except ValueError:
            rel = f"audio/{Path(res.path).name}"
        payload["media_rel_path"] = rel
    return payload


def cutroom_sound_models(
    kind: Optional[str] = None,
    *,
    settings: Optional[dict[str, Any]] = None,
) -> list[dict[str, Any]]:
    return list_sound_models(kind, settings=settings)
