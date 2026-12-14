"""Local FFmpeg MP4 export for DecisionsAI Cutroom timelines (video clips, multi-audio, overlays, captions)."""

from __future__ import annotations

import concurrent.futures
import html as _html
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import textwrap
import threading
import time
import uuid
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable

from PIL import Image, ImageDraw, ImageFont

SAFE_EXPORT_NAME = re.compile(r"^[A-Za-z0-9._-]{1,120}\.mp4$")
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp")
VIDEO_EXTS = (".mp4", ".mov", ".m4v", ".webm")


def _slug(text: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", str(text or "storyboard").strip().lower()).strip("-")
    return (cleaned or "storyboard")[:48]


def _resolve_shot_image(planning_dir: Path, screen_key: str) -> Path | None:
    key = str(screen_key or "").strip()
    if not key or "/" in key or "\\" in key or ".." in key:
        return None
    for base in (planning_dir, planning_dir / "interface-shots"):
        if not base.is_dir():
            continue
        for ext in IMAGE_EXTS:
            cand = base / f"{key}{ext}"
            if cand.is_file():
                return cand
    return None


def _resolve_audio_file(planning_dir: Path, audio_asset_id: str | None) -> Path | None:
    if not audio_asset_id:
        return None
    raw = str(audio_asset_id).strip()
    if not raw or "/" in raw or "\\" in raw or ".." in raw:
        return None
    for sub in ("attachments", "assets"):
        d = planning_dir / sub
        if not d.is_dir():
            continue
        direct = d / raw
        if direct.is_file():
            return direct
        for hit in d.glob(f"{raw}*"):
            if hit.is_file():
                return hit
    return None


def _safe_media_path(project_folder: Path | None, rel_path: str | None) -> Path | None:
    if not project_folder or not rel_path:
        return None
    clean = str(rel_path).strip().lstrip("/")
    if not clean or ".." in clean or "\\" in clean:
        return None
    if clean.startswith("media/"):
        clean = clean[len("media/") :]
    media_root = (Path(project_folder) / "media").resolve()
    target = (media_root / clean).resolve()
    if (media_root == target or media_root in target.parents) and target.is_file():
        return target
    return None


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for font_path in (
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ):
        if Path(font_path).is_file():
            try:
                return ImageFont.truetype(font_path, max(12, int(size)))
            except Exception:
                continue
    return ImageFont.load_default()


def _parse_hex_rgba(value: str | None, fallback: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    raw = str(value or "").strip()
    m = re.fullmatch(r"#([0-9a-fA-F]{6})([0-9a-fA-F]{2})?", raw)
    if m:
        hx = m.group(1)
        alpha = int(m.group(2), 16) if m.group(2) else 255
        return (int(hx[0:2], 16), int(hx[2:4], 16), int(hx[4:6], 16), alpha)
    return fallback


def _render_box_overlay_png(
    out_png: Path,
    *,
    width: int,
    height: int,
    text: str,
    title: str = "",
    x_pct: float = 10.0,
    y_pct: float = 78.0,
    w_pct: float = 80.0,
    font_size: int = 28,
    fg_hex: str = "#f8fafc",
    bg_hex: str = "#0b1124d9",
    accent_hex: str = "#f97316",
    is_widget: bool = False,
) -> Path:
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    fg = _parse_hex_rgba(fg_hex, (248, 250, 252, 255))
    bg = _parse_hex_rgba(bg_hex, (11, 17, 36, 220))
    accent = _parse_hex_rgba(accent_hex, (249, 115, 22, 255))
    font = _load_font(font_size)
    title_font = _load_font(max(14, int(font_size * 0.65)))

    bx = max(8, int(round(width * max(0.0, min(90.0, x_pct)) / 100.0)))
    by = max(8, int(round(height * max(0.0, min(92.0, y_pct)) / 100.0)))
    bw = max(160, min(width - bx - 8, int(round(width * max(12.0, min(96.0, w_pct)) / 100.0))))

    lines = textwrap.wrap(str(text or "").strip(), width=max(16, int(bw / max(10, font_size * 0.56))))[:4]
    pad_x, pad_y = 20, 14
    line_h = int(font_size * 1.32)
    title_h = int(font_size * 0.95) if (is_widget and title) else 0
    bh = max(44, pad_y * 2 + title_h + max(1, len(lines)) * line_h)
    if by + bh > height - 8:
        by = max(8, height - bh - 8)

    draw.rounded_rectangle([bx, by, bx + bw, by + bh], radius=12, fill=bg, outline=accent if is_widget else None, width=2 if is_widget else 0)
    ty = by + pad_y
    if title_h:
        draw.text((bx + pad_x, ty), str(title).upper()[:48], fill=accent, font=title_font)
        ty += title_h
    for ln in lines:
        draw.text((bx + pad_x, ty), ln, fill=fg, font=font)
        ty += line_h
    img.save(out_png, format="PNG")
    return out_png


_BLOCKED_HTML_TAGS = frozenset({"script", "iframe", "object", "embed", "form", "meta", "base", "frame", "frameset", "link"})
_VOID_HTML_TAGS = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"})


class _SafeFragmentParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in _BLOCKED_HTML_TAGS:
            if t not in _VOID_HTML_TAGS:
                self._skip_depth += 1
            return
        if self._skip_depth:
            return
        clean_attrs: list[str] = []
        for k, v in attrs:
            kl = k.lower()
            if kl.startswith("on") or kl == "srcdoc":
                continue
            val = "" if v is None else str(v)
            if kl in {"href", "src", "xlink:href"} and val.strip().lower().startswith(("javascript:", "data:text/html")):
                continue
            clean_attrs.append(f'{k}="{_html.escape(val, quote=True)}"' if v is not None else k)
        attr_str = (" " + " ".join(clean_attrs)) if clean_attrs else ""
        self.parts.append(f"<{tag}{attr_str}>")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _BLOCKED_HTML_TAGS:
            if t not in _VOID_HTML_TAGS and self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if not self._skip_depth and t not in _VOID_HTML_TAGS:
            self.parts.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self.parts.append(data)

    def handle_entityref(self, name: str) -> None:
        if not self._skip_depth:
            self.parts.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        if not self._skip_depth:
            self.parts.append(f"&#{name};")


def _sanitize_html_fragment(raw: str) -> str:
    parser = _SafeFragmentParser()
    parser.feed(str(raw or ""))
    parser.close()
    return "".join(parser.parts).strip()


def _compute_layer_box(layer: dict[str, Any], *, width: int, height: int, default_w: float = 38.0) -> tuple[int, int, int, int]:
    box_anchor = layer.get("width_pct") is None and (layer.get("w") is not None or layer.get("h") is not None)
    x_val = float(layer.get("x") if layer.get("x") is not None else (4.0 if box_anchor else 50.0))
    y_val = float(layer.get("y") if layer.get("y") is not None else (6.0 if box_anchor else 50.0))
    w_val = float(layer.get("width_pct") if layer.get("width_pct") is not None else (layer.get("w") if layer.get("w") is not None else default_w))
    ow = max(64, int(round(width * max(6.0, min(100.0, w_val)) / 100.0)))
    ow = ow if ow % 2 == 0 else ow + 1
    if box_anchor and layer.get("h") is not None:
        oh = max(48, int(round(height * max(8.0, min(100.0, float(layer["h"]))) / 100.0)))
    elif str(layer.get("kind") or "") == "hyperframe":
        oh = max(64, int(round(ow * 9.0 / 16.0)))
    else:
        oh = max(48, min(height - 16, int(round(height * 0.45))))
    oh = min(height, oh if oh % 2 == 0 else oh + 1)
    ow = min(width, ow)
    if box_anchor:
        ox = max(0, min(width - ow, int(round(width * max(0.0, min(95.0, x_val)) / 100.0))))
        oy = max(0, min(height - oh, int(round(height * max(0.0, min(95.0, y_val)) / 100.0))))
    else:
        cx = width * max(0.0, min(100.0, x_val)) / 100.0
        cy = height * max(0.0, min(100.0, y_val)) / 100.0
        ox = max(0, min(width - ow, int(round(cx - ow / 2.0))))
        oy = max(0, min(height - oh, int(round(cy - oh / 2.0))))
    return ox, oy, ow, oh


def _run_outside_event_loop(fn: Callable[[], Any]) -> Any:
    import asyncio
    try:
        asyncio.get_running_loop()
        has_loop = True
    except RuntimeError:
        has_loop = False
    if not has_loop:
        return fn()
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(fn).result()


def _render_browser_layer_overlay(
    tmp_dir: Path,
    *,
    ffmpeg: str | None,
    layer: dict[str, Any],
    idx: int,
    project_folder: Path | None,
    width: int,
    height: int,
    fps: int,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any] | None:
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        return None

    kind = str(layer.get("kind") or "").strip().lower()
    start = max(0.0, float(layer.get("start") or 0.0))
    dur = max(0.2, float(layer.get("duration") or 3.0))
    end = start + dur
    ox, oy, ow, oh = _compute_layer_box(layer, width=width, height=height, default_w=92.0 if kind == "hyperframe" else 38.0)

    url_to_load = ""
    html_doc = ""
    animated = False
    in_offset = max(0.0, float(layer.get("in_offset") or 0.0))

    if kind == "hyperframe":
        slug = str(layer.get("composition_slug") or layer.get("slug") or "").strip()
        if not slug or ".." in slug or "/" in slug or "\\" in slug:
            return None
        hf_html = _safe_media_path(project_folder, f"hyperframes/{slug}/index.html")
        if not hf_html:
            return None
        url_to_load = hf_html.as_uri()
        animated = True
    elif kind == "widget":
        raw_html = str(layer.get("html") or "").strip()
        if not raw_html:
            return None
        safe_frag = _sanitize_html_fragment(raw_html)
        if not safe_frag:
            return None
        animated = "--tl-progress" in safe_frag
        html_doc = (
            "<!doctype html><html><head><meta charset='utf-8'>"
            "<style>html,body{margin:0;padding:0;width:100%;height:100%;background:transparent !important;color-scheme:dark light;display:flex;align-items:center;justify-content:center;overflow:hidden;font-family:Inter,system-ui,sans-serif;}</style>"
            f"</head><body><div id='wroot' style='width:100%;'>{safe_frag}</div></body></html>"
        )
    elif kind == "image":
        raw_svg = str(layer.get("svg") or "").strip()
        media_svg = _safe_media_path(project_folder, layer.get("media_path"))
        if media_svg and media_svg.suffix.lower() == ".svg":
            raw_svg = media_svg.read_text(encoding="utf-8", errors="replace")
        if not raw_svg:
            return None
        safe_svg = _sanitize_html_fragment(raw_svg)
        if not safe_svg:
            return None
        html_doc = (
            "<!doctype html><html><head><meta charset='utf-8'>"
            "<style>html,body{margin:0;padding:0;width:100%;height:100%;background:transparent !important;display:flex;align-items:center;justify-content:center;overflow:hidden;}svg{max-width:100%;max-height:100%;width:100%;height:auto;}</style>"
            f"</head><body>{safe_svg}</body></html>"
        )
    else:
        return None

    anim_fps = min(10, max(4, int(fps // 2) or 8)) if kind == "hyperframe" else 8
    n_frames = max(2, min(240, int(math.ceil(dur * anim_fps)))) if (animated and ffmpeg) else 1

    def _capture() -> dict[str, Any] | None:
        frame_dir = tmp_dir / f"browser_ov_{idx:04d}"
        frame_dir.mkdir(parents=True, exist_ok=True)
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": ow, "height": oh}, device_scale_factor=1)
            page = context.new_page()
            try:
                if url_to_load:
                    page.goto(url_to_load, wait_until="domcontentloaded")
                    page.add_style_tag(content="html,body{background:transparent !important;color-scheme:dark light !important;}")
                else:
                    page.set_content(html_doc, wait_until="domcontentloaded")
                page.wait_for_timeout(60)
                if n_frames == 1:
                    out_png = tmp_dir / f"ov_browser_{idx:04d}.png"
                    page.screenshot(path=str(out_png), omit_background=True)
                    return {"path": out_png, "start": start, "end": end, "x": ox, "y": oy, "animated": False}
                for f_idx in range(n_frames):
                    if cancel_event and cancel_event.is_set():
                        raise RuntimeError("Export cancelled.")
                    local_t = min(dur, f_idx / float(anim_fps))
                    progress = max(0.0, min(1.0, local_t / max(0.05, dur)))
                    if kind == "hyperframe":
                        seek_t = in_offset + local_t
                        page.evaluate(
                            "(t) => { const tl = window.__timelines && (window.__timelines.main || Object.values(window.__timelines)[0]); if (tl && tl.seek) { tl.pause?.(); tl.seek(t); } window.postMessage({type:'hf-seek', time:t}, '*'); }",
                            seek_t,
                        )
                    else:
                        page.evaluate(
                            "(p) => { const el = document.getElementById('wroot'); if (el) el.style.setProperty('--tl-progress', String(p)); }",
                            progress,
                        )
                    page.wait_for_timeout(15)
                    page.screenshot(path=str(frame_dir / f"frame_{f_idx:05d}.png"), omit_background=True)
            finally:
                context.close()
                browser.close()
        out_mov = tmp_dir / f"ov_browser_{idx:04d}.mov"
        subprocess.run(
            [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-framerate", str(anim_fps),
                "-i", str(frame_dir / "frame_%05d.png"),
                "-c:v", "png", "-pix_fmt", "rgba",
                str(out_mov),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=120,
        )
        return {"path": out_mov, "start": start, "end": end, "x": ox, "y": oy, "animated": True}

    try:
        return _run_outside_event_loop(_capture)
    except RuntimeError:
        raise
    except Exception:
        return None


def _collect_timed_overlays(
    tmp_dir: Path,
    *,
    visual_layers: list[dict[str, Any]],
    project_folder: Path | None,
    width: int,
    height: int,
    fps: int = 24,
    ffmpeg: str | None = None,
    cancel_event: threading.Event | None = None,
) -> list[dict[str, Any]]:
    from distr.core.planning.tutorial_import import parse_vtt_cues

    overlays: list[dict[str, Any]] = []
    idx = 0
    for layer in visual_layers:
        if cancel_event and cancel_event.is_set():
            raise RuntimeError("Export cancelled.")
        if not isinstance(layer, dict) or layer.get("hidden"):
            continue
        kind = str(layer.get("kind") or "text").strip().lower()
        start = max(0.0, float(layer.get("start") or 0.0))
        dur = max(0.2, float(layer.get("duration") or 3.0))
        end = start + dur

        if kind in {"hyperframe", "widget"} or (kind == "image" and (layer.get("svg") or str(layer.get("media_path") or "").lower().endswith(".svg"))):
            idx += 1
            browser_ov = _render_browser_layer_overlay(
                tmp_dir,
                ffmpeg=ffmpeg,
                layer=layer,
                idx=idx,
                project_folder=project_folder,
                width=width,
                height=height,
                fps=fps,
                cancel_event=cancel_event,
            )
            if browser_ov is not None:
                overlays.append(browser_ov)
                continue

        if kind == "captions":
            vtt_file = _safe_media_path(project_folder, layer.get("media_path"))
            for cue in parse_vtt_cues(vtt_file) if vtt_file else []:
                c_start = round(start + float(cue["start_s"]), 3)
                c_end = round(min(end, start + float(cue["end_s"])), 3)
                if c_end <= c_start + 0.05:
                    continue
                idx += 1
                png_path = _render_box_overlay_png(
                    tmp_dir / f"ov_{idx:04d}.png",
                    width=width,
                    height=height,
                    text=cue["text"],
                    x_pct=12.0,
                    y_pct=82.0,
                    w_pct=76.0,
                    font_size=26,
                    bg_hex="#070b18cc",
                )
                overlays.append({"path": png_path, "start": c_start, "end": c_end, "x": 0, "y": 0})
        elif kind == "text":
            txt = str(layer.get("text") or layer.get("name") or "").strip()
            if not txt:
                continue
            idx += 1
            png_path = _render_box_overlay_png(
                tmp_dir / f"ov_{idx:04d}.png",
                width=width,
                height=height,
                text=txt,
                x_pct=float(layer.get("x") if layer.get("x") is not None else 12.0),
                y_pct=float(layer.get("y") if layer.get("y") is not None else 76.0),
                w_pct=float(layer.get("w") if layer.get("w") is not None else (layer.get("width_pct") if layer.get("width_pct") is not None else 76.0)),
                font_size=int(layer.get("font_size") or 30),
                fg_hex=str(layer.get("color") or "#f8fafc"),
                bg_hex=str(layer.get("bg_color") or "#0b1124cc"),
            )
            overlays.append({"path": png_path, "start": start, "end": end, "x": 0, "y": 0})
        elif kind == "widget":
            title = str(layer.get("title") or layer.get("widget_type") or "Note").strip()
            body = str(layer.get("text") or layer.get("body") or layer.get("name") or "").strip()
            if not (title or body):
                continue
            idx += 1
            png_path = _render_box_overlay_png(
                tmp_dir / f"ov_{idx:04d}.png",
                width=width,
                height=height,
                text=body,
                title=title,
                x_pct=float(layer.get("x") if layer.get("x") is not None else 6.0),
                y_pct=float(layer.get("y") if layer.get("y") is not None else 72.0),
                w_pct=float(layer.get("w") if layer.get("w") is not None else (layer.get("width_pct") if layer.get("width_pct") is not None else 48.0)),
                font_size=int(layer.get("font_size") or 24),
                fg_hex=str(layer.get("color") or "#f8fafc"),
                bg_hex=str(layer.get("bg_color") or "#0b1124e0"),
                accent_hex=str(layer.get("accent_color") or "#f97316"),
                is_widget=True,
            )
            overlays.append({"path": png_path, "start": start, "end": end, "x": 0, "y": 0})
        elif kind == "image":
            img_path = _safe_media_path(project_folder, layer.get("media_path"))
            if img_path and img_path.suffix.lower() in IMAGE_EXTS:
                idx += 1
                ox = int(round(width * max(0.0, min(95.0, float(layer.get("x") or 8.0))) / 100.0))
                oy = int(round(height * max(0.0, min(95.0, float(layer.get("y") or 8.0))) / 100.0))
                ow = max(32, int(round(width * max(4.0, min(100.0, float(layer.get("w") or layer.get("width_pct") or 24.0))) / 100.0)))
                resized = tmp_dir / f"ov_img_{idx:04d}.png"
                with Image.open(img_path) as im:
                    im = im.convert("RGBA")
                    im.thumbnail((ow, height))
                    im.save(resized, format="PNG")
                overlays.append({"path": resized, "start": start, "end": end, "x": ox, "y": oy})
    return overlays


def _build_audio_mix(
    ffmpeg: str,
    *,
    tmp_dir: Path,
    audio_tracks: list[dict[str, Any]],
    total_duration: float,
) -> Path | None:
    usable = [t for t in audio_tracks if t.get("path") and Path(t["path"]).is_file() and not t.get("muted") and float(t.get("volume", 1.0)) > 0.001]
    if not usable:
        return None
    out_wav = tmp_dir / "mixed_audio.wav"
    cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error"]
    filter_parts: list[str] = []
    speech_labels: list[str] = []
    music_labels: list[str] = []
    for i, trk in enumerate(usable):
        src_start = max(0.0, float(trk.get("source_start") or 0.0))
        dur = max(0.1, float(trk.get("duration") or total_duration))
        start_ms = max(0, int(round(float(trk.get("start") or 0.0) * 1000)))
        vol = max(0.0, min(2.0, float(trk.get("volume", 1.0))))
        cmd += ["-ss", f"{src_start:.3f}", "-t", f"{dur:.3f}", "-i", str(trk["path"])]
        chain = f"[{i}:a]aformat=sample_rates=44100:channel_layouts=stereo,volume={vol:.3f}"
        fin = max(0.04, float(trk.get("fade_in") or 0.0)) if dur > 0.25 else max(0.0, float(trk.get("fade_in") or 0.0))
        fout = max(0.04, float(trk.get("fade_out") or 0.0)) if dur > 0.25 else max(0.0, float(trk.get("fade_out") or 0.0))
        if fin > 0.01 and dur > fin * 1.4:
            chain += f",afade=t=in:st=0:d={fin:.3f}"
        if fout > 0.01 and dur > fout * 1.4:
            chain += f",afade=t=out:st={max(0.0, dur - fout):.3f}:d={fout:.3f}"
        if start_ms > 0:
            chain += f",adelay={start_ms}|{start_ms}"
        lbl = f"a{i}"
        filter_parts.append(f"{chain}[{lbl}]")
        if trk.get("is_music"):
            music_labels.append(f"[{lbl}]")
        else:
            speech_labels.append(f"[{lbl}]")

    if speech_labels and music_labels:
        # Sidechain-duck music stems gently under narration and recombine without clipping
        sp_in = speech_labels[0] if len(speech_labels) == 1 else "[spmix]"
        if len(speech_labels) > 1:
            filter_parts.append(f"{''.join(speech_labels)}amix=inputs={len(speech_labels)}:duration=longest:dropout_transition=0[spmix]")
        mu_in = music_labels[0] if len(music_labels) == 1 else "[mumix]"
        if len(music_labels) > 1:
            filter_parts.append(f"{''.join(music_labels)}amix=inputs={len(music_labels)}:duration=longest:dropout_transition=0[mumix]")
        filter_parts.append(f"{sp_in}asplit=2[sp_dry][sp_sc]")
        filter_parts.append(f"{mu_in}[sp_sc]sidechaincompress=threshold=0.025:ratio=4:attack=60:release=350[mu_duck]")
        filter_parts.append(f"[sp_dry][mu_duck]amix=inputs=2:duration=longest:dropout_transition=0,alimiter=limit=0.95,atrim=duration={total_duration:.3f}[aout]")
    else:
        all_labels = speech_labels + music_labels
        joined = "".join(all_labels)
        filter_parts.append(f"{joined}amix=inputs={len(all_labels)}:duration=longest:dropout_transition=0,alimiter=limit=0.95,atrim=duration={total_duration:.3f}[aout]")
    cmd += ["-filter_complex", ";".join(filter_parts), "-map", "[aout]", "-c:a", "pcm_s16le", str(out_wav)]
    subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=300)
    return out_wav if out_wav.is_file() else None


def export_storyboard_mp4(
    planning_dir: Path,
    clips: list[dict[str, Any]],
    *,
    board_name: str = "storyboard",
    audio_path: Path | None = None,
    audio_asset_id: str | None = None,
    project_folder: Path | None = None,
    audio_layers: list[dict[str, Any]] | None = None,
    visual_layers: list[dict[str, Any]] | None = None,
    width: int = 1280,
    height: int = 720,
    fps: int = 30,
    progress_cb: Callable[[int, str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Render ordered Cutroom clips (stills + videos), multi-track audio, and overlays into H.264 MP4."""
    from distr.core.planning.tutorial_import import probe_video_info

    def _report(pct: int, msg: str) -> None:
        if cancel_event and cancel_event.is_set():
            raise RuntimeError("Export cancelled.")
        if progress_cb:
            progress_cb(max(0, min(100, int(pct))), msg)

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg is not installed on this machine. Install ffmpeg to export MP4.")
    if not clips:
        raise ValueError("No clips provided to export.")

    pdir = Path(planning_dir)
    proj_root = Path(project_folder) if project_folder else pdir.parent
    exports_dir = pdir / "exports"
    exports_dir.mkdir(parents=True, exist_ok=True)
    filename = f"{_slug(board_name)}-{int(time.time())}.mp4"
    out_path = exports_dir / filename

    resolved_audio = audio_path if (audio_path and audio_path.is_file()) else _resolve_audio_file(pdir, audio_asset_id)

    total_duration = 0.0
    collected_audio: list[dict[str, Any]] = []
    _report(5, "Preparing clips")
    with tempfile.TemporaryDirectory(prefix="decisions_tl_export_") as tmp:
        tmp_dir = Path(tmp)
        segment_paths: list[Path] = []
        vf = (
            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=#0b1120,setsar=1,format=yuv420p"
        )
        for idx, clip in enumerate(clips):
            _report(5 + int(35 * (idx / max(1, len(clips)))), f"Processing clip {idx + 1} of {len(clips)}")
            dur = max(0.2, min(1800.0, float(clip.get("duration") or 2.0)))
            clip_start = total_duration
            total_duration += dur
            src_start = max(0.0, float(clip.get("source_start") or 0.0))
            vid = _safe_media_path(proj_root, clip.get("media_path"))
            seg = tmp_dir / f"seg_{idx:03d}.mp4"
            if vid is not None and vid.suffix.lower() in VIDEO_EXTS:
                cmd = [
                    ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-ss", f"{src_start:.3f}", "-t", f"{dur:.3f}", "-i", str(vid),
                    "-an", "-r", str(fps), "-vf", vf,
                    "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                    str(seg),
                ]
                if not clip.get("muted"):
                    try:
                        if probe_video_info(vid).get("has_audio"):
                            collected_audio.append({
                                "path": vid,
                                "start": clip_start,
                                "source_start": src_start,
                                "duration": dur,
                                "volume": float(clip.get("volume", 1.0)),
                                "muted": False,
                                "is_music": False,
                            })
                    except Exception:
                        pass
            else:
                img = _resolve_shot_image(pdir, str(clip.get("screen_key") or ""))
                if img is not None:
                    cmd = [
                        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                        "-loop", "1", "-t", f"{dur:.3f}", "-i", str(img),
                        "-an", "-r", str(fps), "-vf", vf,
                        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                        str(seg),
                    ]
                else:
                    cmd = [
                        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "lavfi", "-i", f"color=c=#0b1120:s={width}x{height}:r={fps}:d={dur:.3f}",
                        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                        str(seg),
                    ]
            subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=300)
            segment_paths.append(seg)

        _report(42, "Concatenating video segments")
        concat_file = tmp_dir / "concat.txt"
        concat_file.write_text(
            "\n".join(f"file '{str(p).replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}'" for p in segment_paths) + "\n",
            encoding="utf-8",
        )
        base_mp4 = tmp_dir / "base.mp4"
        subprocess.run(
            [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(concat_file), "-c", "copy", str(base_mp4)],
            check=True, capture_output=True, text=True, timeout=300,
        )

        _report(55, "Rendering overlays")
        current_video = base_mp4
        overlays = _collect_timed_overlays(
            tmp_dir,
            visual_layers=list(visual_layers or []),
            project_folder=proj_root,
            width=width,
            height=height,
            fps=fps,
            ffmpeg=ffmpeg,
            cancel_event=cancel_event,
        )
        for batch_idx in range(0, len(overlays), 10):
            _report(65 + int(20 * (batch_idx / max(1, len(overlays)))), f"Compositing overlays ({batch_idx + 1}/{len(overlays)})")
            chunk = overlays[batch_idx : batch_idx + 10]
            nxt_video = tmp_dir / f"ov_step_{batch_idx}.mp4"
            ov_cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", str(current_video)]
            f_parts = []
            prev_lbl = "[0:v]"
            for j, ov in enumerate(chunk, start=1):
                if ov.get("animated"):
                    ov_cmd += ["-itsoffset", f"{ov['start']:.3f}", "-i", str(ov["path"])]
                    expr = f"overlay={int(ov['x'])}:{int(ov['y'])}:eof_action=pass:enable='between(t,{ov['start']:.3f},{ov['end']:.3f})'"
                else:
                    ov_cmd += ["-loop", "1", "-t", f"{total_duration:.3f}", "-i", str(ov["path"])]
                    expr = f"overlay={int(ov['x'])}:{int(ov['y'])}:enable='between(t,{ov['start']:.3f},{ov['end']:.3f})'"
                out_lbl = f"[v{j}]" if j < len(chunk) else "[vout]"
                f_parts.append(f"{prev_lbl}[{j}:v]{expr}{out_lbl}")
                prev_lbl = out_lbl
            ov_cmd += ["-filter_complex", ";".join(f_parts), "-map", "[vout]", "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", str(nxt_video)]
            subprocess.run(ov_cmd, check=True, capture_output=True, text=True, timeout=300)
            current_video = nxt_video

        _report(88, "Mixing audio tracks")
        if resolved_audio is not None:
            collected_audio.append({"path": resolved_audio, "start": 0.0, "source_start": 0.0, "duration": total_duration, "volume": 1.0, "muted": False, "is_music": False})
        for al in audio_layers or []:
            if not isinstance(al, dict):
                continue
            apath = _safe_media_path(proj_root, al.get("media_path"))
            if not apath and al.get("path") and Path(str(al["path"])).is_file():
                apath = Path(str(al["path"]))
            if apath:
                stem = str(al.get("stem") or al.get("lane") or "").strip().lower()
                collected_audio.append({
                    "path": apath,
                    "start": float(al.get("start") or 0.0),
                    "source_start": float(al.get("source_start") or 0.0),
                    "duration": float(al.get("duration") or total_duration),
                    "volume": float(al.get("volume", 1.0)),
                    "fade_in": float(al.get("fade_in") or 0.0),
                    "fade_out": float(al.get("fade_out") or 0.0),
                    "muted": bool(al.get("muted")),
                    "is_music": stem == "music" or "music" in stem,
                })

        mixed_wav = _build_audio_mix(ffmpeg, tmp_dir=tmp_dir, audio_tracks=collected_audio, total_duration=total_duration)
        _report(95, "Finalizing MP4")
        if mixed_wav is not None:
            final_cmd = [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(current_video), "-i", str(mixed_wav),
                "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-shortest",
                "-movflags", "+faststart", str(out_path),
            ]
        else:
            final_cmd = [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(current_video), "-c:v", "copy", "-movflags", "+faststart", str(out_path),
            ]
        subprocess.run(final_cmd, check=True, capture_output=True, text=True, timeout=300)

    _report(100, "Export complete")
    return {
        "ok": True,
        "filename": filename,
        "path": str(out_path),
        "duration_s": round(total_duration, 2),
        "clip_count": len(clips),
        "overlay_count": len(overlays),
        "has_audio": mixed_wav is not None,
    }


_JOBS_LOCK = threading.Lock()
_EXPORT_JOBS: dict[str, dict[str, Any]] = {}
_EXPORT_CANCEL: dict[str, threading.Event] = {}


def _job_file(planning_dir: Path, job_id: str) -> Path:
    safe_id = re.sub(r"[^A-Za-z0-9_-]", "", str(job_id or ""))[:48]
    return Path(planning_dir) / "exports" / "jobs" / f"{safe_id}.json"


def _persist_job(planning_dir: Path, job: dict[str, Any]) -> None:
    path = _job_file(planning_dir, job["job_id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(job, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def start_export_job(
    planning_dir: Path,
    *,
    clips: list[dict[str, Any]],
    board_name: str = "storyboard",
    audio_asset_id: str | None = None,
    project_folder: Path | None = None,
    audio_layers: list[dict[str, Any]] | None = None,
    visual_layers: list[dict[str, Any]] | None = None,
    workspace_id: int | None = None,
    width: int = 1280,
    height: int = 720,
    fps: int = 24,
) -> dict[str, Any]:
    job_id = uuid.uuid4().hex[:12]
    cancel_ev = threading.Event()
    job = {
        "job_id": job_id,
        "status": "running",
        "percent": 0,
        "message": "Queued MP4 export",
        "filename": "",
        "download_url": "",
        "error": "",
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    with _JOBS_LOCK:
        _EXPORT_JOBS[job_id] = dict(job)
        _EXPORT_CANCEL[job_id] = cancel_ev
        _persist_job(planning_dir, job)

    def _on_progress(pct: int, msg: str) -> None:
        with _JOBS_LOCK:
            cur = _EXPORT_JOBS.get(job_id)
            if not cur or cur["status"] != "running":
                return
            cur["percent"] = pct
            cur["message"] = msg
            _persist_job(planning_dir, cur)

    def _worker() -> None:
        try:
            res = export_storyboard_mp4(
                planning_dir,
                clips=list(clips or []),
                board_name=board_name,
                audio_asset_id=audio_asset_id,
                project_folder=project_folder,
                audio_layers=list(audio_layers or []),
                visual_layers=list(visual_layers or []),
                width=width,
                height=height,
                fps=fps,
                progress_cb=_on_progress,
                cancel_event=cancel_ev,
            )
            with _JOBS_LOCK:
                cur = _EXPORT_JOBS.get(job_id, dict(job))
                if cancel_ev.is_set():
                    cur["status"] = "cancelled"
                    cur["message"] = "Export cancelled"
                else:
                    cur["status"] = "completed"
                    cur["percent"] = 100
                    cur["message"] = "Export ready"
                    cur["filename"] = res["filename"]
                    cur["duration_s"] = res.get("duration_s")
                    cur["download_url"] = (
                        f"/api/workflows/studio/plan-workspaces/{workspace_id}/exports/{res['filename']}"
                        if workspace_id is not None else ""
                    )
                _EXPORT_JOBS[job_id] = cur
                _persist_job(planning_dir, cur)
        except Exception as exc:
            with _JOBS_LOCK:
                cur = _EXPORT_JOBS.get(job_id, dict(job))
                if cancel_ev.is_set() or "cancelled" in str(exc).lower():
                    cur["status"] = "cancelled"
                    cur["message"] = "Export cancelled"
                else:
                    cur["status"] = "failed"
                    cur["error"] = str(exc)
                    cur["message"] = "Export failed"
                _EXPORT_JOBS[job_id] = cur
                _persist_job(planning_dir, cur)

    threading.Thread(target=_worker, daemon=True, name=f"cutroom-export-{job_id}").start()
    return dict(job)


def get_export_job(planning_dir: Path, job_id: str) -> dict[str, Any]:
    with _JOBS_LOCK:
        if job_id in _EXPORT_JOBS:
            return dict(_EXPORT_JOBS[job_id])
    path = _job_file(planning_dir, job_id)
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    raise LookupError("Export job not found.")


def cancel_export_job(planning_dir: Path, job_id: str) -> dict[str, Any]:
    with _JOBS_LOCK:
        ev = _EXPORT_CANCEL.get(job_id)
        if ev:
            ev.set()
        cur = _EXPORT_JOBS.get(job_id)
        if not cur:
            path = _job_file(planning_dir, job_id)
            if path.is_file():
                cur = json.loads(path.read_text(encoding="utf-8"))
        if not cur:
            raise LookupError("Export job not found.")
        cur["status"] = "cancelled"
        cur["message"] = "Cancelling export..."
        _EXPORT_JOBS[job_id] = cur
        _persist_job(planning_dir, cur)
        return dict(cur)


def resolve_export_file(planning_dir: Path, filename: str) -> Path:
    if not SAFE_EXPORT_NAME.match(str(filename or "")):
        raise ValueError("Invalid export filename.")
    target = (planning_dir / "exports" / filename).resolve()
    exports_root = (planning_dir / "exports").resolve()
    if exports_root not in target.parents or not target.is_file():
        raise LookupError("Export file not found.")
    return target
