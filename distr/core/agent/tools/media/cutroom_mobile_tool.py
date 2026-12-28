"""``cutroom_mobile_preview`` tool - Transcode a Cutroom render to <=18 MB and build a Telegram approval card."""

from __future__ import annotations

import json
from typing import Any, Literal, Optional

from langchain.tools import BaseTool
from pydantic import BaseModel, Field

from distr.core.planning.cutroom_mobile import (
    DEFAULT_MOBILE_PREVIEW_MB,
    build_cutroom_review_card,
    render_mobile_preview,
)


class CutroomMobilePreviewInput(BaseModel):
    source_video_path: str = Field(description="Local path to the rendered Cutroom video file.")
    project_name: str = Field(default="Cutroom Edit", description="Human-readable Cutroom project title.")
    max_mb: float = Field(default=DEFAULT_MOBILE_PREVIEW_MB, description="Target mobile preview size cap in MB (default 18).")
    duration_s: float = Field(default=0.0, description="Optional clip duration in seconds for the caption.")
    aspect: Literal["16:9", "9:16", "1:1"] = Field(default="16:9", description="Aspect ratio label.")


class CutroomMobilePreviewTool(BaseTool):
    """Create a cellular-friendly <=18 MB Cutroom preview and Telegram review card with 1-tap export buttons."""

    name: str = "cutroom_mobile_preview"
    description: str = (
        "Compress a local Cutroom render into a faststart <=18 MB 720p MP4 preview for Telegram playback "
        "and build an interactive review card with single-use inline buttons (Approve & Export 4K, Export 9:16 + 16:9, "
        "Tighter Cut, Swap Music)."
    )
    args_schema: type[BaseModel] = CutroomMobilePreviewInput

    def _run(
        self,
        source_video_path: str,
        project_name: str = "Cutroom Edit",
        max_mb: float = DEFAULT_MOBILE_PREVIEW_MB,
        duration_s: float = 0.0,
        aspect: Literal["16:9", "9:16", "1:1"] = "16:9",
        **kwargs: Any,
    ) -> str:
        prev = render_mobile_preview(source_video_path, max_mb=max_mb)
        if not prev.ok:
            return json.dumps({"ok": False, "error": prev.error}, ensure_ascii=False)
        card = build_cutroom_review_card(
            project_name,
            prev.preview_path,
            duration_s=duration_s,
            aspect=aspect,
        )
        return json.dumps(
            {
                "ok": True,
                "preview_path": prev.preview_path,
                "size_mb": prev.size_mb,
                **card,
            },
            ensure_ascii=False,
        )


__all__ = ["CutroomMobilePreviewInput", "CutroomMobilePreviewTool"]
