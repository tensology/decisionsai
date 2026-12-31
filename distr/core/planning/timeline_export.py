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

SAFE_EXPORT_NAME = re.compile(r"^[A-Za-z0-9._-]{1,120}\.(?:mp4|vtt)$")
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


def _is_allowed_export_url(url: str, project_folder: Path | None) -> bool:
    """Allow only data:, blob:, about:, and file:// URLs strictly inside `project_folder/media/`."""
    u = str(url or "").strip()
    low = u.lower()
    if low.startswith(("data:", "blob:", "about:")):
        return True
    if low.startswith("file://") and project_folder is not None:
        from urllib.parse import unquote, urlparse

        parsed = urlparse(u)
        try:
            target = Path(unquote(parsed.path)).resolve()
            media_root = (Path(project_folder).resolve() / "media").resolve()
            return target == media_root or media_root in target.parents
        except Exception:
            return False
    return False


def _install_export_page_isolation(page: Any, project_folder: Path | None) -> None:
    """Block external network, localhost SSRF, and out-of-workspace file:// loads in headless export."""
    def _handler(route: Any) -> None:
        if _is_allowed_export_url(route.request.url, project_folder):
            route.continue_()
        else:
            route.abort("blockedbyclient")

    try:
        page.route("**/*", _handler)
    except Exception:
        pass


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

    anim_fps = fps if kind == "hyperframe" else min(fps, 24)
    n_frames = max(2, int(math.ceil(dur * anim_fps - 1e-7))) if (animated and ffmpeg) else 1
    anim_meta = _overlay_anim_meta(layer, start=start, end=end, width=width)
    opacity_val = max(0.05, min(1.0, float(layer.get("opacity") if layer.get("opacity") is not None else 1.0)))

    def _capture() -> dict[str, Any] | None:
        frame_dir = tmp_dir / f"browser_ov_{idx:04d}"
        frame_dir.mkdir(parents=True, exist_ok=True)
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            cw_val = layer.get("canvas_width")
            ch_val = layer.get("canvas_height")
            if kind == "hyperframe" and (not cw_val or not ch_val):
                try:
                    from distr.core.planning.tutorial_import import list_hyperframe_compositions
                    slug_k = str(layer.get("composition_slug") or layer.get("slug") or "").strip()
                    if project_folder is not None and slug_k:
                        hfs = list_hyperframe_compositions(Path(project_folder) / "media")
                        meta = next((h for h in hfs if h.get("slug") == slug_k), None)
                        if meta:
                            cw_val = cw_val or meta.get("width")
                            ch_val = ch_val or meta.get("height")
                except Exception:
                    pass
            cw = max(1, min(4096, int(cw_val or (1280 if kind == "hyperframe" else ow))))
            ch = max(1, min(4096, int(ch_val or (800 if kind == "hyperframe" else oh))))
            context = browser.new_context(viewport={"width": cw, "height": ch}, device_scale_factor=1)
            page = context.new_page()
            _install_export_page_isolation(page, project_folder)
            try:
                if url_to_load:
                    page.goto(url_to_load, wait_until="domcontentloaded")
                    page.add_style_tag(content="html,body{background:transparent !important;color-scheme:dark light !important;}")
                else:
                    page.set_content(html_doc, wait_until="domcontentloaded")
                if layer.get("steps"):
                    page.evaluate("steps => window.setCutroomSteps?.(steps)", layer["steps"])
                page.evaluate("document.fonts.ready")
                # A stepped composition may explicitly declare every change time.
                # Other timelines are evaluated on each output frame.
                samples = page.evaluate("window.__cutroomSamples || null") if kind == "hyperframe" else None
                changes = None
                if isinstance(samples, list) and samples:
                    changes = {math.ceil((float(t) - in_offset) * anim_fps - 1e-6) for t in samples}
                last_frame = None
                if n_frames == 1:
                    out_png = tmp_dir / f"ov_browser_{idx:04d}.png"
                    page.screenshot(path=str(out_png), omit_background=True)
                    return {"path": out_png, "start": start, "end": end, "x": ox, "y": oy, "animated": False, "opacity": opacity_val, **anim_meta}
                for f_idx in range(n_frames):
                    if cancel_event and cancel_event.is_set():
                        raise RuntimeError("Export cancelled.")
                    frame = frame_dir / f"frame_{f_idx:05d}.png"
                    if changes is not None and last_frame and f_idx not in changes:
                        os.link(last_frame, frame)
                        continue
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
                    page.screenshot(path=str(frame), omit_background=True)
                    last_frame = frame
            finally:
                context.close()
                browser.close()
        out_mov = tmp_dir / f"ov_browser_{idx:04d}.mov"
        subprocess.run(
            [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-framerate", str(anim_fps),
                "-i", str(frame_dir / "frame_%05d.png"),
                "-vf", f"scale={ow}:{oh}", "-c:v", "png", "-pix_fmt", "rgba",
                str(out_mov),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=120,
        )
        return {"path": out_mov, "start": start, "end": end, "x": ox, "y": oy, "animated": True, "opacity": opacity_val, **anim_meta}

    try:
        return _run_outside_event_loop(_capture)
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(f"Could not render {kind} layer {idx}: {exc}") from exc


def _overlay_anim_meta(layer: dict[str, Any], *, start: float, end: float, width: int) -> dict[str, Any]:
    enter_anim = str(layer.get("animation") or "fade").strip()
    exit_raw = str(layer.get("exit_animation") or "auto").strip()
    exit_anim = ("none" if enter_anim == "none" else "fade") if exit_raw == "auto" else exit_raw
    dur = max(0.05, end - start)
    in_s = min(max(0.05, float(layer.get("anim_in_s") or 0.45)), dur * 0.45)
    out_s = min(max(0.05, float(layer.get("anim_out_s") or 0.35)), dur * 0.40)
    return {
        "enter_anim": enter_anim,
        "exit_anim": exit_anim,
        "in_s": round(in_s, 3),
        "out_s": round(out_s, 3),
        "scale_factor": max(0.2, width / 1280.0),
    }


def _rasterize_browser_elements(
    tmp_dir: Path,
    specs: list[dict[str, Any]],
    *,
    width: int,
    height: int,
    cancel_event: threading.Event | None = None,
) -> list[dict[str, Any]]:
    """Render structured `card` and `text` elements in one shared headless Chromium session."""
    if not specs:
        return []
    from playwright.sync_api import sync_playwright
    from distr.core.planning.cutroom_elements import build_element_doc

    def _run() -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(
                viewport={"width": max(1280, width + 160), "height": max(800, height + 160)},
                device_scale_factor=1,
            )
            page = context.new_page()
            try:
                page.evaluate("document.fonts.ready")
                for spec in specs:
                    if cancel_event and cancel_event.is_set():
                        raise RuntimeError("Export cancelled.")
                    layer = spec["layer"]
                    idx = spec["idx"]
                    kind = spec["kind"]
                    doc, _ew = build_element_doc(layer, width=width, default_w=24.0 if kind == "card" else 84.0)
                    page.set_content(doc, wait_until="domcontentloaded")
                    el_pad = page.locator("#elpad")
                    box = el_pad.bounding_box() or {"width": 120, "height": 80}
                    pw = max(2, float(box["width"]))
                    ph = max(2, float(box["height"]))
                    out_png = tmp_dir / f"ov_el_{idx:04d}.png"
                    el_pad.screenshot(path=str(out_png), omit_background=True)

                    box_anchor = layer.get("width_pct") is None and (layer.get("w") is not None or layer.get("h") is not None)
                    x_val = float(layer.get("x") if layer.get("x") is not None else (4.0 if box_anchor else 50.0))
                    y_val = float(layer.get("y") if layer.get("y") is not None else (6.0 if box_anchor else (14.0 if kind == "text" else 50.0)))
                    if box_anchor:
                        ox = int(round(width * x_val / 100.0 - 28.0))
                        oy = int(round(height * y_val / 100.0 - 28.0))
                    else:
                        ox = int(round(width * x_val / 100.0 - pw / 2.0))
                        oy = int(round(height * y_val / 100.0 - ph / 2.0))

                    results.append({
                        "path": out_png,
                        "start": spec["start"],
                        "end": spec["end"],
                        "x": ox,
                        "y": oy,
                        **_overlay_anim_meta(layer, start=spec["start"], end=spec["end"], width=width),
                    })
            finally:
                context.close()
                browser.close()
        return results

    return _run_outside_event_loop(_run)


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

    overlays: list[dict[str, Any]] = []
    browser_el_queue: list[tuple[int, dict[str, Any]]] = []
    idx = 0
    ordered_layers = [
        layer for _, layer in sorted(
            enumerate(visual_layers),
            key=lambda pair: (
                int(pair[1].get("z_index", 0)) if isinstance(pair[1], dict) else 0,
                pair[0],
            ),
        )
    ]
    for layer in ordered_layers:
        if cancel_event and cancel_event.is_set():
            raise RuntimeError("Export cancelled.")
        if not isinstance(layer, dict) or layer.get("hidden"):
            continue
        kind = str(layer.get("kind") or "text").strip().lower()
        start = max(0.0, float(layer.get("start") or 0.0))
        dur = max(0.2, float(layer.get("duration") or 3.0))
        end = start + dur

        if kind == "blender_3d":
            from distr.core.planning.blender_3d_layer import render_blender_3d_layer

            src_ov = _safe_media_path(project_folder, layer.get("export_media_path")) or _safe_media_path(
                project_folder, layer.get("media_path")
            )
            if src_ov is None:
                if project_folder is None:
                    raise ValueError(f"Blender 3D layer '{layer.get('name') or layer.get('id')}' cannot render without a project folder.")
                rendered_3d = render_blender_3d_layer(project_folder, layer, force=False)
                src_ov = _safe_media_path(project_folder, rendered_3d.get("export_media_path") or rendered_3d.get("media_path"))
            if src_ov is None or not src_ov.is_file():
                raise ValueError(f"Blender 3D layer '{layer.get('name') or layer.get('id')}' is missing rendered media.")
            idx += 1
            ox, oy, ow, oh = _compute_layer_box(layer, width=width, height=height, default_w=38.0)
            box_anchor = layer.get("width_pct") is None and (layer.get("w") is not None or layer.get("h") is not None)
            if box_anchor and layer.get("h") is not None:
                use_h = oh
            else:
                cw = float(layer.get("canvas_width") or 720.0)
                ch = float(layer.get("canvas_height") or 720.0)
                use_h = max(48, min(height, int(round(ow * ch / max(1.0, cw)))))
                use_h = use_h if use_h % 2 == 0 else use_h + 1
                if not box_anchor:
                    cy = height * max(0.0, min(100.0, float(layer.get("y") if layer.get("y") is not None else 50.0))) / 100.0
                    oy = max(0, min(height - use_h, int(round(cy - use_h / 2.0))))
            overlays.append({
                "path": src_ov,
                "start": start,
                "end": end,
                "x": ox,
                "y": oy,
                "animated": True,
                "in_offset": max(0.0, float(layer.get("in_offset") or 0.0)),
                "scale_w": ow,
                "scale_h": use_h,
                "opacity": max(0.05, min(1.0, float(layer.get("opacity") if layer.get("opacity") is not None else 1.0))),
                **_overlay_anim_meta(layer, start=start, end=end, width=width),
            })
            continue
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

            if kind == "hyperframe":
                raise ValueError(f"Missing or unsupported HyperFrame: {layer.get('name') or layer.get('slug')}")
        if kind == "captions":
            continue  # Sidecar only. Never composite subtitles into the program.
        if kind == "card":
            title = str(layer.get("title") or layer.get("text") or layer.get("name") or "").strip()
            if not title:
                continue
            idx += 1
            browser_el_queue.append((len(overlays), {"layer": layer, "idx": idx, "kind": "card", "start": start, "end": end}))
            overlays.append({})
        elif kind == "text":
            txt = str(layer.get("text") or layer.get("name") or "").strip()
            if not txt and str(layer.get("bg_style") or "") != "bar":
                continue
            idx += 1
            browser_el_queue.append((len(overlays), {"layer": layer, "idx": idx, "kind": "text", "start": start, "end": end}))
            overlays.append({})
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
                box_anchor = layer.get("width_pct") is None and (layer.get("w") is not None or layer.get("h") is not None)
                x_val = float(layer.get("x") if layer.get("x") is not None else (4.0 if box_anchor else 50.0))
                y_val = float(layer.get("y") if layer.get("y") is not None else (6.0 if box_anchor else 50.0))
                ow = max(16, int(round(width * max(3.0, min(100.0, float(layer.get("width_pct") or layer.get("w") or 24.0))) / 100.0)))
                resized = tmp_dir / f"ov_img_{idx:04d}.png"
                with Image.open(img_path) as im:
                    im = im.convert("RGBA")
                    oh = max(2, int(round(ow * im.height / max(1, im.width))))
                    im = im.resize((ow, oh), Image.Resampling.LANCZOS)
                    rot = float(layer.get("rotation") or 0.0)
                    if abs(rot) > 0.01:
                        im = im.rotate(-rot, resample=Image.Resampling.BICUBIC, expand=True)
                    op = max(0.05, min(1.0, float(layer.get("opacity") if layer.get("opacity") is not None else 1.0)))
                    if op < 0.999:
                        r, g, b, a = im.split()
                        a = a.point(lambda v: int(round(v * op)))
                        im = Image.merge("RGBA", (r, g, b, a))
                    im.save(resized, format="PNG")
                    if box_anchor:
                        ox = int(round(width * x_val / 100.0))
                        oy = int(round(height * y_val / 100.0))
                    else:
                        ox = int(round(width * x_val / 100.0 - im.width / 2.0))
                        oy = int(round(height * y_val / 100.0 - im.height / 2.0))
                overlays.append({
                    "path": resized, "start": start, "end": end, "x": ox, "y": oy,
                    **_overlay_anim_meta(layer, start=start, end=end, width=width),
                })
        elif kind == "video":
            vid_path = _safe_media_path(project_folder, layer.get("media_path") or layer.get("url"))
            if vid_path and vid_path.suffix.lower() in VIDEO_EXTS:
                idx += 1
                box_anchor = layer.get("width_pct") is None and (layer.get("w") is not None or layer.get("h") is not None)
                x_val = float(layer.get("x") if layer.get("x") is not None else (4.0 if box_anchor else 50.0))
                y_val = float(layer.get("y") if layer.get("y") is not None else (6.0 if box_anchor else 50.0))
                ow = max(16, int(round(width * max(3.0, min(100.0, float(layer.get("width_pct") or layer.get("w") or 38.0))) / 100.0)))
                ow = ow if ow % 2 == 0 else ow + 1
                info: dict[str, Any] = {}
                try:
                    from distr.core.planning.tutorial_import import probe_video_info

                    info = probe_video_info(vid_path) or {}
                except Exception:
                    info = {}
                if box_anchor and layer.get("h") is not None:
                    oh = max(16, int(round(height * max(8.0, min(100.0, float(layer["h"]))) / 100.0)))
                else:
                    oh = max(16, int(round(ow * float(info.get("height") or 720) / max(1.0, float(info.get("width") or 1280)))))
                oh = min(height, oh if oh % 2 == 0 else oh + 1)
                ow = min(width, ow)
                if box_anchor:
                    ox = max(0, min(width - ow, int(round(width * max(0.0, min(95.0, x_val)) / 100.0))))
                    oy = max(0, min(height - oh, int(round(height * max(0.0, min(95.0, y_val)) / 100.0))))
                else:
                    ox = max(0, min(width - ow, int(round(width * max(0.0, min(100.0, x_val)) / 100.0 - ow / 2.0))))
                    oy = max(0, min(height - oh, int(round(height * max(0.0, min(100.0, y_val)) / 100.0 - oh / 2.0))))
                overlays.append({
                    "path": vid_path, "start": start, "end": end, "x": ox, "y": oy,
                    "animated": True,
                    "in_offset": max(0.0, float(layer.get("source_start") or layer.get("in_offset") or 0.0)),
                    "scale_w": ow, "scale_h": oh,
                    "opacity": max(0.05, min(1.0, float(layer.get("opacity") if layer.get("opacity") is not None else 1.0))),
                    **_overlay_anim_meta(layer, start=start, end=end, width=width),
                })

    if browser_el_queue:
        try:
            rendered = _rasterize_browser_elements(
                tmp_dir,
                [spec for _, spec in browser_el_queue],
                width=width,
                height=height,
                cancel_event=cancel_event,
            )
            for (slot, _), ov in zip(browser_el_queue, rendered):
                overlays[slot] = ov
        except RuntimeError:
            raise
        except Exception:
            for slot, spec in browser_el_queue:
                layer = spec["layer"]
                txt = str(layer.get("title") or layer.get("text") or layer.get("name") or "").strip()
                if not txt:
                    overlays[slot] = {}
                    continue
                png_path = _render_box_overlay_png(
                    tmp_dir / f"ov_fb_{spec['idx']:04d}.png",
                    width=width,
                    height=height,
                    text=txt,
                    title=str(layer.get("subtitle") or "") if spec["kind"] == "card" else "",
                    x_pct=float(layer.get("x") if layer.get("x") is not None else 12.0),
                    y_pct=float(layer.get("y") if layer.get("y") is not None else 76.0),
                    w_pct=float(layer.get("width_pct") or layer.get("w") or (24.0 if spec["kind"] == "card" else 76.0)),
                    font_size=int(layer.get("font_size") or 28),
                    fg_hex=str(layer.get("color") or "#f8fafc"),
                    bg_hex=str(layer.get("bg_color") or "#10173af0"),
                    accent_hex=str(layer.get("accent_color") or "#f97316"),
                    is_widget=spec["kind"] == "card",
                )
                overlays[slot] = {"path": png_path, "start": spec["start"], "end": spec["end"], "x": 0, "y": 0}
    return [ov for ov in overlays if ov]


def _build_audio_mix(
    ffmpeg: str,
    *,
    tmp_dir: Path,
    audio_tracks: list[dict[str, Any]],
    total_duration: float,
    normalize_lufs: bool = False,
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
        dur = max(0.001, float(trk.get("duration") or total_duration))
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

    master_tail = ",loudnorm=I=-16:TP=-1.5:LRA=11" if normalize_lufs else ""
    if speech_labels and music_labels:
        # Sidechain-duck music stems gently under narration and recombine without clipping
        sp_in = speech_labels[0] if len(speech_labels) == 1 else "[spmix]"
        if len(speech_labels) > 1:
            filter_parts.append(f"{''.join(speech_labels)}amix=inputs={len(speech_labels)}:duration=longest:dropout_transition=0:normalize=0[spmix]")
        mu_in = music_labels[0] if len(music_labels) == 1 else "[mumix]"
        if len(music_labels) > 1:
            filter_parts.append(f"{''.join(music_labels)}amix=inputs={len(music_labels)}:duration=longest:dropout_transition=0:normalize=0[mumix]")
        filter_parts.append(f"{sp_in}asplit=2[sp_dry][sp_sc]")
        filter_parts.append(f"{mu_in}[sp_sc]sidechaincompress=threshold=0.025:ratio=4:attack=60:release=350[mu_duck]")
        filter_parts.append(f"[sp_dry][mu_duck]amix=inputs=2:duration=longest:dropout_transition=0:normalize=0{master_tail},alimiter=limit=0.95:latency=1:level=0,apad,atrim=duration={total_duration:.3f}[aout]")
    else:
        all_labels = speech_labels + music_labels
        joined = "".join(all_labels)
        filter_parts.append(f"{joined}amix=inputs={len(all_labels)}:duration=longest:dropout_transition=0:normalize=0{master_tail},alimiter=limit=0.95:latency=1:level=0,apad,atrim=duration={total_duration:.3f}[aout]")
    cmd += ["-filter_complex", ";".join(filter_parts), "-map", "[aout]", "-c:a", "pcm_s16le", str(out_wav)]
    subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=300)
    return out_wav if out_wav.is_file() else None


def write_caption_sidecar(path, project_folder, layers, duration):
    from distr.core.planning.tutorial_import import parse_vtt_cues

    def stamp(t):
        seconds, ms = divmod(round(t * 1000), 1000)
        minutes, seconds = divmod(seconds, 60)
        hours, minutes = divmod(minutes, 60)
        return f"{hours:02}:{minutes:02}:{seconds:02}.{ms:03}"

    cues = []
    for layer in layers:
        if layer.get("kind") != "captions" or layer.get("hidden"):
            continue
        src = _safe_media_path(project_folder, layer.get("media_path"))
        if not src:
            raise ValueError("Missing caption source")
        start = float(layer.get("start", 0))
        offset = start - float(layer.get("source_start") or 0)
        end = min(duration, start + float(layer.get("duration") or duration))
        for cue in parse_vtt_cues(src):
            a, b = max(start, cue["start_s"] + offset), min(end, cue["end_s"] + offset)
            if b > a:
                cues.append((a, b, cue["text"]))
    if not cues:
        return None
    path.write_text("WEBVTT\n\n" + "".join(
        f"{stamp(a)} --> {stamp(b)}\n{text}\n\n" for a, b, text in sorted(cues)
    ), encoding="utf-8")
    return path.name


def _build_camera_zoompan_filter(
    keyframes: list[dict[str, Any]] | None,
    *,
    width: int,
    height: int,
    fps: int,
) -> str | None:
    """Build a smooth per-frame FFmpeg zoompan filter for Screen-Studio-style camera push-in/pan/pull-out."""
    if not keyframes or not isinstance(keyframes, list):
        return None
    clean: list[tuple[float, float, float, float]] = []
    for kf in keyframes:
        if not isinstance(kf, dict):
            continue
        t = max(0.0, float(kf.get("t") or 0.0))
        z = max(1.0, min(3.0, float(kf.get("zoom") or 1.0)))
        x = max(0.0, min(100.0, float(kf.get("x") if kf.get("x") is not None else 50.0))) / 100.0
        y = max(0.0, min(100.0, float(kf.get("y") if kf.get("y") is not None else 50.0))) / 100.0
        clean.append((t, z, x, y))
    if not clean or all(abs(z - 1.0) < 1e-3 for _, z, _, _ in clean):
        return None
    clean.sort(key=lambda item: item[0])

    def _piecewise(idx_val: int) -> str:
        t_var = f"(on/{max(1, int(fps))})"
        # Build nested if(lt(t, t_k), ..., ...) with smoothstep p*p*(3-2*p)
        expr = f"{clean[-1][idx_val]:.4f}"
        for i in range(len(clean) - 2, -1, -1):
            t0, v0 = clean[i][0], clean[i][idx_val]
            t1, v1 = clean[i + 1][0], clean[i + 1][idx_val]
            dt = max(1e-3, t1 - t0)
            if abs(v1 - v0) < 1e-4:
                seg = f"{v0:.4f}"
            else:
                p = f"clip(({t_var}-{t0:.3f})/{dt:.3f},0,1)"
                seg = f"({v0:.4f}+({v1 - v0:.4f})*({p}*{p}*(3-2*{p})))"
            expr = f"if(lt({t_var},{t1:.3f}),{seg},{expr})"
        if clean[0][0] > 0.0:
            expr = f"if(lt({t_var},{clean[0][0]:.3f}),{clean[0][idx_val]:.4f},{expr})"
        return expr

    z_expr = _piecewise(1)
    fx_expr = _piecewise(2)
    fy_expr = _piecewise(3)
    x_expr = f"clip(iw*({fx_expr})-(iw/zoom)/2,0,iw-iw/zoom)"
    y_expr = f"clip(ih*({fy_expr})-(ih/zoom)/2,0,ih-ih/zoom)"
    return f"zoompan=z='{z_expr}':x='{x_expr}':y='{y_expr}':d=1:s={width}x{height}:fps={fps},setsar=1,format=yuv420p"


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
    burn_captions: bool = False,
    normalize_lufs: bool = False,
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
    filename = f"{_slug(board_name)[:80]}-{time.time_ns()}.mp4"
    out_path = exports_dir / filename

    resolved_audio = audio_path if (audio_path and audio_path.is_file()) else _resolve_audio_file(pdir, audio_asset_id)

    total_duration = 0.0
    collected_audio: list[dict[str, Any]] = []
    _report(5, "Preparing clips")
    with tempfile.TemporaryDirectory(prefix="decisions_tl_export_") as tmp:
        tmp_dir = Path(tmp)
        segment_paths: list[Path] = []
        segment_meta: list[tuple[Path, float, float, float]] = []
        base_vf = (
            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=#0b1120,setsar=1,format=yuv420p"
        )
        vf = f"{base_vf},tpad=stop_mode=clone:stop_duration=1"
        rendered_frames = 0
        for idx, clip in enumerate(clips):
            _report(5 + int(35 * (idx / max(1, len(clips)))), f"Processing clip {idx + 1} of {len(clips)}")
            dur = max(0.2, min(1800.0, float(clip.get("duration") or 2.0)))
            clip_start = total_duration
            rendered_end = round((total_duration + dur) * fps)
            total_duration += dur
            clip_frames = max(1, rendered_end - rendered_frames)
            dur = clip_frames / fps
            rendered_frames = rendered_end
            src_start = max(0.0, float(clip.get("source_start") or 0.0))
            vid = _safe_media_path(proj_root, clip.get("media_path"))
            if clip.get("media_path") and vid is None:
                raise ValueError(f"Missing media for clip {idx + 1}")
            seg = tmp_dir / f"seg_{idx:03d}.mp4"
            if vid is not None and vid.suffix.lower() in VIDEO_EXTS:
                vid_info: dict[str, Any] = {}
                try:
                    vid_info = probe_video_info(vid) or {}
                except Exception:
                    vid_info = {}
                src_dur = float(vid_info.get("duration_s") or vid_info.get("duration") or 0.0)
                avail = max(0.0, src_dur - src_start) if src_dur > 0 else 0.0
                pad_s = max(1.0, (dur - avail) + 0.5) if avail > 0 else max(1.0, dur + 0.5)
                seg_vf = f"{base_vf},tpad=stop_mode=clone:stop_duration={pad_s:.3f}"
                cam_zp = _build_camera_zoompan_filter(clip.get("camera_keyframes"), width=width, height=height, fps=fps)
                if cam_zp:
                    seg_vf = f"{seg_vf},fps={fps},{cam_zp}"
                cmd = [
                    ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-ss", f"{src_start:.3f}", "-i", str(vid),
                    "-frames:v", str(clip_frames),
                    "-an", "-r", str(fps), "-vf", seg_vf,
                    "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                    str(seg),
                ]
                if not clip.get("muted"):
                    try:
                        if vid_info.get("has_audio"):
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
                        "-loop", "1", "-framerate", str(fps), "-i", str(img),
                        "-frames:v", str(clip_frames),
                        "-an", "-r", str(fps), "-vf", vf,
                        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                        str(seg),
                    ]
                else:
                    cmd = [
                        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "lavfi", "-i", f"color=c=#0b1120:s={width}x{height}:r={fps}",
                        "-frames:v", str(clip_frames),
                        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                        str(seg),
                    ]
            subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=300)
            segment_paths.append(seg)
            segment_meta.append((seg, clip_start, clip_start + dur, dur))

        _report(45, "Rendering overlays")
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
        if overlays:
            for seg_idx, (seg_path, seg_start, seg_end, seg_dur) in enumerate(segment_meta):
                seg_ovs = [
                    ov for ov in overlays
                    if float(ov["end"]) > seg_start + 1e-4 and float(ov["start"]) < seg_end - 1e-4
                ]
                if not seg_ovs:
                    continue
                cur_seg = seg_path
                for b_start in range(0, len(seg_ovs), 16):
                    _report(
                        55 + int(28 * ((seg_idx + (b_start / max(1, len(seg_ovs)))) / max(1, len(segment_meta)))),
                        f"Compositing segment {seg_idx + 1}/{len(segment_meta)}",
                    )
                    chunk = seg_ovs[b_start : b_start + 16]
                    nxt_seg = tmp_dir / f"seg_{seg_idx:03d}_ov_{b_start}.mp4"
                    ov_cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", str(cur_seg)]
                    f_parts = []
                    prev_lbl = "[0:v]"
                    for j, ov in enumerate(chunk, start=1):
                        loc_st = float(ov["start"]) - seg_start
                        loc_en = float(ov["end"]) - seg_start
                        vis_st = max(0.0, loc_st)
                        vis_en = min(seg_dur, loc_en)
                        if ov.get("animated"):
                            in_off = max(0.0, float(ov.get("in_offset") or 0.0))
                            if in_off > 0.001:
                                ov_cmd += ["-ss", f"{in_off:.3f}"]
                            ov_cmd += ["-itsoffset", f"{loc_st:.3f}", "-i", str(ov["path"])]
                            ov_src = f"[{j}:v]"
                            pre_filters: list[str] = []
                            if ov.get("scale_w"):
                                pre_filters.append(f"format=rgba,scale={int(ov['scale_w'])}:{int(ov.get('scale_h') or -2)}")
                            else:
                                pre_filters.append("format=rgba")
                            op = float(ov.get("opacity") if ov.get("opacity") is not None else 1.0)
                            if op < 0.999:
                                pre_filters.append(f"colorchannelmixer=aa={op:.3f}")
                            enter_anim = ov.get("enter_anim") or "none"
                            exit_anim = ov.get("exit_anim") or "none"
                            in_s = max(0.05, float(ov.get("in_s") or 0.45))
                            out_s = max(0.05, float(ov.get("out_s") or 0.35))
                            if enter_anim != "none" and loc_st >= -in_s + 0.02:
                                pre_filters.append(f"fade=t=in:st={max(0.0, loc_st):.3f}:d={in_s:.3f}:alpha=1")
                            if exit_anim != "none" and loc_en <= seg_dur + out_s - 0.02:
                                pre_filters.append(f"fade=t=out:st={max(0.0, loc_en - out_s):.3f}:d={out_s:.3f}:alpha=1")
                            if pre_filters:
                                lbl_in = f"[ovin_{j}]"
                                f_parts.append(f"[{j}:v]{','.join(pre_filters)}{lbl_in}")
                                ov_src = lbl_in
                            expr = f"overlay={int(ov['x'])}:{int(ov['y'])}:format=rgb:eof_action=pass:enable='gte(t,{vis_st:.3f})*lt(t,{vis_en:.3f})'"
                        else:
                            # Omit -t on looped PNG inputs and use shortest=1 so FFmpeg framesync never deadlocks on staggered EOF.
                            ov_cmd += ["-loop", "1", "-framerate", str(fps), "-i", str(ov["path"])]
                            enter_anim = ov.get("enter_anim") or "none"
                            exit_anim = ov.get("exit_anim") or "none"
                            in_s = max(0.05, float(ov.get("in_s") or 0.45))
                            out_s = max(0.05, float(ov.get("out_s") or 0.35))
                            sf = float(ov.get("scale_factor") or 1.0)
                            ov_src = f"[{j}:v]"
                            pre_filters = []
                            if enter_anim != "none" and loc_st >= -in_s + 0.02:
                                pre_filters.append(f"fade=t=in:st={max(0.0, loc_st):.3f}:d={in_s:.3f}:alpha=1")
                            if exit_anim != "none" and loc_en <= seg_dur + out_s - 0.02:
                                pre_filters.append(f"fade=t=out:st={max(0.0, loc_en - out_s):.3f}:d={out_s:.3f}:alpha=1")
                            if pre_filters:
                                lbl_in = f"[ovin_{j}]"
                                f_parts.append(f"[{j}:v]format=rgba,{','.join(pre_filters)}{lbl_in}")
                                ov_src = lbl_in
                            ox_i = int(ov["x"])
                            oy_i = int(ov["y"])
                            in_ease = f"pow(min(1,max(0,1-(t-{loc_st:.3f})/{in_s:.3f})),3)"
                            out_ease = f"pow(min(1,max(0,1-({loc_en:.3f}-t)/{out_s:.3f})),3)"
                            x_terms = [str(ox_i)]
                            y_terms = [str(oy_i)]
                            if enter_anim == "slide-left":
                                x_terms.append(f"-{round(44 * sf)}*{in_ease}")
                            elif enter_anim == "slide-right":
                                x_terms.append(f"+{round(44 * sf)}*{in_ease}")
                            elif enter_anim == "slide-up":
                                y_terms.append(f"+{round(28 * sf)}*{in_ease}")
                            elif enter_anim == "slide-down":
                                y_terms.append(f"-{round(28 * sf)}*{in_ease}")
                            if exit_anim == "slide-left":
                                x_terms.append(f"-{round(36 * sf)}*{out_ease}")
                            elif exit_anim == "slide-right":
                                x_terms.append(f"+{round(36 * sf)}*{out_ease}")
                            elif exit_anim == "slide-up":
                                y_terms.append(f"-{round(22 * sf)}*{out_ease}")
                            elif exit_anim == "slide-down":
                                y_terms.append(f"+{round(22 * sf)}*{out_ease}")
                            x_expr = f"'{''.join(x_terms)}'" if len(x_terms) > 1 else x_terms[0]
                            y_expr = f"'{''.join(y_terms)}'" if len(y_terms) > 1 else y_terms[0]
                            expr = f"overlay=x={x_expr}:y={y_expr}:shortest=1:enable='gte(t,{vis_st:.3f})*lt(t,{vis_en:.3f})'"
                        is_last = j == len(chunk)
                        out_lbl = f"[v{j}]" if not is_last else "[vout]"
                        post_fmt = ",format=yuv420p" if is_last and any(o.get("animated") for o in chunk) else ""
                        f_parts.append(f"{prev_lbl}{ov_src}{expr}{post_fmt}{out_lbl}")
                        prev_lbl = out_lbl
                    ov_cmd += [
                        "-filter_complex", ";".join(f_parts),
                        "-map", "[vout]", "-r", str(fps),
                        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                        str(nxt_seg),
                    ]
                    subprocess.run(ov_cmd, check=True, capture_output=True, text=True, timeout=300)
                    cur_seg = nxt_seg
                segment_paths[seg_idx] = cur_seg

        _report(85, "Concatenating video segments")
        concat_file = tmp_dir / "concat.txt"
        concat_file.write_text(
            "\n".join(f"file '{str(p).replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}'" for p in segment_paths) + "\n",
            encoding="utf-8",
        )
        current_video = tmp_dir / "base.mp4"
        subprocess.run(
            [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(concat_file), "-c", "copy", str(current_video)],
            check=True, capture_output=True, text=True, timeout=300,
        )

        _report(88, "Mixing audio tracks")
        if resolved_audio is not None:
            collected_audio.append({"path": resolved_audio, "start": 0.0, "source_start": 0.0, "duration": total_duration, "volume": 1.0, "muted": False, "is_music": False})
        for al in audio_layers or []:
            if not isinstance(al, dict):
                continue
            apath = _safe_media_path(proj_root, al.get("media_path"))
            if not apath and al.get("path") and Path(str(al["path"])).is_file():
                apath = Path(str(al["path"]))
            if not apath and al.get("media_path") and not al.get("muted"):
                raise ValueError("Missing timeline audio")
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

        mixed_wav = _build_audio_mix(
            ffmpeg,
            tmp_dir=tmp_dir,
            audio_tracks=collected_audio,
            total_duration=total_duration,
            normalize_lufs=bool(normalize_lufs),
        )
        captions_vtt_path = out_path.with_suffix(".vtt")
        captions = write_caption_sidecar(captions_vtt_path, proj_root, visual_layers or [], total_duration)
        _report(95, "Finalizing MP4")
        video_to_mux = current_video
        if burn_captions and captions and captions_vtt_path.is_file():
            burned_vid = tmp_dir / "burned.mp4"
            vtt_esc = str(captions_vtt_path).replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")
            subprocess.run(
                [
                    ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(current_video),
                    "-vf", f"subtitles='{vtt_esc}':force_style='FontName=Quicksand,FontSize=20,PrimaryColour=&H00F8FAFC,OutlineColour=&H800D1642,BorderStyle=3,Outline=1,MarginV=28'",
                    "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                    str(burned_vid),
                ],
                check=True, capture_output=True, text=True, timeout=300,
            )
            video_to_mux = burned_vid
        if mixed_wav is not None:
            final_cmd = [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(video_to_mux), "-i", str(mixed_wav),
                "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-shortest",
                "-movflags", "+faststart", str(out_path),
            ]
        else:
            final_cmd = [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(video_to_mux), "-c:v", "copy", "-movflags", "+faststart", str(out_path),
            ]
        subprocess.run(final_cmd, check=True, capture_output=True, text=True, timeout=300)

    _report(100, "Export complete")
    return {
        "ok": True,
        "filename": filename,
        "captions": captions,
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
    burn_captions: bool = False,
    normalize_lufs: bool = False,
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
        if len(_EXPORT_JOBS) > 64:
            finished_ids = [jid for jid, j in _EXPORT_JOBS.items() if j.get("status") != "running"]
            for old_id in finished_ids[:32]:
                _EXPORT_JOBS.pop(old_id, None)
                _EXPORT_CANCEL.pop(old_id, None)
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
                burn_captions=burn_captions,
                normalize_lufs=normalize_lufs,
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
                    if res.get("captions") and workspace_id is not None:
                        cur["captions_url"] = f"/api/workflows/studio/plan-workspaces/{workspace_id}/exports/{res['captions']}"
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
