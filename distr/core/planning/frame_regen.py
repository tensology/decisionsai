"""Storyboard frame regeneration with cheapest-first model catalog, cost preview, and board consistency locks."""

from __future__ import annotations

import base64
import json
import re
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


FRAME_MODEL_CATALOG: list[dict[str, Any]] = [
    {
        "id": "pixazo:sdxl-base",
        "provider": "pixazo",
        "model": "sdxl-base",
        "name": "Pixazo · SDXL Base 1.0",
        "cost_usd": 0.0,
        "cost_label": "$0.00 (Free)",
        "supports_refs": False,
        "setting_key": "pixazo_key",
        "notes": "Free fast draft (text-to-image only).",
    },
    {
        "id": "ollama:x/flux2-klein:latest",
        "provider": "ollama",
        "model": "x/flux2-klein:latest",
        "name": "Ollama Local · Flux2 Klein",
        "cost_usd": 0.0,
        "cost_label": "$0.00 (Local)",
        "supports_refs": False,
        "setting_key": "ollama_enabled",
        "notes": "Runs locally via Ollama ($0).",
    },
    {
        "id": "openai:gpt-image-1-mini:low",
        "provider": "openai",
        "model": "gpt-image-1-mini",
        "quality": "low",
        "name": "OpenAI · GPT Image 1 Mini (low)",
        "cost_usd": 0.005,
        "cost_label": "~$0.005 / frame",
        "supports_refs": True,
        "setting_key": "openai_key",
        "notes": "Cheapest paid model with reference-image consistency.",
    },
    {
        "id": "openai:gpt-image-1:low",
        "provider": "openai",
        "model": "gpt-image-1",
        "quality": "low",
        "name": "OpenAI · GPT Image 1 (low)",
        "cost_usd": 0.011,
        "cost_label": "~$0.011 / frame",
        "supports_refs": True,
        "setting_key": "openai_key",
        "notes": "Fast OpenAI reference-image edit.",
    },
    {
        "id": "kie:nano-banana-pro",
        "provider": "kie",
        "model": "nano-banana-pro",
        "name": "Kie.ai · Nano Banana Pro",
        "cost_usd": 0.02,
        "cost_label": "~$0.020 / frame",
        "supports_refs": True,
        "setting_key": "kie_key",
        "notes": "Exact Lepton/Kie.ai Nano Banana Pro keyframe model.",
    },
    {
        "id": "pixazo:nano-banana-2",
        "provider": "pixazo",
        "model": "nano-banana-2",
        "name": "Pixazo · Nano Banana 2",
        "cost_usd": 0.03,
        "cost_label": "~$0.030 / frame",
        "supports_refs": False,
        "setting_key": "pixazo_key",
        "notes": "Closest visual match to Nano Banana style.",
    },
    {
        "id": "openrouter:google/gemini-2.5-flash-image-preview",
        "provider": "openrouter",
        "model": "google/gemini-2.5-flash-image-preview",
        "name": "OpenRouter · Gemini 2.5 Flash Image",
        "cost_usd": 0.039,
        "cost_label": "~$0.039 / frame",
        "supports_refs": True,
        "setting_key": "openrouter_key",
        "notes": "Strong character/style continuity with image refs.",
    },
    {
        "id": "openai:gpt-image-1:medium",
        "provider": "openai",
        "model": "gpt-image-1",
        "quality": "medium",
        "name": "OpenAI · GPT Image 1 (medium)",
        "cost_usd": 0.042,
        "cost_label": "~$0.042 / frame",
        "supports_refs": True,
        "setting_key": "openai_key",
        "notes": "High-detail OpenAI render with reference-image locks.",
    },
]


def _load_settings() -> dict[str, Any]:
    try:
        from distr.core.settings import load_settings_from_db

        return load_settings_from_db() or {}
    except Exception:
        return {}


