"""Tutorial video project importer, VTT cue parser, and HyperFrames composition scaffolder."""

from __future__ import annotations

import hashlib
import html
import json
import re
import shutil
import subprocess
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from distr.core.db import get_session
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
from distr.core.db.projects import Project
from distr.core.db.workflow import PlanItem, PlanItemRevision, PlanWorkspace
from distr.core.planning.files import atomic_write, content_hash, write_item_file
from distr.core.planning.frame_regen import _write_thumb

_VTT_TIME_RE = re.compile(r"^\s*(?:(\d{1,2}):)?(\d{1,2}):(\d{2})[.,](\d{1,3})\s*$")
_CHAPTER_MP4_RE = re.compile(r"^(\d{2})-(.+)\.mp4$", re.IGNORECASE)


def _slug(value: str, fallback: str = "item") -> str:
    clean = re.sub(r"[^a-z0-9]+", "-", str(value or "").strip().lower()).strip("-")
    return (clean or fallback)[:64]


def _pretty_chapter_title(stem: str) -> str:
    clean = re.sub(r"^\d{2}-", "", stem).replace("-", " ").replace("_", " ").strip()
    acronyms = {"ai": "AI", "tts": "TTS", "ui": "UI", "ocr": "OCR", "apa": "APA", "pms": "PMS", "hr": "HR", "api": "API"}
    words = [acronyms.get(w.lower(), w.capitalize()) for w in clean.split() if w]
    return " ".join(words) or "Chapter"


def _parse_vtt_seconds(raw: str) -> float | None:
    m = _VTT_TIME_RE.match(str(raw or ""))
    if not m:
        return None
    hours = int(m.group(1) or 0)
    mins = int(m.group(2))
    secs = int(m.group(3))
    ms = int(m.group(4).ljust(3, "0")[:3])
    return round(hours * 3600 + mins * 60 + secs + ms / 1000.0, 3)


def parse_vtt_cues(vtt_path: Path) -> list[dict[str, Any]]:
    """Parse WebVTT cues into [{start_s, end_s, text}, ...]."""
    if not vtt_path or not Path(vtt_path).is_file():
        return []
    text = Path(vtt_path).read_text(encoding="utf-8", errors="replace").lstrip("\ufeff")
    blocks = re.split(r"\r?\n\r?\n+", text)
    cues: list[dict[str, Any]] = []
    for block in blocks:
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if not lines:
            continue
        arrow_idx = next((i for i, ln in enumerate(lines) if "-->" in ln), -1)
        if arrow_idx < 0:
            continue
        parts = lines[arrow_idx].split("-->", 1)
        start_s = _parse_vtt_seconds(parts[0].strip().split()[0])
        end_s = _parse_vtt_seconds(parts[1].strip().split()[0])
        if start_s is None or end_s is None or end_s <= start_s:
            continue
        body = " ".join(lines[arrow_idx + 1 :])
        body = html.unescape(re.sub(r"<[^>]+>", "", body)).strip()
        if body:
            cues.append({"start_s": start_s, "end_s": end_s, "text": body})
    return cues


def probe_video_info(mp4_path: Path) -> dict[str, Any]:
    """Return video duration, dimensions, fps, and audio presence via ffprobe."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe or not Path(mp4_path).is_file():
        return {"duration_s": 5.0, "width": 1280, "height": 720, "fps": 25.0, "has_audio": False}
    res = subprocess.run(
        [ffprobe, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(mp4_path)],
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    )
    info = json.loads(res.stdout or "{}")
    streams = info.get("streams") or []
    vstream = next((s for s in streams if s.get("codec_type") == "video"), {})
    has_audio = any(s.get("codec_type") == "audio" for s in streams)
    dur_raw = vstream.get("duration") or (info.get("format") or {}).get("duration") or 5.0
    try:
        duration_s = round(max(0.5, float(dur_raw)), 2)
    except (TypeError, ValueError):
        duration_s = 5.0
    fps = 25.0
    rfr = str(vstream.get("r_frame_rate") or "25/1")
    if "/" in rfr:
        try:
            num, den = [float(x) for x in rfr.split("/", 1)]
            if den > 0:
                fps = round(num / den, 3)
        except (TypeError, ValueError):
            pass
    return {
        "duration_s": duration_s,
        "width": int(vstream.get("width") or 1280),
        "height": int(vstream.get("height") or 720),
        "fps": fps,
        "has_audio": bool(has_audio),
    }


def extract_video_thumbnail(mp4_path: Path, out_png: Path, thumb_jpg: Path, at_s: float = 1.5) -> bool:
    """Extract one poster frame PNG and companion thumb JPG from a video."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not Path(mp4_path).is_file():
        return False
    out_png.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-ss", f"{max(0.0, float(at_s)):.3f}", "-i", str(mp4_path),
        "-frames:v", "1", "-q:v", "2", str(out_png),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if res.returncode != 0 or not out_png.is_file():
        return False
    _write_thumb(out_png, thumb_jpg)
    return True


