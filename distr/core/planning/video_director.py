"""GPT-6.3 Astra multimodal Video Director for continuity, beat-sync, and final render QA."""

from __future__ import annotations

import json
import logging
import mimetypes
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from distr.core.planning import blender_previz as bp
from distr.core.planning import final_render as fr
from distr.core.planning.film_bible import read_film_bible

logger = logging.getLogger(__name__)

ASTRA_MODEL = "gpt-6.3-astra"
OPENAI_BASE = "https://api.openai.com/v1"
MAX_VIDEO_BYTES = 250 * 1024 * 1024
MAX_AUDIO_BYTES = 50 * 1024 * 1024
# Standard pricing from OpenAI GPT-6.3 Astra docs ($8 / 1M input, $40 / 1M output).
INPUT_COST_PER_M = 8.0
OUTPUT_COST_PER_M = 40.0


def _openai_key(settings: dict[str, Any] | None = None) -> str:
    if settings is None:
        try:
            from distr.core.settings import load_settings_from_db

            settings = load_settings_from_db() or {}
        except Exception:
            settings = {}
    key = str((settings or {}).get("openai_key") or "").strip()
    if key:
        return key
    try:
        from distr.core import third_party_keys as keys

        if hasattr(keys, "openai_api_key"):
            return str(keys.openai_api_key() or "").strip()
    except Exception:
        pass
    return ""


def director_status(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "available": bool(_openai_key(settings)),
        "model": ASTRA_MODEL,
        "pricing_label": "$8/M in · $40/M out",
    }