def list_frame_models(settings: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    cfg = settings if settings is not None else _load_settings()
    out: list[dict[str, Any]] = []
    for entry in FRAME_MODEL_CATALOG:
        key_name = entry["setting_key"]
        available = bool(cfg.get(key_name))
        out.append({
            "id": entry["id"],
            "provider": entry["provider"],
            "model": entry["model"],
            "name": entry["name"],
            "cost_usd": entry["cost_usd"],
            "cost_label": entry["cost_label"],
            "supports_refs": entry["supports_refs"],
            "available": available,
            "notes": entry["notes"],
        })
    out.sort(key=lambda m: (not m["available"], m["cost_usd"], not m["supports_refs"]))
    return out


def compile_frame_prompt(
    *,
    shot_label: str = "",
    start_s: float | None = None,
    end_s: float | None = None,
    note: str = "",
    board_consistency: str = "",
    subject: str = "STORYBOARD KEYFRAME",
) -> str:
    parts: list[str] = []
    if shot_label or (start_s is not None and end_s is not None):
        timing = ""
        if start_s is not None and end_s is not None:
            dur = max(0.0, float(end_s) - float(start_s))
            timing = f" ({start_s:.2f}s - {end_s:.2f}s, {dur:.2f}s duration)"
        parts.append(f"{subject}: {shot_label}{timing}".strip())
    if note and note.strip():
        parts.append(f"SHOT DIRECTION & CONTEXT:\n{note.strip()}")
    if board_consistency and board_consistency.strip():
        parts.append(
            "BOARD-WIDE CONSISTENCY & ASSET LOCKS (must match all other frames on this board):\n"
            + board_consistency.strip()
        )
    parts.append("OUTPUT: Single clean 16:9 widescreen cinematic keyframe, no UI chrome, no watermarks, no text overlays unless explicitly requested.")
    return "\n\n".join(parts)


def _safe_screen_key(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", str(raw or "").strip()).strip("._")
    if not cleaned:
        raise ValueError("Invalid screen_key.")
    return cleaned


def _resolve_reference_files(planning_dir: Path, screen_key: str, reference_screens: list[str] | None) -> list[Path]:
    refs: list[Path] = []
    seen: set[Path] = set()
    for name in (reference_screens or []):
        try:
            key = _safe_screen_key(name)
        except ValueError:
            continue
        for ext in (".png", ".jpg", ".jpeg", ".webp"):
            cand = planning_dir / f"{key}{ext}"
            if cand.exists() and cand.is_file() and cand not in seen:
                seen.add(cand)
                refs.append(cand)
                break
    return refs[:4]


def _write_thumb(png_path: Path, thumb_path: Path) -> None:
    try:
        from PIL import Image

        with Image.open(png_path) as im:
            im = im.convert("RGB")
            im.thumbnail((480, 270))
            im.save(thumb_path, format="JPEG", quality=86, optimize=True)
    except Exception:
        pass


def _generate_openai(prompt: str, *, model: str, quality: str, api_key: str, ref_paths: list[Path], out_path: Path) -> None:
    import httpx

    headers = {"Authorization": f"Bearer {api_key}"}
    if ref_paths:
        files = []
        opened = []
        try:
            for p in ref_paths[:3]:
                fh = open(p, "rb")
                opened.append(fh)
                files.append(("image[]", (p.name, fh, "image/png")))
            data = {"model": model, "prompt": prompt, "size": "1536x1024", "quality": quality}
            with httpx.Client(timeout=120.0) as client:
                resp = client.post("https://api.openai.com/v1/images/edits", headers=headers, data=data, files=files)
        finally:
            for fh in opened:
                fh.close()
    else:
        payload = {"model": model, "prompt": prompt, "size": "1536x1024", "quality": quality}
        with httpx.Client(timeout=120.0) as client:
            resp = client.post("https://api.openai.com/v1/images/generations", headers=headers, json=payload)

    if resp.status_code >= 400:
        raise RuntimeError(f"OpenAI image error ({resp.status_code}): {resp.text[:300]}")
    body = resp.json()
    item = (body.get("data") or [{}])[0]
    if item.get("b64_json"):
        out_path.write_bytes(base64.b64decode(item["b64_json"]))
    elif item.get("url"):
        with urllib.request.urlopen(item["url"], timeout=60) as r:
            out_path.write_bytes(r.read())
    else:
        raise RuntimeError("OpenAI returned no image payload.")


def _generate_pixazo(prompt: str, *, model: str, api_key: str, out_path: Path) -> None:
    from distr.core.pixazo_client import download_url_to_bytes, pixazo_generate_media_urls

    urls = pixazo_generate_media_urls(api_key, model, prompt, timeout_sec=180)
    if not urls:
        raise RuntimeError("Pixazo returned no image URL.")
    out_path.write_bytes(download_url_to_bytes(urls[0]))


def _generate_kie(prompt: str, *, model: str, api_key: str, ref_paths: list[Path], out_path: Path) -> None:
    import time
    import httpx
    from distr.core.planning.gen_models import _kie_upload

    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    payload = {
        "model": model,
        "input": {
            "prompt": prompt,
            "aspect_ratio": "16:9",
            "output_format": "png",
        },
    }
    if ref_paths:
        payload["input"]["image_input"] = [_kie_upload(api_key, path) for path in ref_paths]
    with httpx.Client(timeout=60.0) as client:
        resp = client.post("https://api.kie.ai/api/v1/jobs/createTask", headers=headers, json=payload)
        if resp.status_code >= 400:
            raise RuntimeError(f"Kie.ai createTask error ({resp.status_code}): {resp.text[:300]}")
        body = resp.json()
        task_id = (body.get("data") or {}).get("taskId") or body.get("taskId")
        if not task_id:
            raise RuntimeError(f"Kie.ai returned no taskId: {body}")
        deadline = time.time() + 180.0
        while time.time() < deadline:
            time.sleep(2.5)
            poll = client.get(f"https://api.kie.ai/api/v1/jobs/recordInfo?taskId={task_id}", headers=headers)
            if poll.status_code >= 400:
                continue
            pdata = (poll.json() or {}).get("data") or {}
            state = str(pdata.get("state") or "").lower()
            if state == "success":
                raw = pdata.get("resultJson") or "{}"
                parsed = json.loads(raw) if isinstance(raw, str) else raw
                urls = parsed.get("resultUrls") or parsed.get("urls") or []
                if not urls:
                    raise RuntimeError(f"Kie.ai task succeeded without resultUrls: {parsed}")
                with urllib.request.urlopen(urls[0], timeout=60) as r:
                    out_path.write_bytes(r.read())
                return
            if state in ("fail", "failed", "error"):
                raise RuntimeError(str(pdata.get("failMsg") or "Kie.ai generation failed."))
        raise RuntimeError("Kie.ai generation timed out after 180s.")


def _generate_via_tool(prompt: str, *, provider: str, model: str, ref_paths: list[Path], out_path: Path) -> None:
    from distr.core.agent.tools.vision.image_generator import ImageGeneratorTool

    tool = ImageGeneratorTool()
    refs = ",".join(str(p) for p in ref_paths) if ref_paths else None
    result = tool._run(prompt=prompt, output_path=str(out_path), reference_images=refs)
    if not out_path.exists() or out_path.stat().st_size == 0:
        raise RuntimeError(result or f"{provider}:{model} did not produce an image.")


def regenerate_frame(
    planning_dir: Path,
    *,
    screen_key: str,
    shot_label: str = "",
    start_s: float | None = None,
    end_s: float | None = None,
    note: str = "",
    board_consistency: str = "",
    model_id: str | None = None,
    reference_screens: list[str] | None = None,
    dry_run: bool = False,
    subject: str = "STORYBOARD KEYFRAME",
) -> dict[str, Any]:
    key = _safe_screen_key(screen_key)
    cfg = _load_settings()
    models = list_frame_models(cfg)
    chosen = next((m for m in models if m["id"] == model_id), None) if model_id else None
    if not chosen:
        chosen = next((m for m in models if m["available"]), models[0])
    spec = next((e for e in FRAME_MODEL_CATALOG if e["id"] == chosen["id"]), FRAME_MODEL_CATALOG[0])

    ref_paths = _resolve_reference_files(planning_dir, key, reference_screens) if chosen["supports_refs"] else []
    compiled = compile_frame_prompt(
        shot_label=shot_label,
        start_s=start_s,
        end_s=end_s,
        note=note,
        board_consistency=board_consistency,
        subject=subject,
    )

    if dry_run:
        return {
            "dry_run": True,
            "screen_key": key,
            "model_id": chosen["id"],
            "model_name": chosen["name"],
            "available": chosen["available"],
            "estimated_cost_usd": chosen["cost_usd"],
            "cost_label": chosen["cost_label"],
            "supports_refs": chosen["supports_refs"],
            "kie_image_inputs": spec["provider"] == "kie" and spec["supports_refs"],
            "reference_files": [p.name for p in ref_paths],
            "compiled_prompt": compiled,
        }

    if not chosen["available"]:
        raise ValueError(f"Model {chosen['name']} is not configured in DecisionsAI Settings.")

    planning_dir.mkdir(parents=True, exist_ok=True)
    out_png = planning_dir / f"{key}.png"
    out_thumb = planning_dir / f"{key}.thumb.jpg"
    out_json = planning_dir / f"{key}.json"

    provider = spec["provider"]
    if provider == "openai":
        _generate_openai(
            compiled,
            model=spec["model"],
            quality=spec.get("quality", "low"),
            api_key=str(cfg.get("openai_key") or ""),
            ref_paths=ref_paths,
            out_path=out_png,
        )
    elif provider == "pixazo":
        _generate_pixazo(
            compiled,
            model=spec["model"],
            api_key=str(cfg.get("pixazo_key") or ""),
            out_path=out_png,
        )
    elif provider == "kie":
        _generate_kie(
            compiled,
            model=spec["model"],
            api_key=str(cfg.get("kie_key") or ""),
            ref_paths=ref_paths,
            out_path=out_png,
        )
    else:
        _generate_via_tool(
            compiled,
            provider=provider,
            model=spec["model"],
            ref_paths=ref_paths,
            out_path=out_png,
        )

    _write_thumb(out_png, out_thumb)
    now_iso = datetime.now(timezone.utc).isoformat()
    meta: dict[str, Any] = {}
    if out_json.exists():
        try:
            meta = json.loads(out_json.read_text(encoding="utf-8"))
        except Exception:
            meta = {}
    meta.update({
        "screen_id": key,
        "captured_at": now_iso,
        "start_s": start_s,
        "end_s": end_s,
        "prompt": note,
        "board_consistency": board_consistency,
        "compiled_prompt": compiled,
        "model": chosen["id"],
        "estimated_cost_usd": chosen["cost_usd"],
        "reference_assets": [p.name for p in ref_paths],
    })
    out_json.write_text(json.dumps(meta, indent=2), encoding="utf-8")

    return {
        "ok": True,
        "screen_key": key,
        "model_id": chosen["id"],
        "model_name": chosen["name"],
        "estimated_cost_usd": chosen["cost_usd"],
        "cost_label": chosen["cost_label"],
        "captured_at": now_iso,
        "reference_files": [p.name for p in ref_paths],
        "compiled_prompt": compiled,
    }