def detect_leading_blank_seconds(mp4_path: Path, *, max_scan_s: float = 1.6, step_s: float = 0.25) -> float:
    """Detect solid white/black fade-in at the head of an MP4 and return trim-in seconds (0.0 if none)."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not Path(mp4_path).is_file():
        return 0.0
    try:
        from PIL import Image, ImageStat
    except Exception:
        return 0.0

    def _is_blank(img_path: Path) -> bool:
        with Image.open(img_path) as im:
            stat = ImageStat.Stat(im.convert("L"))
            mean = float(stat.mean[0])
            std = float(stat.stddev[0])
            return std < 6.0 and (mean > 246.0 or mean < 8.0)

    with tempfile.TemporaryDirectory(prefix="decisions_blank_") as tmp:
        tdir = Path(tmp)
        f0 = tdir / "f0.png"
        subprocess.run(
            [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-ss", "0.000", "-i", str(mp4_path), "-frames:v", "1", str(f0)],
            capture_output=True, text=True, timeout=15,
        )
        if not f0.is_file() or not _is_blank(f0):
            return 0.0
        t = round(step_s, 3)
        while t <= max_scan_s + 1e-6:
            fp = tdir / f"f_{t:.3f}.png"
            subprocess.run(
                [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{t:.3f}", "-i", str(mp4_path), "-frames:v", "1", str(fp)],
                capture_output=True, text=True, timeout=15,
            )
            if fp.is_file() and not _is_blank(fp):
                return round(t, 2)
            t = round(t + step_s, 3)
    return 0.0


def scaffold_hyperframe_composition(
    dest_dir: Path,
    *,
    title: str,
    subtitle: str = "",
    badge: str = "HyperFrame",
    accent_color: str = "#f97316",
    font_family: str = "Quicksand, Inter, system-ui, sans-serif",
    bg_color: str = "transparent",
    duration_s: float = 4.0,
) -> dict[str, Any]:
    """Create a deterministic HyperFrames HTML composition seekable by Cutroom."""
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    dur = round(max(0.5, min(60.0, float(duration_s or 4.0))), 2)
    safe_title = html.escape(str(title or "Chapter title").strip()[:90])
    safe_subtitle = html.escape(str(subtitle or "").strip()[:140])
    safe_badge = html.escape(str(badge or "HyperFrame").strip()[:48])
    safe_font = html.escape(str(font_family or "Quicksand, Inter, system-ui, sans-serif").strip()[:120])
    safe_accent = str(accent_color or "#f97316").strip()
    if not re.fullmatch(r"#[0-9a-fA-F]{3,8}", safe_accent):
        safe_accent = "#f97316"
    safe_bg = "transparent" if str(bg_color or "").strip().lower() in ("", "transparent", "none") else "#070b18"

    doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="color-scheme" content="dark light" />
  <meta name="viewport" content="width=1920, initial-scale=1" />
  <title>{safe_title}</title>
  <style>
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    html, body {{ width: 100%; height: 100%; overflow: hidden; background: {safe_bg}; color-scheme: dark light; font-family: {safe_font}; }}
    #root {{
      position: relative; width: 100%; height: 100%;
      display: flex; align-items: flex-end; justify-content: flex-start;
      padding: 5.5% 5%;
    }}
    .hf-card {{
      display: grid; gap: 6px; max-width: 68%;
      padding: 18px 24px; border-radius: 14px;
      background: rgba(11, 17, 36, 0.88);
      border: 1.5px solid {safe_accent};
      box-shadow: 0 18px 42px rgba(2, 6, 23, 0.55);
      color: #f8fafc;
      will-change: transform, opacity;
    }}
    .hf-badge {{
      display: inline-flex; align-items: center; gap: 8px;
      font-size: 15px; font-weight: 700; letter-spacing: 0.08em; text-transform: uppercase;
      color: {safe_accent};
    }}
    .hf-title {{ font-size: clamp(22px, 2.5vw, 38px); font-weight: 700; line-height: 1.15; }}
    .hf-sub {{ font-size: clamp(14px, 1.35vw, 20px); color: rgba(248, 250, 252, 0.82); line-height: 1.35; }}
    .hf-bar {{ height: 4px; width: 100%; border-radius: 999px; background: rgba(255,255,255,0.12); overflow: hidden; margin-top: 4px; }}
    .hf-bar-fill {{ height: 100%; width: 0%; background: {safe_accent}; }}
  </style>
</head>
<body data-composition-id="main" data-duration="{dur:.2f}">
  <div id="root">
    <div id="chapter-card" class="clip" data-start="0" data-duration="{dur:.2f}">
      <div class="hf-card" id="hf-card-inner">
        <div class="hf-badge">{safe_badge}</div>
        <div class="hf-title" data-var-text="title">{safe_title}</div>
        {f'<div class="hf-sub" data-var-text="subtitle">{safe_subtitle}</div>' if safe_subtitle else ''}
        <div class="hf-bar"><div class="hf-bar-fill" id="hf-bar-fill"></div></div>
      </div>
    </div>
  </div>
  <script>
    (() => {{
      const DURATION = {dur:.2f};
      const card = document.getElementById('hf-card-inner');
      const fill = document.getElementById('hf-bar-fill');
      let curTime = 0;
      const easeOut = (x) => 1 - Math.pow(1 - Math.max(0, Math.min(1, x)), 3);
      function renderAt(t) {{
        curTime = Math.max(0, Math.min(DURATION, Number(t) || 0));
        const enter = easeOut(curTime / 0.5);
        const exit = easeOut((DURATION - curTime) / 0.45);
        const vis = Math.min(enter, exit);
        if (card) {{
          card.style.opacity = vis.toFixed(3);
          card.style.transform = `translate3d(0, ${{(1 - vis) * 26}}px, 0) scale(${{(0.96 + 0.04 * vis).toFixed(4)}})`;
        }}
        if (fill) fill.style.width = `${{((curTime / DURATION) * 100).toFixed(2)}}%`;
      }}
      window.__timelines = window.__timelines || {{}};
      window.__timelines.main = {{
        duration: () => DURATION,
        time: () => curTime,
        pause() {{ return this; }},
        seek(t) {{ renderAt(t); return this; }},
        progress(p) {{ if (p == null) return curTime / DURATION; renderAt(Number(p) * DURATION); return this; }},
      }};
      window.addEventListener('message', (ev) => {{
        if (ev?.data && ev.data.type === 'hf-seek') renderAt(ev.data.time);
      }});
      renderAt(0.75);
    }})();
  </script>
</body>
</html>
"""
    index_path = dest / "index.html"
    atomic_write(index_path, doc)
    atomic_write(
        dest / "hf_meta.json",
        json.dumps(
            {
                "slug": dest.name,
                "title": str(title or dest.name),
                "subtitle": str(subtitle or ""),
                "badge": str(badge or "HyperFrame"),
                "accent_color": safe_accent,
                "font_family": str(font_family or "Quicksand, Inter, system-ui, sans-serif"),
                "duration_s": dur,
            },
            indent=2,
        ) + "\n",
    )
    return {
        "slug": dest.name,
        "name": str(title or dest.name),
        "duration_s": dur,
        "path": str(index_path),
    }


