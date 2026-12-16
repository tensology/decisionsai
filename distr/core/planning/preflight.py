"""Pre-flight validator for Cutroom timelines, media references, HyperFrames, 3D layers, and music overlap."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from distr.core.planning.timeline_export import _safe_media_path


def _parse_board_meta(content: str) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    layers: list[dict[str, Any]] = []
    nodes: dict[str, dict[str, Any]] = {}
    for ln in str(content or "").splitlines():
        if ln.startswith("# decisions-board-layers: "):
            try:
                parsed = json.loads(ln[len("# decisions-board-layers: "):])
                if isinstance(parsed, list):
                    layers = [x for x in parsed if isinstance(x, dict)]
            except Exception:
                pass
        elif ln.startswith("# decisions-flow: "):
            try:
                parsed = json.loads(ln[len("# decisions-flow: "):])
                if isinstance(parsed, dict) and isinstance(parsed.get("nodes"), dict):
                    nodes = {str(k): v for k, v in parsed["nodes"].items() if isinstance(v, dict)}
            except Exception:
                pass
    return layers, nodes


def _add_issue(
    issues: list[dict[str, Any]],
    *,
    severity: str,
    board_id: Any,
    board_title: str,
    layer_id: str | None,
    code: str,
    detail: str,
) -> None:
    issues.append({
        "severity": severity,
        "board_id": board_id,
        "board_title": board_title,
        "layer_id": layer_id,
        "code": code,
        "detail": detail,
    })


def run_cutroom_preflight(
    planning_dir: Path,
    project_folder: Path | None,
    items: list[dict[str, Any]],
    *,
    setup: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate storyboard timelines for missing media, unrendered 3D, duplicate music, and out-of-frame geometry."""
    issues: list[dict[str, Any]] = []
    pdir = Path(project_folder).resolve() if project_folder else None
    blend_files: list[str] = []
    if pdir and (pdir / "media").is_dir():
        blend_files = sorted(
            p.relative_to(pdir / "media").as_posix()
            for p in (pdir / "media").rglob("*.blend")
            if p.is_file()
        )[:40]

    for item in items:
        if (item.get("item_type") or "") != "wireframe":
            continue
        bid = item.get("id")
        btitle = str(item.get("title") or f"Storyboard {bid}")
        fp = Path(item["file_path"]) if item.get("file_path") else None
        txt = fp.read_text(encoding="utf-8", errors="replace") if (fp and fp.is_file()) else str(item.get("content") or "")
        layers, nodes = _parse_board_meta(txt)

        for nid, meta in nodes.items():
            mpath = meta.get("media_path")
            if mpath and _safe_media_path(pdir, mpath) is None:
                _add_issue(
                    issues,
                    severity="error",
                    board_id=bid,
                    board_title=btitle,
                    layer_id=nid,
                    code="missing_clip_media",
                    detail=f'Shot "{nid}" references missing media "{mpath}".',
                )

        music_spans: list[tuple[float, float, str]] = []
        for ly in layers:
            if ly.get("hidden"):
                continue
            lid = str(ly.get("id") or "")
            kind = str(ly.get("kind") or "text").lower()
            label = str(ly.get("name") or ly.get("title") or lid or kind)

            if kind == "hyperframe":
                slug = str(ly.get("composition_slug") or ly.get("slug") or "").strip().strip("/")
                hf_idx = (pdir / "media" / "hyperframes" / slug / "index.html") if (pdir and slug) else None
                if not slug or hf_idx is None or not hf_idx.is_file():
                    _add_issue(
                        issues,
                        severity="error",
                        board_id=bid,
                        board_title=btitle,
                        layer_id=lid,
                        code="missing_hyperframe",
                        detail=f'HyperFrame "{label}" composition "{slug or "unset"}" is missing on disk.',
                    )
            elif kind == "blender_3d":
                mov_p = _safe_media_path(pdir, ly.get("export_media_path"))
                webm_p = _safe_media_path(pdir, ly.get("media_path"))
                if mov_p is None and webm_p is None:
                    _add_issue(
                        issues,
                        severity="warning",
                        board_id=bid,
                        board_title=btitle,
                        layer_id=lid,
                        code="unrendered_blender_3d",
                        detail=f'3D overlay "{label}" has not been rendered yet (will render automatically on export).',
                    )
                if ly.get("blend_path") and _safe_media_path(pdir, ly.get("blend_path")) is None:
                    _add_issue(
                        issues,
                        severity="error",
                        board_id=bid,
                        board_title=btitle,
                        layer_id=lid,
                        code="missing_blend_file",
                        detail=f'3D overlay "{label}" references missing .blend file "{ly.get("blend_path")}".',
                    )
            elif kind in {"image", "captions", "audio"}:
                mpath = ly.get("media_path")
                if mpath and _safe_media_path(pdir, mpath) is None:
                    _add_issue(
                        issues,
                        severity="error",
                        board_id=bid,
                        board_title=btitle,
                        layer_id=lid,
                        code="missing_layer_media",
                        detail=f'{kind.title()} layer "{label}" references missing file "{mpath}".',
                    )
                if kind == "audio" and not ly.get("muted"):
                    stem = str(ly.get("stem") or ly.get("lane") or "").lower()
                    if stem == "music" or "music" in stem:
                        s0 = float(ly.get("start") or 0.0)
                        s1 = s0 + max(0.05, float(ly.get("duration") or 0.0))
                        for p0, p1, prev_id in music_spans:
                            if min(s1, p1) - max(s0, p0) > 0.15:
                                _add_issue(
                                    issues,
                                    severity="warning",
                                    board_id=bid,
                                    board_title=btitle,
                                    layer_id=lid,
                                    code="overlapping_music",
                                    detail=f'Music layer "{label}" overlaps "{prev_id}" between {max(s0, p0):.1f}s and {min(s1, p1):.1f}s.',
                                )
                        music_spans.append((s0, s1, label))

            for pos_k, dim_k in (("x", "w"), ("y", "h")):
                if dim_k in ly and ly[dim_k] is not None and ly.get("width_pct") is None:
                    try:
                        origin = float(ly.get(pos_k) or 0.0)
                        size = float(ly[dim_k])
                        if origin < 0 or origin + size > 100.5:
                            _add_issue(
                                issues,
                                severity="warning",
                                board_id=bid,
                                board_title=btitle,
                                layer_id=lid,
                                code="out_of_frame",
                                detail=f'Layer "{label}" extends outside 0-100% frame bounds ({pos_k}={origin}, {dim_k}={size}).',
                            )
                    except (TypeError, ValueError):
                        pass

    err_n = sum(1 for i in issues if i["severity"] == "error")
    warn_n = sum(1 for i in issues if i["severity"] == "warning")
    return {
        "ok": err_n == 0,
        "error_count": err_n,
        "warning_count": warn_n,
        "issues": issues,
        "blend_files": blend_files,
        "production_mode": (setup or {}).get("production_mode"),
    }
