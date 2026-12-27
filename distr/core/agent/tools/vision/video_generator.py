"""Video generator tool — Pixazo text-to-video when configured in Settings → LLMs."""

from __future__ import annotations

import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Optional

from langchain.tools import BaseTool
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)


class VideoGeneratorInput(BaseModel):
    prompt: str = Field(description="Description of the video clip to generate")
    output_path: Optional[str] = Field(default=None, description="Optional save path (folder or file). Defaults to desktop.")
    duration_sec: Optional[int] = Field(default=None, description="Optional target duration in seconds when the model supports it")


class VideoGeneratorTool(BaseTool):
    name: str = "video_generator"
    description: str = (
        "Generate a short video clip from a text prompt using the configured video model "
        "(Settings → LLMs → Video generation, Pixazo)."
    )
    args_schema: type[BaseModel] = VideoGeneratorInput

    def _config(self) -> tuple[str, str]:
        from distr.core.settings import load_settings_from_db
        from distr.core.chat import provider_slug

        settings = load_settings_from_db()
        provider = provider_slug(settings.get("video_llm_provider"))
        model = (settings.get("video_llm_model") or "").strip()
        return provider, model

    def _run(
        self,
        prompt: str = "",
        output_path: Optional[str] = None,
        duration_sec: Optional[int] = None,
        **kwargs,
    ) -> str:
        if not (prompt or "").strip():
            return "Error: No prompt provided."

        provider, model = self._config()
        if not provider or not model:
            return "Error: Video generation not configured. Set Provider and Model under Settings → LLMs → Video generation."

        if provider not in {"pixazo", "kie", "fal", "kling", "higgsfield"}:
            return (
                f"Error: Unsupported video provider '{provider}'. "
                "Configure Kie.ai, Pixazo, fal.ai, Kling, or Higgsfield under Settings -> LLMs -> Video."
            )

        try:
            from distr.core.settings import resolve_folder_path

            if output_path and output_path.lower() in {"desktop", "my desktop"}:
                folder = resolve_folder_path("desktop")
                final_path = None
            elif output_path and os.path.isdir(output_path):
                folder = output_path
                final_path = None
            elif output_path:
                final_path = output_path
                folder = None
            else:
                folder = resolve_folder_path("desktop")
                final_path = None

            if folder is not None:
                safe = "".join(c for c in prompt[:40] if c.isalnum() or c in (" ", "-", "_")).strip().replace(" ", "_") or "video"
                final_path = os.path.join(folder, f"{safe}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.mp4")

            if provider == "kie":
                import requests as _req
                from distr.core.third_party_keys import kie_api_key
                from distr.gui.utils.get_kie_models import kie_generate_media_url

                api_key = kie_api_key()
                if not api_key:
                    return "Error: Kie.ai API key not configured. Add it in Settings → Third Party Vendors."
                video_url = kie_generate_media_url(
                    api_key,
                    model,
                    prompt.strip(),
                    kind="video",
                    duration_sec=duration_sec,
                    timeout_sec=600,
                )
                vresp = _req.get(video_url, timeout=300)
                vresp.raise_for_status()
                Path(final_path).parent.mkdir(parents=True, exist_ok=True)
                with open(final_path, "wb") as fh:
                    fh.write(vresp.content)
                return f"Video saved to: {final_path}\n\nPrompt: {prompt.strip()}"

            if provider == "fal":
                import requests as _req
                from distr.core.third_party_keys import fal_api_key

                api_key = fal_api_key()
                if not api_key:
                    return "Error: fal.ai API key not configured. Add it in Settings -> Third Party Vendors."
                endpoint = f"https://fal.run/{model or 'fal-ai/veo3/fast'}"
                resp = _req.post(
                    endpoint,
                    headers={"Authorization": f"Key {api_key}", "Content-Type": "application/json"},
                    json={"prompt": prompt.strip(), **({"duration": f"{int(duration_sec)}s"} if duration_sec else {})},
                    timeout=300,
                )
                resp.raise_for_status()
                body = resp.json()
                vid = body.get("video") or {}
                vurl = vid.get("url") if isinstance(vid, dict) else str(vid or "")
                if not vurl:
                    return "Error: fal.ai returned no video URL."
                vresp = _req.get(vurl, timeout=300)
                vresp.raise_for_status()
                Path(final_path).parent.mkdir(parents=True, exist_ok=True)
                Path(final_path).write_bytes(vresp.content)
                return f"Video saved to: {final_path}\n\nPrompt: {prompt.strip()}"

            if provider == "higgsfield":
                import requests as _req
                from distr.core.third_party_keys import higgsfield_api_key

                api_key = higgsfield_api_key()
                if not api_key:
                    return "Error: Higgsfield API key not configured. Add it in Settings -> Third Party Vendors."
                resp = _req.post(
                    "https://platform.higgsfield.ai/v1/generations/video",
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json={"model": model or "dop-turbo", "prompt": prompt.strip(), "duration": int(duration_sec or 5)},
                    timeout=300,
                )
                resp.raise_for_status()
                body = resp.json()
                vurl = str(body.get("video_url") or (body.get("output") or {}).get("url") or "")
                if not vurl:
                    return "Error: Higgsfield returned no video URL."
                vresp = _req.get(vurl, timeout=300)
                vresp.raise_for_status()
                Path(final_path).parent.mkdir(parents=True, exist_ok=True)
                Path(final_path).write_bytes(vresp.content)
                return f"Video saved to: {final_path} (Higgsfield premium)\n\nPrompt: {prompt.strip()}"

            if provider == "kling":
                import requests as _req
                from distr.core.third_party_keys import kling_api_key

                api_key = kling_api_key()
                if not api_key:
                    return "Error: Kling AI API key not configured. Add it in Settings -> Third Party Vendors."
                resp = _req.post(
                    "https://api.klingai.com/v1/videos/text2video",
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json={"model_name": model or "kling-v2-6", "prompt": prompt.strip(), "duration": str(int(duration_sec or 5))},
                    timeout=300,
                )
                resp.raise_for_status()
                body = resp.json()
                vurl = str(((body.get("data") or {}).get("video_url")) or "")
                if not vurl:
                    return "Error: Kling AI returned no immediate video URL (task queued)."
                vresp = _req.get(vurl, timeout=300)
                vresp.raise_for_status()
                Path(final_path).parent.mkdir(parents=True, exist_ok=True)
                Path(final_path).write_bytes(vresp.content)
                return f"Video saved to: {final_path}\n\nPrompt: {prompt.strip()}"

            from distr.core.third_party_keys import pixazo_api_key
            from distr.core.pixazo_client import download_url_to_bytes, pixazo_generate_media_urls

            api_key = pixazo_api_key()
            if not api_key:
                return "Error: Pixazo API key not configured. Add it in Settings → Third Party Vendors."

            extra = {}
            if duration_sec:
                extra["duration"] = duration_sec
            urls = pixazo_generate_media_urls(api_key, model, prompt.strip(), extra=extra, timeout_sec=600)
            if not urls:
                return "Error: Pixazo returned no video URL."

            data = download_url_to_bytes(urls[0], timeout=300)
            Path(final_path).parent.mkdir(parents=True, exist_ok=True)
            with open(final_path, "wb") as fh:
                fh.write(data)
            return f"Video saved to: {final_path}\n\nPrompt: {prompt.strip()}"
        except Exception as exc:
            logger.error("VideoGeneratorTool failed: %s", exc, exc_info=True)
            return f"Error: {exc}"