def estimate_director_cost(
    *,
    video_paths: list[Path] | None = None,
    audio_paths: list[Path] | None = None,
    prompt_chars: int = 2000,
    expected_output_tokens: int = 900,
) -> dict[str, Any]:
    """Bounded token/dollar cost quote before calling OpenAI Files + Responses API."""
    v_tokens = sum(max(1200, int(Path(p).stat().st_size / 2200)) for p in (video_paths or []) if Path(p).is_file())
    a_tokens = sum(max(400, int(Path(p).stat().st_size / 3000)) for p in (audio_paths or []) if Path(p).is_file())
    t_tokens = max(250, prompt_chars // 4)
    in_tokens = v_tokens + a_tokens + t_tokens
    est_usd = round((in_tokens / 1_000_000.0) * INPUT_COST_PER_M + (expected_output_tokens / 1_000_000.0) * OUTPUT_COST_PER_M, 4)
    return {
        "model": ASTRA_MODEL,
        "estimated_input_tokens": in_tokens,
        "estimated_output_tokens": expected_output_tokens,
        "estimated_cost_usd": max(0.01, round(est_usd, 3)),
        "cost_label": f"~${max(0.01, est_usd):.2f}",
        "media_files": [Path(p).name for p in [*(video_paths or []), *(audio_paths or [])] if Path(p).is_file()],
    }


def _upload_openai_file(client: Any, api_key: str, file_path: Path, *, max_bytes: int) -> str:
    p = Path(file_path)
    if not p.is_file():
        raise FileNotFoundError(f"Media file not found: {p.name}")
    size = p.stat().st_size
    if size <= 0 or size > max_bytes:
        raise ValueError(f"{p.name} exceeds the upload size limit for Astra review.")
    mime = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
    with p.open("rb") as fh:
        resp = client.post(
            f"{OPENAI_BASE}/files",
            headers={"Authorization": f"Bearer {api_key}"},
            data={"purpose": "user_data"},
            files={"file": (p.name, fh, mime)},
            timeout=180.0,
        )
    if resp.status_code >= 400:
        raise RuntimeError(f"OpenAI file upload failed ({resp.status_code}): {resp.text[:240]}")
    fid = (resp.json() or {}).get("id")
    if not fid:
        raise RuntimeError("OpenAI file upload returned no file ID.")
    return str(fid)


def _delete_openai_file(client: Any, api_key: str, file_id: str) -> None:
    try:
        client.delete(
            f"{OPENAI_BASE}/files/{file_id}",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=20.0,
        )
    except Exception:
        logger.debug("Ignoring cleanup failure for OpenAI file %s", file_id)


def _extract_response_text(body: dict[str, Any]) -> str:
    if isinstance(body.get("output_text"), str) and body["output_text"].strip():
        return body["output_text"].strip()
    parts: list[str] = []
    for item in body.get("output") or []:
        if not isinstance(item, dict):
            continue
        for chunk in item.get("content") or []:
            if isinstance(chunk, dict) and isinstance(chunk.get("text"), str):
                parts.append(chunk["text"])
    return "".join(parts).strip()


def _extract_json(text: str) -> dict[str, Any]:
    raw = str(text or "").strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", raw)
    if fence:
        raw = fence.group(1).strip()
    start = raw.find("{")
    end = raw.rfind("}")
    if start >= 0 and end > start:
        try:
            parsed = json.loads(raw[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    return {"summary": raw[:1200]}


def _invoke_astra(
    *,
    prompt: str,
    video_items: list[tuple[str, Path]] | None = None,
    audio_items: list[tuple[str, Path]] | None = None,
    settings: dict[str, Any] | None = None,
    max_output_tokens: int | None = None,
    usage_receipt: dict[str, Any] | None = None,
) -> dict[str, Any]:
    import httpx

    api_key = _openai_key(settings)
    if not api_key:
        raise ValueError("Configure your OpenAI API key in DecisionsAI Settings to run GPT-6.3 Astra.")

    uploaded_ids: list[str] = []
    content: list[dict[str, Any]] = [{"type": "input_text", "text": prompt}]
    has_video = False

    with httpx.Client(timeout=240.0) as client:
        try:
            for label, vpath in video_items or []:
                fid = _upload_openai_file(client, api_key, vpath, max_bytes=MAX_VIDEO_BYTES)
                uploaded_ids.append(fid)
                content.append({"type": "input_text", "text": f"[Video attachment: {label}]"})
                content.append({"type": "input_video_reference", "execution": "server", "file_id": fid})
                has_video = True

            for label, apath in audio_items or []:
                fid = _upload_openai_file(client, api_key, apath, max_bytes=MAX_AUDIO_BYTES)
                uploaded_ids.append(fid)
                content.append({"type": "input_text", "text": f"[Audio attachment: {label}]"})
                content.append({"type": "input_audio", "file_id": fid})

            payload: dict[str, Any] = {
                "model": ASTRA_MODEL,
                "input": [{"role": "user", "content": content}],
            }
            if has_video:
                payload["tools"] = [{"type": "video_read", "execution": "server"}]
            if max_output_tokens is not None:
                payload["max_output_tokens"] = max_output_tokens
                payload["reasoning"] = {"effort": "low"}

            resp = client.post(
                f"{OPENAI_BASE}/responses",
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json=payload,
                timeout=300.0,
            )
            if resp.status_code >= 400:
                raise RuntimeError(f"OpenAI Astra request failed ({resp.status_code}): {resp.text[:300]}")
            body = resp.json()
            if usage_receipt is not None:
                usage_receipt.update(
                    status=body.get("status"),
                    model=body.get("model"),
                    usage=body.get("usage") or {},
                    video_reads=sum(item.get("type") == "video_read_call" for item in body.get("output") or []),
                )
            text = _extract_response_text(body)
            return _extract_json(text)
        finally:
            for fid in uploaded_ids:
                _delete_openai_file(client, api_key, fid)


def audit_final_render(
    planning_dir: Path,
    *,
    board_id: int,
    version: str,
    audio_path: Path | None = None,
    previz_mp4: Path | None = None,
    dry_run: bool = True,
    settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Review final.mp4 (+ optional Blender previz + audio + Film Bible) with GPT-6.3 Astra."""
    clean_ver = fr._validate_version(version)
    pdir = Path(planning_dir)
    vdir = fr._version_dir(pdir, board_id, clean_ver)
    job = fr._read_job(vdir)
    final_mp4 = vdir / "final.mp4"
    if not job or not final_mp4.is_file():
        raise LookupError(f"Completed final render {clean_ver} was not found.")

    video_items: list[tuple[str, Path]] = [(f"Final render {clean_ver}", final_mp4)]
    if previz_mp4 and Path(previz_mp4).is_file():
        video_items.append(("Approved Blender 3D previz reference", Path(previz_mp4)))
    audio_items: list[tuple[str, Path]] = []
    if audio_path and Path(audio_path).is_file():
        audio_items.append(("Soundtrack audio track", Path(audio_path)))

    bible = str((read_film_bible(pdir) or {}).get("content") or "").split("## References")[0][:2500]
    seg_summary = [
        {"index": s["index"], "start_s": s["start_s"], "end_s": s["end_s"], "shots": s.get("shots", []), "prompt": s.get("prompt", "")[:300]}
        for s in (job.get("segments") or [])
    ]
    prompt = (
        "You are a senior film finisher and multimodal Continuity Director reviewing a rendered AI video. "
        "Watch every segment carefully with video_read and listen to the attached soundtrack.\n\n"
        f"Film Bible locks:\n{bible}\n\n"
        f"Segment plan:\n{json.dumps(seg_summary, indent=2)}\n\n"
        "Return ONLY one valid JSON object matching:\n"
        "{\n"
        '  "overall_score": 0-100,\n'
        '  "verdict": "pass" | "needs_fix",\n'
        '  "summary": "2-sentence overview",\n'
        '  "audio_sync_notes": "assessment of music beat cuts & audio timing",\n'
        '  "visual_continuity_notes": "character/lighting/palette/camera continuity across seams",\n'
        '  "segment_verdicts": [{"segment_index": 0, "status": "pass"|"fail", "note": "...", "suggested_prompt_fix": "..."}],\n'
        '  "issues": [{"timestamp_s": 0.0, "segment_index": 0, "category": "continuity|audio_sync|camera|artifact", "detail": "..."}]\n'
        "}"
    )

    quote = estimate_director_cost(
        video_paths=[p for _, p in video_items],
        audio_paths=[p for _, p in audio_items],
        prompt_chars=len(prompt),
    )
    available = director_status(settings)["available"]
    if dry_run:
        return {"ok": True, "dry_run": True, "available": available, "version": clean_ver, **quote}

    raw = _invoke_astra(prompt=prompt, video_items=video_items, audio_items=audio_items, settings=settings)
    report = {
        "model": ASTRA_MODEL,
        "audited_at": datetime.now(timezone.utc).isoformat(),
        "overall_score": int(raw.get("overall_score") or 0) if str(raw.get("overall_score") or "").isdigit() else raw.get("overall_score", 0),
        "verdict": "pass" if str(raw.get("verdict") or "").lower() == "pass" else "needs_fix",
        "summary": str(raw.get("summary") or "Review completed."),
        "audio_sync_notes": str(raw.get("audio_sync_notes") or ""),
        "visual_continuity_notes": str(raw.get("visual_continuity_notes") or ""),
        "segment_verdicts": raw.get("segment_verdicts") if isinstance(raw.get("segment_verdicts"), list) else [],
        "issues": raw.get("issues") if isinstance(raw.get("issues"), list) else [],
    }
    job["qa_report"] = report
    fr._write_json_atomic(vdir / "job.json", job)
    return {"ok": True, "dry_run": False, "version": clean_ver, "report": report, **quote}


def audit_blender_preview(
    planning_dir: Path,
    *,
    board_id: int,
    version: str,
    audio_path: Path | None = None,
    dry_run: bool = True,
    settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Review Blender previz.mp4 + soundtrack with GPT-6.3 Astra and propose concrete scene/camera refinements."""
    clean_ver = bp._validate_version(version)
    pdir = Path(planning_dir)
    vdir = bp._version_dir(pdir, board_id, clean_ver)
    previz_mp4 = vdir / "previz.mp4"
    meta_path = vdir / "meta.json"
    if not previz_mp4.is_file() or not meta_path.is_file():
        raise LookupError(f"Blender previz {clean_ver} was not found.")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))

    video_items = [(f"Blender previz {clean_ver}", previz_mp4)]
    audio_items = [("Soundtrack audio track", Path(audio_path))] if (audio_path and Path(audio_path).is_file()) else []
    bible = str((read_film_bible(pdir) or {}).get("content") or "").split("## References")[0][:2500]
    prompt = (
        "You are a 3D Cinematography & Previz Director reviewing a Blender 3D previz against the soundtrack and Film Bible.\n\n"
        f"Film Bible:\n{bible}\n\n"
        f"Current Blender camera map:\n{meta.get('camera_map_context', '')}\n\n"
        "Return ONLY one valid JSON object:\n"
        "{\n"
        '  "overall_score": 0-100,\n'
        '  "summary": "assessment of 3D camera blocking, framing, and music beat alignment",\n'
        '  "issues": [{"timestamp_s": 0.0, "detail": "..."}],\n'
        '  "suggested_revision_prompt": "clear 1-2 sentence instruction to pass directly into Blender AI revision"\n'
        "}"
    )
    quote = estimate_director_cost(
        video_paths=[previz_mp4],
        audio_paths=[p for _, p in audio_items],
        prompt_chars=len(prompt),
    )
    available = director_status(settings)["available"]
    if dry_run:
        return {"ok": True, "dry_run": True, "available": available, "version": clean_ver, **quote}

    raw = _invoke_astra(prompt=prompt, video_items=video_items, audio_items=audio_items, settings=settings)
    review = {
        "model": ASTRA_MODEL,
        "reviewed_at": datetime.now(timezone.utc).isoformat(),
        "overall_score": raw.get("overall_score", 0),
        "summary": str(raw.get("summary") or "Review completed."),
        "issues": raw.get("issues") if isinstance(raw.get("issues"), list) else [],
        "suggested_revision_prompt": str(raw.get("suggested_revision_prompt") or "").strip(),
    }
    meta["astra_review"] = review
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return {"ok": True, "dry_run": False, "version": clean_ver, "review": review, **quote}


def suggest_layers_from_transcript(
    vtt_path: Path | None,
    *,
    instruction: str,
    duration_s: float = 30.0,
    accent_color: str = "#f97316",
    use_ai: bool = False,
    settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate timestamped text/widget/HyperFrame suggestions aligned with WebVTT narration cues."""
    from distr.core.planning.tutorial_import import parse_vtt_cues

    cues = parse_vtt_cues(vtt_path) if vtt_path and Path(vtt_path).is_file() else []
    clean_instr = str(instruction or "").strip() or "Highlight key workflow steps cleanly"
    dur = max(2.0, float(duration_s or (cues[-1]["end_s"] if cues else 30.0)))

    if use_ai and cues and _openai_key(settings):
        try:
            import httpx

            api_key = _openai_key(settings)
            cue_lines = "\n".join(f"[{c['start_s']:.2f}s - {c['end_s']:.2f}s] {c['text']}" for c in cues[:80])
            prompt = (
                "Given these narration cues and user instruction, pick up to 4 concise on-screen overlay callouts "
                "snapped cleanly to cue start times.\n"
                f"Instruction: {clean_instr}\n"
                f"Accent: {accent_color}\nCues:\n{cue_lines}\n\n"
                'Return ONLY JSON: {"layers":[{"kind":"widget"|"text"|"hyperframe","name":"...","text":"...","start":0.0,"duration":3.5,"x":50,"y":80,"width_pct":44,"cue_text":"..."}]}'
            )
            with httpx.Client(timeout=45.0) as client:
                resp = client.post(
                    f"{OPENAI_BASE}/responses",
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json={"model": ASTRA_MODEL, "input": [{"role": "user", "content": [{"type": "input_text", "text": prompt}]}]},
                )
            if resp.status_code < 400:
                parsed = _extract_json(_extract_response_text(resp.json()))
                ai_layers = parsed.get("layers")
                if isinstance(ai_layers, list) and ai_layers:
                    normalized = []
                    for i, raw in enumerate(ai_layers[:6]):
                        kind = str(raw.get("kind") or "widget").lower()
                        if kind not in {"text", "widget", "hyperframe"}:
                            kind = "widget"
                        st = max(0.0, min(dur - 0.5, float(raw.get("start") or 0.0)))
                        ld = max(1.0, min(10.0, float(raw.get("duration") or 3.5)))
                        item = {
                            "id": f"ai-sug-{i + 1}-{int(st * 10)}",
                            "kind": kind,
                            "name": str(raw.get("name") or raw.get("text") or "AI Callout")[:60],
                            "text": str(raw.get("text") or raw.get("name") or "")[:120],
                            "start": round(st, 2),
                            "duration": round(ld, 2),
                            "x": float(raw.get("x") or 50),
                            "y": float(raw.get("y") or (16 if kind == "text" else 80)),
                            "width_pct": float(raw.get("width_pct") or 42),
                            "cue_text": str(raw.get("cue_text") or "")[:140],
                            "lane": kind,
                            "accent_color": accent_color,
                        }
                        if kind == "widget":
                            item["html"] = (
                                f'<div style="padding:10px 16px;border-radius:10px;background:rgba(15,23,42,.88);border:1px solid {accent_color};color:#f8fafc;">'
                                f'<div style="font-size:11px;letter-spacing:.08em;text-transform:uppercase;color:{accent_color};font-weight:700">{item["name"]}</div>'
                                f'<div style="font-size:15px;font-weight:700;margin-top:2px">{item["text"]}</div></div>'
                            )
                        normalized.append(item)
                    return {"ok": True, "mode": "ai", "layers": normalized, "summary": f"Matched {len(normalized)} cue overlays via AI."}
        except Exception:
            pass

    # Deterministic keyword & pacing matcher against VTT cues
    stop_words = {"the", "and", "for", "with", "when", "that", "this", "from", "into", "about", "where", "add", "show", "card", "widget", "callout", "overlay", "every", "mention", "mentions"}
    tokens = [w for w in re.findall(r"[a-z0-9]{3,}", clean_instr.lower()) if w not in stop_words]
    matched_cues: list[tuple[int, dict[str, Any]]] = []
    if cues:
        for cue in cues:
            txt_l = cue["text"].lower()
            score = sum(1 for tok in tokens if tok in txt_l)
            if score > 0:
                matched_cues.append((score, cue))
        matched_cues.sort(key=lambda pair: (-pair[0], pair[1]["start_s"]))
        picked = [c for _, c in matched_cues[:4]]
        if not picked:
            step = max(1, len(cues) // 3)
            picked = cues[::step][:3]
    else:
        picked = [{"start_s": round(i * dur / 3.0, 2), "end_s": round(min(dur, i * dur / 3.0 + 3.5), 2), "text": clean_instr} for i in range(3)]

    layers = []
    for idx, cue in enumerate(sorted(picked, key=lambda c: c["start_s"])):
        st = round(max(0.0, float(cue["start_s"])), 2)
        raw_dur = float(cue["end_s"]) - float(cue["start_s"])
        ld = round(max(2.2, min(5.0, raw_dur if raw_dur > 1.0 else 3.5)), 2)
        snippet = str(cue["text"]).strip()
        short_title = " ".join(snippet.split()[:5]).rstrip(".,;:")
        use_hf = "hyperframe" in clean_instr.lower()
        kind = "hyperframe" if use_hf else ("text" if "text" in clean_instr.lower() else "widget")
        item: dict[str, Any] = {
            "id": f"ai-cue-{idx + 1}-{int(st * 10)}",
            "kind": kind,
            "name": short_title or f"Callout {idx + 1}",
            "text": snippet[:90],
            "start": st,
            "duration": ld,
            "x": 24 if kind == "widget" else 50,
            "y": 78 if kind != "text" else 16,
            "width_pct": 44 if kind != "text" else 76,
            "cue_text": snippet[:140],
            "lane": kind,
            "accent_color": accent_color,
        }
        if kind == "widget":
            item["html"] = (
                f'<div style="padding:10px 16px;border-radius:10px;background:rgba(15,23,42,.88);border:1px solid {accent_color};color:#f8fafc;">'
                f'<div style="font-size:11px;letter-spacing:.08em;text-transform:uppercase;color:{accent_color};font-weight:700">{short_title}</div>'
                f'<div style="font-size:14px;font-weight:600;margin-top:2px">{snippet[:84]}</div></div>'
            )
        layers.append(item)
    return {
        "ok": True,
        "mode": "transcript_match",
        "layers": layers,
        "summary": f"Generated {len(layers)} timestamped overlay suggestion(s) from {len(cues)} caption cues.",
    }


def _probe_mean_volume_db(mp4_path: Path) -> float | None:
    import shutil
    import subprocess

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not mp4_path.is_file():
        return None
    proc = subprocess.run(
        [ffmpeg, "-hide_banner", "-nostats", "-t", "20", "-i", str(mp4_path), "-af", "volumedetect", "-f", "null", "-"],
        capture_output=True,
        text=True,
        timeout=25,
    )
    m = re.search(r"mean_volume:\s*([-0-9.]+)\s*dB", proc.stderr or "")
    return round(float(m.group(1)), 2) if m else None


def audit_continuous_stream(
    planning_dir: Path,
    *,
    chapters: list[dict[str, Any]],
    project_folder: Path,
    use_ai: bool = False,
    settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Audit loudness, blank heads, resolution, and caption coverage across sequential storyboard chapters."""
    from distr.core.planning.tutorial_import import detect_leading_blank_seconds, parse_vtt_cues, probe_video_info

    pfolder = Path(project_folder)
    media_root = (pfolder / "media").resolve()
    chapter_reports: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    global_cursor = 0.0
    prev_db: float | None = None
    expected_res: tuple[int, int] | None = None

    for idx, ch in enumerate(chapters):
        title = str(ch.get("title") or f"Chapter {idx + 1}")
        rel_vid = str(ch.get("media_path") or "").strip().lstrip("/")
        if rel_vid.startswith("media/"):
            rel_vid = rel_vid[len("media/") :]
        vid_path = (media_root / rel_vid).resolve() if rel_vid else None
        if vid_path and (media_root not in vid_path.parents or not vid_path.is_file()):
            vid_path = None
        src_start = float(ch.get("source_start") or 0.0)
        dur = float(ch.get("duration_s") or 0.0)
        mean_db = None
        has_audio = False
        res_str = ""
        blank_s = 0.0
        if vid_path:
            vinfo = probe_video_info(vid_path)
            if dur <= 0:
                dur = max(0.5, float(vinfo.get("duration_s") or 2.0) - src_start)
            has_audio = bool(vinfo.get("has_audio"))
            w, h = int(vinfo.get("width") or 0), int(vinfo.get("height") or 0)
            res_str = f"{w}x{h}" if w and h else ""
            if w and h:
                if expected_res is None:
                    expected_res = (w, h)
                elif (w, h) != expected_res:
                    issues.append({
                        "chapter": title,
                        "global_start_s": round(global_cursor, 2),
                        "severity": "warn",
                        "category": "resolution",
                        "detail": f"Resolution {w}x{h} differs from opener {expected_res[0]}x{expected_res[1]}.",
                    })
            if has_audio:
                mean_db = _probe_mean_volume_db(vid_path)
                if prev_db is not None and mean_db is not None and abs(mean_db - prev_db) > 5.0:
                    issues.append({
                        "chapter": title,
                        "global_start_s": round(global_cursor, 2),
                        "severity": "warn",
                        "category": "loudness",
                        "detail": f"Audio loudness shifts {mean_db - prev_db:+.1f} dB from previous chapter ({prev_db:.1f} dB -> {mean_db:.1f} dB).",
                    })
                if mean_db is not None:
                    prev_db = mean_db
            else:
                issues.append({
                    "chapter": title,
                    "global_start_s": round(global_cursor, 2),
                    "severity": "warn",
                    "category": "audio_missing",
                    "detail": "Chapter video has no embedded narration/audio stream.",
                })
            if src_start <= 0.01:
                blank_s = detect_leading_blank_seconds(vid_path, max_scan_s=1.0, step_s=0.25)
                if blank_s > 0.2:
                    issues.append({
                        "chapter": title,
                        "global_start_s": round(global_cursor, 2),
                        "severity": "warn",
                        "category": "blank_head",
                        "detail": f"Leading {blank_s:.2f}s solid flash detected at frame 0 (trim source_start recommended).",
                    })

        rel_vtt = str(ch.get("vtt_path") or "").strip().lstrip("/")
        if rel_vtt.startswith("media/"):
            rel_vtt = rel_vtt[len("media/") :]
        vtt_file = (media_root / rel_vtt).resolve() if rel_vtt else None
        cue_count = len(parse_vtt_cues(vtt_file)) if (vtt_file and media_root in vtt_file.parents and vtt_file.is_file()) else 0
        if cue_count == 0:
            issues.append({
                "chapter": title,
                "global_start_s": round(global_cursor, 2),
                "severity": "info",
                "category": "captions",
                "detail": "No .vtt caption cues linked for this chapter.",
            })

        chapter_reports.append({
            "index": idx + 1,
            "board_id": ch.get("board_id"),
            "title": title,
            "global_start_s": round(global_cursor, 2),
            "duration_s": round(dur, 2),
            "resolution": res_str,
            "mean_volume_db": mean_db,
            "cue_count": cue_count,
            "leading_blank_s": blank_s,
        })
        global_cursor += max(0.2, dur)

    score = max(40, 100 - len(issues) * 8)
    ai_summary = ""
    if use_ai and _openai_key(settings):
        try:
            import httpx

            api_key = _openai_key(settings)
            prompt = (
                "Summarize video/audio continuity readiness across these stitched tutorial chapters in 2 concise sentences:\n"
                f"Chapters: {json.dumps(chapter_reports[:25])}\nIssues: {json.dumps(issues[:20])}"
            )
            with httpx.Client(timeout=40.0) as client:
                resp = client.post(
                    f"{OPENAI_BASE}/responses",
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json={"model": ASTRA_MODEL, "input": [{"role": "user", "content": [{"type": "input_text", "text": prompt}]}]},
                )
            if resp.status_code < 400:
                ai_summary = _extract_response_text(resp.json()).strip()[:600]
        except Exception:
            ai_summary = ""

    return {
        "ok": True,
        "total_duration_s": round(global_cursor, 2),
        "chapter_count": len(chapter_reports),
        "overall_score": score,
        "verdict": "pass" if not any(it["severity"] == "warn" for it in issues) else "needs_fix",
        "summary": ai_summary or (f"Audited {len(chapter_reports)} chapters ({global_cursor:.1f}s total): {len(issues)} issue(s) found." if issues else f"All {len(chapter_reports)} chapters passed loudness, resolution, and caption checks."),
        "chapters": chapter_reports,
        "issues": issues,
    }