def list_hyperframe_compositions(media_dir: Path) -> list[dict[str, Any]]:
    hf_root = Path(media_dir) / "hyperframes"
    if not hf_root.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for sub in sorted(hf_root.iterdir()):
        if not sub.is_dir() or sub.name.startswith("."):
            continue
        index = sub / "index.html"
        if not index.is_file():
            continue
        text = index.read_text(encoding="utf-8", errors="replace")[:4000]
        m_title = re.search(r"<title>([^<]+)</title>", text, flags=re.IGNORECASE)
        m_dur = re.search(r'data-duration="([0-9]+(?:\.[0-9]+)?)"', text)
        title = html.unescape(m_title.group(1).strip()) if m_title else sub.name
        try:
            dur = float(m_dur.group(1)) if m_dur else 4.0
        except ValueError:
            dur = 4.0
        w = hgt = None
        m_vp = re.search(r'<meta[^>]*name=["\']viewport["\'][^>]*content=["\']([^"\']+)["\']', text, flags=re.IGNORECASE)
        if m_vp:
            mw = re.search(r'width\s*=\s*(\d+)', m_vp.group(1))
            mh = re.search(r'height\s*=\s*(\d+)', m_vp.group(1))
            if mw: w = int(mw.group(1))
            if mh: hgt = int(mh.group(1))
        if not w or not hgt:
            m_css = re.search(r'width:\s*(\d+)px\s*;\s*height:\s*(\d+)px', text)
            if m_css:
                w = w or int(m_css.group(1)); hgt = hgt or int(m_css.group(2))
        if not w or not hgt:
            m_dw = re.search(r'data-width=["\'](\d+)["\']', text)
            m_dh = re.search(r'data-height=["\'](\d+)["\']', text)
            if m_dw: w = w or int(m_dw.group(1))
            if m_dh: hgt = hgt or int(m_dh.group(1))
        out.append({"slug": sub.name, "name": title, "duration_s": round(dur, 2),
                    "width": int(w or 1280), "height": int(hgt or 800)})
    return out


