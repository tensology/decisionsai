"""``media_intake`` tool - Download, strip audio from, or transcribe authorized media URLs."""

from __future__ import annotations

from dataclasses import asdict
import json
from typing import Any, Literal, Optional

from langchain.tools import BaseTool
from pydantic import BaseModel, Field

from distr.core.media.media_intake import run_media_intake


class MediaIntakeInput(BaseModel):
    url: str = Field(description="Public or authorized HTTP(S) media URL (e.g. YouTube, podcast, social video).")
    mode: Literal["video", "audio", "transcribe"] = Field(
        default="video",
        description="'video' saves MP4 to Downloads, 'audio' strips MP3/M4A/WAV, 'transcribe' strips audio and saves a local transcript.",
    )
    output_dir: Optional[str] = Field(
        default=None,
        description="Optional destination directory (defaults to ~/Downloads/DecisionsAI/media).",
    )
    upload_to_telegram: bool = Field(
        default=False,
        description="Keep False by default (save locally only); set True only when the user explicitly asks to upload the media back into Telegram.",
    )
    audio_format: Literal["mp3", "m4a", "wav"] = Field(
        default="mp3",
        description="Audio output format when mode is 'audio' or 'transcribe'.",
    )


class MediaIntakeTool(BaseTool):
    """Download, strip audio from, or transcribe authorized HTTP(S) media URLs locally."""

    name: str = "media_intake"
    description: str = (
        "Download a public or authorized HTTP(S) video/audio URL (YouTube, podcast, social clip) to ~/Downloads/DecisionsAI/media "
        "using yt-dlp, strip audio via FFmpeg, or generate a local transcript. "
        "Only uploads media back to Telegram when explicitly requested. Does not support magnet links, torrents, or piracy sites."
    )
    args_schema: type[BaseModel] = MediaIntakeInput

    def _run(
        self,
        url: str,
        mode: Literal["video", "audio", "transcribe"] = "video",
        output_dir: Optional[str] = None,
        audio_format: Literal["mp3", "m4a", "wav"] = "mp3",
        upload_to_telegram: bool = False,
        **kwargs: Any,
    ) -> str:
        res = run_media_intake(
            url,
            mode=mode,
            output_dir=output_dir,
            audio_format=audio_format,
            upload_to_telegram=upload_to_telegram,
        )
        return json.dumps(asdict(res), ensure_ascii=False)


__all__ = ["MediaIntakeInput", "MediaIntakeTool"]
