"""Dynamic Kie.ai model catalog fetcher and unified media job runner (https://api.kie.ai)."""

from __future__ import annotations

import json
import logging
import time
from typing import Any

import requests

logger = logging.getLogger(__name__)

KIE_API_BASE = "https://api.kie.ai"
_RAW_CATALOG_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_RAW_CATALOG_TTL_S = 300.0


def _fetch_kie_raw_models(api_key: str) -> list[dict[str, Any]]:
    """Fetch the full /api/v1/models list once and share across image/video filters to avoid rate limits."""
    import hashlib
    key = (api_key or "").strip()
    if not key:
        return []
    key_hash = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    cached = _RAW_CATALOG_CACHE.get(key_hash)
    now = time.monotonic()
    if cached and (now - cached[0]) < _RAW_CATALOG_TTL_S:
        return cached[1]
    resp = requests.get(
        f"{KIE_API_BASE}/api/v1/models",
        headers={"Authorization": f"Bearer {key}"},
        timeout=20,
    )
    resp.raise_for_status()
    body = resp.json()
    if body.get("code") != 200:
        raise RuntimeError(f"Kie.ai /api/v1/models error: {body.get('msg') or body.get('code')}")
    raw_models = (body.get("data") or {}).get("models") or []
    _RAW_CATALOG_CACHE[key_hash] = (now, raw_models)
    return raw_models


def get_kie_models(api_key: str, media_type: str | None = None) -> list[dict[str, Any]]:
    """Fetch live Kie.ai models from GET /api/v1/models and normalize for DecisionsAI dropdowns.

    Args:
        api_key: Kie.ai Bearer token.
        media_type: "image" (Text to Image), "video" (Text to Video), or None (all).
    """
    raw_models = _fetch_kie_raw_models(api_key)
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in raw_models:
        if not isinstance(row, dict):
            continue
        mid = str(row.get("model") or row.get("slug") or "").strip()
        if not mid or mid in seen:
            continue
        tasks = [str(t).strip() for t in (row.get("taskType") or []) if t]
        tasks_lower = {t.lower() for t in tasks}
        if media_type == "image" and "text to image" not in tasks_lower:
            continue
        if media_type == "video" and "text to video" not in tasks_lower:
            continue
        if media_type in ("audio", "music", "sfx"):
            audio_match = any(
                k in t or k in mid.lower()
                for t in tasks_lower
                for k in ("audio", "music", "sound", "speech", "sfx", "suno")
            ) or any(k in mid.lower() for k in ("suno", "sound-effect", "music", "audio", "sfx"))
            if not audio_match:
                continue
        seen.add(mid)
        provider_brand = str(row.get("provider") or "").strip()
        title = str(row.get("title") or mid).strip()
        # Keep dropdown labels crisp and readable
        display_name = f"{provider_brand} · {mid}" if provider_brand and provider_brand.lower() not in mid.lower() else mid
        input_mods = ["text"]
        output_mods: list[str] = []
        if any("image to" in t for t in tasks_lower):
            input_mods.append("image")
        if "text to image" in tasks_lower or "image to image" in tasks_lower:
            output_mods.append("image")
        if "text to video" in tasks_lower or "image to video" in tasks_lower:
            output_mods.append("video")
        if any(k in t for t in tasks_lower for k in ("audio", "music", "sound", "sfx", "speech")) or any(
            k in mid.lower() for k in ("suno", "sound-effect", "music", "sfx")
        ):
            output_mods.append("audio")
        if "chat" in tasks_lower:
            output_mods.append("text")

        out.append({
            "id": mid,
            "name": display_name,
            "title": title,
            "provider_brand": provider_brand,
            "task_types": tasks,
            "pricing_desc": str(row.get("pricingDesc") or "").strip(),
            "input_modalities": input_mods,
            "output_modalities": output_mods,
            "available": True,
        })

    out.sort(key=lambda r: r["name"].lower())
    return out


def kie_generate_media_url(
    api_key: str,
    model: str,
    prompt: str,
    *,
    kind: str = "image",
    duration_sec: int | None = None,
    timeout_sec: int = 360,
) -> str:
    """Run any Kie.ai unified createTask model and poll recordInfo until a media URL is returned."""
    key = (api_key or "").strip()
    if not key:
        raise ValueError("Kie.ai API key is not configured.")
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    model_id = (model or "").strip()
    if model_id.startswith("kie:"):
        model_id = model_id[4:]

    input_payload: dict[str, Any] = {"prompt": prompt.strip()}
    if kind == "image":
        input_payload.setdefault("aspect_ratio", "1:1")
        input_payload.setdefault("resolution", "1K")
    elif kind == "video" and duration_sec:
        input_payload["duration"] = str(int(duration_sec))

    create_resp = requests.post(
        f"{KIE_API_BASE}/api/v1/jobs/createTask",
        headers=headers,
        json={"model": model_id, "input": input_payload},
        timeout=30,
    )
    create_resp.raise_for_status()
    create_body = create_resp.json()
    if create_body.get("code") != 200:
        raise RuntimeError(f"Kie.ai createTask failed ({create_body.get('code')}): {create_body.get('msg')}")
    task_id = str((create_body.get("data") or {}).get("taskId") or "").strip()
    if not task_id:
        raise RuntimeError("Kie.ai createTask returned no taskId.")

    deadline = time.monotonic() + max(30, int(timeout_sec))
    while time.monotonic() < deadline:
        poll = requests.get(
            f"{KIE_API_BASE}/api/v1/jobs/recordInfo",
            params={"taskId": task_id},
            headers={"Authorization": f"Bearer {key}"},
            timeout=20,
        )
        poll.raise_for_status()
        pdata = poll.json()
        if pdata.get("code") != 200:
            raise RuntimeError(f"Kie.ai recordInfo failed: {pdata.get('msg') or pdata.get('code')}")
        info = pdata.get("data") or {}
        state = str(info.get("state") or "").strip().lower()
        if state == "success":
            raw_res = info.get("resultJson") or info.get("result") or "{}"
            parsed = json.loads(raw_res) if isinstance(raw_res, str) else (raw_res or {})
            urls = parsed.get("resultUrls") or parsed.get("urls") or []
            if isinstance(urls, list) and urls:
                return str(urls[0])
            if isinstance(parsed.get("url"), str) and parsed["url"]:
                return parsed["url"]
            raise RuntimeError("Kie.ai task succeeded but returned no media URL.")
        if state in {"fail", "failed", "error"}:
            raise RuntimeError(f"Kie.ai task failed: {info.get('failMsg') or info.get('failCode') or state}")
        time.sleep(3.0)

    raise TimeoutError(f"Kie.ai task {task_id} timed out after {timeout_sec}s.")