def _copy_tree_flat_or_nested(src: Path, dst: Path) -> int:
    if not src or not Path(src).exists():
        return 0
    src_p = Path(src)
    dst.mkdir(parents=True, exist_ok=True)
    copied = 0
    if src_p.is_file():
        target = dst / src_p.name
        if not target.exists() or target.stat().st_size != src_p.stat().st_size:
            shutil.copy2(src_p, target)
            copied += 1
        return copied
    for item in sorted(src_p.iterdir()):
        if item.name.startswith("."):
            continue
        if item.is_dir():
            copied += _copy_tree_flat_or_nested(item, dst / item.name)
        elif item.is_file():
            target = dst / item.name
            if not target.exists() or target.stat().st_size != item.stat().st_size:
                shutil.copy2(item, target)
                copied += 1
    return copied


def _extract_timeline_audio(timeline_zip: Path, audio_dir: Path) -> list[Path]:
    if not timeline_zip or not Path(timeline_zip).is_file():
        return []
    audio_dir.mkdir(parents=True, exist_ok=True)
    extracted: list[Path] = []
    with zipfile.ZipFile(timeline_zip) as zf:
        for name in zf.namelist():
            if not name.startswith("media/audio/") or name.endswith("/"):
                continue
            raw_name = Path(name).name
            clean_name = re.sub(r"^import-[a-f0-9]+-", "", raw_name)
            dest = audio_dir / clean_name
            if not dest.is_file():
                with zf.open(name) as src, tempfile.NamedTemporaryFile(dir=audio_dir, delete=False) as tmp:
                    shutil.copyfileobj(src, tmp)
                    tmp_path = Path(tmp.name)
                tmp_path.replace(dest)
            extracted.append(dest)
    return extracted


def _ensure_standard_lanes(db, board_id: int) -> dict[str, KanbanLane]:
    existing = db.query(KanbanLane).filter(KanbanLane.board_id == board_id).order_by(KanbanLane.position, KanbanLane.id).all()
    by_name = {ln.name.lower(): ln for ln in existing}
    if existing:
        return by_name
    for pos, name in enumerate(("Backlog", "In Progress", "Review", "Done")):
        ln = KanbanLane(board_id=board_id, name=name, position=pos)
        db.add(ln)
        db.flush()
        by_name[name.lower()] = ln
    return by_name


def import_tutorial_project(
    *,
    project_name: str,
    project_dir: Path,
    description: str,
    videos_dir: Path,
    assets_dirs: list[Path] | None = None,
    extra_files: list[Path] | None = None,
    timeline_archive: Path | None = None,
    music_bed_name: str | None = None,
    accent_color: str = "#f97316",
    film_bible_notes: str = "",
) -> dict[str, Any]:
    """Copy assets into project_dir/media, build numbered storyboards + tickets, and register in DecisionsAI DB."""
    pdir = Path(project_dir).expanduser().resolve()
    media_dir = pdir / "media"
    videos_out = media_dir / "videos"
    captions_out = media_dir / "captions"
    audio_out = media_dir / "audio"
    assets_out = media_dir / "assets"
    plan_dir = pdir / ".planning"
    for d in (videos_out, captions_out, audio_out, assets_out, plan_dir):
        d.mkdir(parents=True, exist_ok=True)

    # 1. Copy videos, captions, audio stems, and supporting assets
    src_videos = Path(videos_dir)
    for mp4 in sorted(src_videos.glob("*.mp4")):
        dst = videos_out / mp4.name
        if not dst.is_file():
            shutil.copy2(mp4, dst)
    for vtt in sorted(src_videos.glob("*.vtt")):
        dst = captions_out / vtt.name
        if not dst.is_file():
            shutil.copy2(vtt, dst)

    if timeline_archive:
        _extract_timeline_audio(Path(timeline_archive), audio_out)
    for adir in assets_dirs or []:
        _copy_tree_flat_or_nested(Path(adir), assets_out / Path(adir).name if Path(adir).name not in {"assets"} else assets_out)
    for ef in extra_files or []:
        _copy_tree_flat_or_nested(Path(ef), assets_out)

    # 2. Scaffold starter HyperFrame composition
    chapters_src = []
    for mp4 in sorted(videos_out.glob("*.mp4")):
        m = _CHAPTER_MP4_RE.match(mp4.name)
        if not m:
            continue
        num = int(m.group(1))
        if num == 0:
            continue
        chapters_src.append((num, mp4.stem, mp4))
    chapters_src.sort(key=lambda item: item[0])
    if not chapters_src:
        raise ValueError(f"No numbered chapter MP4 files (01-*.mp4) found in {src_videos}")

    first_title = _pretty_chapter_title(chapters_src[0][1])
    scaffold_hyperframe_composition(
        media_dir / "hyperframes" / "chapter-intro",
        title=first_title,
        subtitle=project_name,
        accent_color=accent_color,
        duration_s=4.0,
    )

    # 3. Setup plan-setup.json (with reusable brand_kit) & film-bible.md
    default_kit = {
        "accent_color": accent_color,
        "font_family": "Quicksand, Inter, system-ui, sans-serif",
        "music_volume": 0.08,
        "intro_duration_s": 4.0,
        "music_bed": music_bed_name or "",
    }
    setup_path = plan_dir / "plan-setup.json"
    if not setup_path.is_file():
        atomic_write(setup_path, json.dumps({"plan_type": "video", "notes": description, "assets": {}, "brand_kit": default_kit}, indent=2) + "\n")
    else:
        try:
            cur_setup = json.loads(setup_path.read_text(encoding="utf-8"))
        except Exception:
            cur_setup = {"plan_type": "video", "notes": description, "assets": {}}
        if "brand_kit" not in cur_setup:
            cur_setup["brand_kit"] = default_kit
            atomic_write(setup_path, json.dumps(cur_setup, indent=2) + "\n")
    try:
        brand_kit = json.loads(setup_path.read_text(encoding="utf-8")).get("brand_kit") or default_kit
    except Exception:
        brand_kit = default_kit
    intro_dur_s = float(brand_kit.get("intro_duration_s") or 4.0)
    kit_accent = str(brand_kit.get("accent_color") or accent_color)
    kit_font = str(brand_kit.get("font_family") or "Quicksand, Inter, system-ui, sans-serif")
    kit_music_vol = float(brand_kit.get("music_volume") if brand_kit.get("music_volume") is not None else 0.08)
    bible_path = plan_dir / "film-bible.md"
    if not bible_path.is_file():
        atomic_write(
            bible_path,
            f"# Film Bible - {project_name}\n\n{description}\n\n"
            f"## Production Notes\n- Chapters: {len(chapters_src)}\n"
            f"- Brand accent: `{accent_color}`\n{film_bible_notes}\n",
        )

    music_file = (audio_out / music_bed_name) if music_bed_name and (audio_out / music_bed_name).is_file() else None
    music_dur = probe_video_info(music_file)["duration_s"] if music_file else 0.0

    # 4. Register/update Project, KanbanBoard, PlanWorkspace, Tickets, and Ordered Storyboards
    now_iso = datetime.now(timezone.utc).isoformat()
    created_boards: list[dict[str, Any]] = []
    with get_session() as db:
        project = (
            db.query(Project)
            .filter(Project.deleted_at.is_(None), Project.folder_location == str(pdir))
            .order_by(Project.id.desc())
            .first()
        )
        if project is None:
            project = Project(
                name=project_name,
                description=description,
                folder_location=str(pdir),
                coding_backend="pi",
                start_time_tracker=True,
            )
            db.add(project)
            db.flush()
        else:
            project.name = project_name
            project.description = description

        board = db.get(KanbanBoard, project.kanban_board_id) if project.kanban_board_id else None
        if board is None:
            board = (
                db.query(KanbanBoard)
                .filter(KanbanBoard.default_project_id == project.id, KanbanBoard.archived.is_(False))
                .order_by(KanbanBoard.id.desc())
                .first()
            )
        if board is None:
            board = KanbanBoard(
                name=project_name,
                description=description,
                source="database",
                default_project_id=project.id,
                board_type="video_production",
                color=accent_color,
            )
            db.add(board)
            db.flush()
        else:
            board.name = project_name
            board.board_type = "video_production"
            board.color = accent_color
        project.kanban_board_id = board.id

        lanes = _ensure_standard_lanes(db, board.id)
        backlog_lane = lanes.get("backlog") or next(iter(lanes.values()))
        in_progress_lane = lanes.get("in progress") or backlog_lane

        board_key = f"decisions:{board.id}"
        workspace = db.query(PlanWorkspace).filter(PlanWorkspace.board_key == board_key).first()
        if workspace is None:
            workspace = PlanWorkspace(
                board_key=board_key,
                board_provider="decisions",
                board_name=project_name,
                project_id=project.id,
                root_path=str(plan_dir),
                status="active",
            )
            db.add(workspace)
            db.flush()
        else:
            workspace.board_name = project_name
            workspace.project_id = project.id
            workspace.root_path = str(plan_dir)

        cumulative_s = 0.0
        total_chapters = len(chapters_src)
        for seq_idx, (ch_num, stem, mp4_path) in enumerate(chapters_src, start=1):
            pretty = _pretty_chapter_title(stem)
            target = plan_dir / f"{seq_idx:02d}-{_slug(pretty, f'chapter-{seq_idx}')}.wire"
            prior = db.query(PlanItem).filter_by(workspace_id=workspace.id, file_path=str(target)).first()
            if prior and target.is_file():
                # Reimport is additive. Preserve chapter edits, ticket links and custom compositions.
                text = target.read_text(encoding="utf-8")
                def header(name, fallback):
                    prefix = f"# decisions-board-{name}: "
                    return next((line[len(prefix):] for line in text.splitlines() if line.startswith(prefix)), fallback)
                prior_duration = float(header("duration", "0"))
                flow_line = next((line for line in text.splitlines() if line.startswith("# decisions-flow: ")), "")
                nodes = json.loads(flow_line.removeprefix("# decisions-flow: ") or "{}").get("nodes", {})
                created_boards.append(dict(order=seq_idx, item_id=prior.id, ticket_id=int(header("ticket", "0")),
                    title=prior.title, duration_s=prior_duration, video=next(iter(nodes.values()), {}).get("media_path"),
                    cues=len(parse_vtt_cues(captions_out / f"{stem}.vtt"))))
                cumulative_s += prior_duration
                continue
            vinfo = probe_video_info(mp4_path)
            raw_dur = float(vinfo["duration_s"])
            # Black video frames can contain speech. Never silently trim a narrated opening.
            source_start = 0.0 if vinfo["has_audio"] else detect_leading_blank_seconds(mp4_path)
            dur = round(max(0.5, raw_dur - source_start), 2)
            vtt_path = captions_out / f"{stem}.vtt"
            cues = parse_vtt_cues(vtt_path) if vtt_path.is_file() else []

            # Poster frame for storyboard card & Cutroom strip (past any leading blank frames)
            shot_key = f"shot_ch_{seq_idx:02d}"
            poster_png = plan_dir / f"{shot_key}.png"
            extract_video_thumbnail(mp4_path, poster_png, plan_dir / f"{shot_key}.thumb.jpg", at_s=round(source_start + min(2.0, dur * 0.25), 2))

            ch_hf_slug = f"ch-{seq_idx:02d}-{_slug(pretty, f'chapter-{seq_idx}')}"
            scaffold_hyperframe_composition(
                media_dir / "hyperframes" / ch_hf_slug,
                title=pretty,
                subtitle=project_name,
                badge=f"Chapter {seq_idx:02d} of {total_chapters}",
                accent_color=kit_accent,
                font_family=kit_font,
                duration_s=min(intro_dur_s, dur),
            )

            board_title = f"{seq_idx:02d} - {pretty}"
            ticket_key = f"tutorial:{workspace.id}:ch-{seq_idx:02d}"
            ticket = (
                db.query(KanbanTicket)
                .filter(KanbanTicket.source_provider == "plan", KanbanTicket.source_external_id == ticket_key)
                .first()
            )
            first_caption = cues[0]["text"] if cues else f"Tutorial chapter {seq_idx:02d}: {pretty}."
            ticket_desc = (
                f"Storyboard chapter {seq_idx:02d} ({dur:.2f}s)\n"
                f"Video: media/videos/{mp4_path.name}\n"
                + (f"Captions: media/captions/{vtt_path.name} ({len(cues)} cues)\n" if cues else "")
                + f"\n{first_caption}"
            )
            if ticket is None:
                target_lane = in_progress_lane if seq_idx == 1 else backlog_lane
                ticket = KanbanTicket(
                    lane_id=target_lane.id,
                    title=board_title,
                    description=ticket_desc,
                    priority="medium",
                    complexity="medium",
                    time_estimate=f"{int(max(1, round(dur / 60)))}m",
                    position=seq_idx - 1,
                    linked_project_id=project.id,
                    source_provider="plan",
                    source_external_id=ticket_key,
                    source_label=f"Storyboard {seq_idx:02d}",
                )
                db.add(ticket)
                db.flush()
            else:
                ticket.title = board_title
                ticket.description = ticket_desc
                ticket.linked_project_id = project.id

            # Build markers from spaced VTT cues (max 6)
            markers: list[dict[str, Any]] = []
            if cues:
                step = max(1, len(cues) // 5)
                for m_idx, cue in enumerate(cues[::step][:5]):
                    snippet = cue["text"][:42].strip()
                    markers.append({
                        "id": f"ch{seq_idx}-m{m_idx}",
                        "type": "marker",
                        "time": round(max(0.0, float(cue["start_s"]) - source_start), 2),
                        "title": snippet,
                        "color": "cyan" if m_idx == 0 else "amber",
                    })

            layers: list[dict[str, Any]] = []
            if vtt_path.is_file():
                layers.append({
                    "id": f"cap-ch{seq_idx:02d}",
                    "kind": "captions",
                    "name": f"{vtt_path.name}",
                    "media_path": f"captions/{vtt_path.name}",
                    "source_start": source_start,
                    "start": 0.0,
                    "duration": dur,
                    "lane": "captions",
                })
            layers.append({
                "id": f"hf-ch{seq_idx:02d}",
                "kind": "hyperframe",
                "name": f"Chapter {seq_idx:02d} Intro",
                "slug": ch_hf_slug,
                "composition_slug": ch_hf_slug,
                "start": 0.4,
                "duration": round(min(intro_dur_s, max(0.5, dur - 0.4)), 2),
                "x": 4,
                "y": 6,
                "w": 92,
                "h": 88,
                "opacity": 1.0,
                "lane": "hyperframe",
            })
            if vinfo["has_audio"]:
                # Keep the complete recording (which may already include music) on one editable lane.
                layers.append({
                    "id": f"voice-ch{seq_idx:02d}", "kind": "audio", "stem": "voice",
                    "lane": "Voice", "name": pretty, "media_path": f"videos/{mp4_path.name}",
                    "start": 0.0, "duration": dur, "volume": 1.0,
                    "lines": [[c["start_s"], c["end_s"], c["text"]] for c in cues],
                })
            elif music_file is not None:
                src_offset = round(cumulative_s % max(1.0, music_dur), 2) if music_dur > 0 else 0.0
                layers.append({
                    "id": f"mus-ch{seq_idx:02d}",
                    "kind": "audio",
                    "name": music_file.name,
                    "media_path": f"audio/{music_file.name}",
                    "start": 0.0,
                    "source_start": src_offset,
                    "duration": dur,
                    "volume": kit_music_vol,
                    "fade_in": 0.35,
                    "fade_out": 0.35,
                    "muted": False,
                    "lane": "music",
                })

            flow = {
                "nodes": {
                    shot_key: {
                        "start_s": 0.0,
                        "end_s": dur,
                        "order": 0,
                        "media_path": f"videos/{mp4_path.name}",
                        "source_start": source_start,
                        "muted": vinfo["has_audio"],
                        "volume": 1.0,
                        "note": " ".join(c["text"] for c in cues[:3])[:400] or pretty,
                    }
                },
                "v": 1,
            }
            wire_lines = [
                f"# decisions-board-order: {seq_idx}",
                f"# decisions-board-ticket: {ticket.id}",
                f"# decisions-board-duration: {dur:.2f}",
                f"# decisions-board-markers: {json.dumps(markers)}",
                f"# decisions-board-layers: {json.dumps(layers)}",
                f'screen "{pretty} (0.00s-{dur:.2f}s)" id={shot_key} route="/shot/{shot_key}" layout=v2 vw=1280 ph=720 bg=dark',
                '  section w=fill grow=1 flow=col gap=16 pad="24"',
                f'    heading "{pretty}" fs=28 tone=light',
                f'    text "Video: media/videos/{mp4_path.name} ({dur:.2f}s)" fs=18 tone=light',
                f"# decisions-flow: {json.dumps(flow)}",
            ]
            wire_content = "\n".join(wire_lines) + "\n"

            rel_file = f"{seq_idx:02d}-{_slug(pretty, f'chapter-{seq_idx}')}.wire"
            target_file = str(plan_dir / rel_file)

            item = (
                db.query(PlanItem)
                .filter(
                    PlanItem.workspace_id == workspace.id,
                    PlanItem.item_type == "wireframe",
                    PlanItem.file_path == target_file,
                )
                .first()
            )
            if item is None:
                item = PlanItem(
                    workspace_id=workspace.id,
                    item_type="wireframe",
                    title=board_title,
                    content_format="wire",
                    status="draft",
                    sort_order=seq_idx,
                    file_path=target_file,
                )
                item.content = ""
                db.add(item)
                db.flush()
            else:
                item.title = board_title
                item.sort_order = seq_idx

            chash = write_item_file(workspace, item, wire_content, revision=1)
            item.content_hash = chash
            item.content = ""
            rev_count = db.query(PlanItemRevision).filter(PlanItemRevision.item_id == item.id).count()
            if rev_count == 0:
                db.add(
                    PlanItemRevision(
                        item_id=item.id,
                        revision=1,
                        title=board_title,
                        content=wire_content,
                        status="draft",
                        source="import",
                        instruction=f"Imported tutorial chapter {seq_idx:02d} ({now_iso})",
                    )
                )

            ticket.source_url = f"#plan-storyboard:{workspace.id}:{item.id}"
            created_boards.append({
                "order": seq_idx,
                "item_id": int(item.id),
                "ticket_id": int(ticket.id),
                "title": board_title,
                "duration_s": dur,
                "video": f"videos/{mp4_path.name}",
                "cues": len(cues),
            })
            cumulative_s += dur

        db.commit()
        return {
            "project_id": int(project.id),
            "project_name": project_name,
            "project_dir": str(pdir),
            "board_id": int(board.id),
            "board_key": board_key,
            "workspace_id": int(workspace.id),
            "chapters": created_boards,
            "total_duration_s": round(cumulative_s, 2),
        }


def apply_brand_kit(project_dir: Path, workspace_id: int | None, brand_kit: dict[str, Any]) -> dict[str, Any]:
    """Persist brand_kit in .planning/plan-setup.json and apply it to chapter HyperFrames and music volume."""
    pdir = Path(project_dir)
    plan_dir = pdir / ".planning"
    plan_dir.mkdir(parents=True, exist_ok=True)
    setup_path = plan_dir / "plan-setup.json"
    try:
        setup = json.loads(setup_path.read_text(encoding="utf-8")) if setup_path.is_file() else {}
    except Exception:
        setup = {}
    if not isinstance(setup, dict):
        setup = {}

    cur = setup.get("brand_kit") if isinstance(setup.get("brand_kit"), dict) else {}
    kit_accent = str(brand_kit.get("accent_color") or cur.get("accent_color") or "#f97316").strip()
    if not re.fullmatch(r"#[0-9a-fA-F]{3,8}", kit_accent):
        kit_accent = "#f97316"
    kit_font = str(brand_kit.get("font_family") or cur.get("font_family") or "Quicksand, Inter, system-ui, sans-serif").strip()[:120]
    try:
        kit_intro = max(0.5, min(30.0, float(brand_kit.get("intro_duration_s") if brand_kit.get("intro_duration_s") is not None else cur.get("intro_duration_s") or 4.0)))
    except (TypeError, ValueError):
        kit_intro = 4.0
    try:
        kit_music_vol = max(0.0, min(2.0, float(brand_kit.get("music_volume") if brand_kit.get("music_volume") is not None else (cur.get("music_volume") if cur.get("music_volume") is not None else 0.08))))
    except (TypeError, ValueError):
        kit_music_vol = 0.08

    merged_kit = {
        **cur,
        "accent_color": kit_accent,
        "font_family": kit_font,
        "intro_duration_s": round(kit_intro, 2),
        "music_volume": round(kit_music_vol, 3),
    }
    setup["brand_kit"] = merged_kit
    atomic_write(setup_path, json.dumps(setup, indent=2) + "\n")

    updated_hf = 0
    hf_root = pdir / "media" / "hyperframes"
    if hf_root.is_dir():
        for sub in sorted(hf_root.iterdir()):
            if not sub.is_dir() or sub.name.startswith("."):
                continue
            meta_p = sub / "hf_meta.json"
            if meta_p.is_file():
                try:
                    m = json.loads(meta_p.read_text(encoding="utf-8"))
                except Exception:
                    m = {}
            else:
                m = {"title": sub.name}
            scaffold_hyperframe_composition(
                sub,
                title=str(m.get("title") or sub.name),
                subtitle=str(m.get("subtitle") or ""),
                badge=str(m.get("badge") or "HyperFrame"),
                accent_color=kit_accent,
                font_family=kit_font,
                duration_s=kit_intro,
            )
            updated_hf += 1

    updated_boards = 0
    if workspace_id is not None:
        with get_session() as db:
            ws = db.get(PlanWorkspace, int(workspace_id))
            if ws is not None:
                items = (
                    db.query(PlanItem)
                    .filter(PlanItem.workspace_id == ws.id, PlanItem.item_type == "wireframe")
                    .all()
                )
                for item in items:
                    fpath = Path(item.file_path) if item.file_path else None
                    if not fpath or not fpath.is_file():
                        continue
                    text = fpath.read_text(encoding="utf-8", errors="replace")
                    lines = text.splitlines()
                    changed = False
                    for idx, ln in enumerate(lines):
                        if ln.startswith("# decisions-board-layers: "):
                            try:
                                layer_list = json.loads(ln[len("# decisions-board-layers: "):])
                            except Exception:
                                continue
                            if isinstance(layer_list, list):
                                for ly in layer_list:
                                    if isinstance(ly, dict) and ly.get("kind") == "audio" and (str(ly.get("lane") or "").lower() == "music" or str(ly.get("id") or "").startswith("mus-")):
                                        ly["volume"] = round(kit_music_vol, 3)
                                    if isinstance(ly, dict) and ly.get("kind") == "hyperframe" and str(ly.get("id") or "").startswith("hf-ch"):
                                        ly["duration"] = round(kit_intro, 2)
                                lines[idx] = "# decisions-board-layers: " + json.dumps(layer_list)
                                changed = True
                    if changed:
                        from sqlalchemy import func
                        from distr.core.db.workflow import PlanItemRevision

                        new_content = "\n".join(lines) + "\n"
                        max_rev = (
                            db.query(func.max(PlanItemRevision.revision))
                            .filter(PlanItemRevision.item_id == item.id)
                            .scalar()
                            or 0
                        )
                        next_rev = int(max_rev) + 1
                        chash = write_item_file(ws, item, new_content, revision=next_rev)
                        item.content = new_content
                        item.content_hash = chash
                        db.add(
                            PlanItemRevision(
                                item_id=item.id,
                                revision=next_rev,
                                title=item.title,
                                content=new_content,
                                source="brand_kit",
                                instruction="Applied Brand Kit across storyboards",
                            )
                        )
                        updated_boards += 1
                db.commit()

    return {
        "ok": True,
        "brand_kit": merged_kit,
        "updated_hyperframes": updated_hf,
        "updated_storyboards": updated_boards,
    }
