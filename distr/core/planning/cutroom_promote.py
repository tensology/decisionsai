"""Promote an approved Cutroom final render to become the canonical storyboard & scene lock."""

from __future__ import annotations

import json
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import cv2
from PIL import Image

from distr.core.planning.final_render import _version_dir

_FLOW_LINE_RE = re.compile(r"^#\s*decisions-flow:\s*(\{.*\})\s*$", re.M)
_DUR_LINE_RE = re.compile(r"^#\s*decisions-board-duration:\s*([0-9.]+)\s*$", re.M)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def promote_final_to_storyboard(
    workspace_id: int,
    board_id: int,
    version: str,
    *,
    planning_dir: Path | None = None,
    project_folder: Path | None = None,
) -> dict[str, Any]:
    """Extract beat stills from `version/final.mp4`, update board shots/duration, and write `scene_lock.json`."""
    from distr.core.planning import service
    from distr.core.planning.iface_shots import _workspace_dirs

    if planning_dir is None or project_folder is None:
        folder, pdir = _workspace_dirs(workspace_id)
        planning_dir = planning_dir or Path(pdir)
        project_folder = project_folder or (Path(folder) if folder else None)

    pdir = Path(planning_dir)
    vdir = _version_dir(pdir, board_id, version)
    final_mp4 = vdir / "final.mp4"
    if not final_mp4.is_file():
        raise LookupError(f"Final render {version} has no final.mp4.")

    ws = service.get_workspace(workspace_id)
    board = next((it for it in ws.get("items", []) if int(it["id"]) == int(board_id)), None)
    if not board:
        raise LookupError(f"Board {board_id} not found in workspace {workspace_id}.")

    content = str(board.get("content") or "")
    flow_match = _FLOW_LINE_RE.search(content)
    flow_data = json.loads(flow_match.group(1)) if flow_match else {"v": 1, "nodes": {}}
    nodes: dict[str, dict[str, Any]] = flow_data.get("nodes") or {}

    cap = cv2.VideoCapture(str(final_mp4))
    try:
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 24.0)
        if total_frames <= 0:
            raise ValueError("Final MP4 has zero readable frames.")
        duration_s = round(total_frames / fps, 2)

        ordered = sorted(nodes.items(), key=lambda kv: (kv[1].get("order", 9999), float(kv[1].get("start_s", 0.0))))
        extracted: list[str] = []
        now = _now_iso()

        def _capture(key: str, time_s: float, note: str) -> None:
            fidx = max(0, min(total_frames - 1, int(round(time_s * fps))))
            cap.set(cv2.CAP_PROP_POS_FRAMES, fidx)
            ok, bgr = cap.read()
            if not ok:
                return
            rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
            img = Image.fromarray(rgb)
            img.resize((1280, 720), Image.Resampling.LANCZOS).save(pdir / f"{key}.png", format="PNG")
            img.resize((320, 180), Image.Resampling.LANCZOS).save(pdir / f"{key}.thumb.jpg", format="JPEG", quality=86)
            (pdir / f"{key}.json").write_text(
                json.dumps({
                    "screen_key": key,
                    "source": f"{version}/final.mp4",
                    "frame": fidx,
                    "time_s": round(fidx / fps, 3),
                    "note": note,
                    "updated_at": now,
                }, indent=2),
                encoding="utf-8",
            )
            extracted.append(key)

        for shot_id, meta in ordered:
            start_s = float(meta.get("start_s") or 0.0)
            key = str(meta.get("start_frame") or shot_id)
            _capture(key, start_s, str(meta.get("note") or ""))

        # If final.mp4 extends beyond the last shot by >= 0.4s, append a Living idle tail shot
        last_end = max((float(m.get("end_s") or 0.0) for _, m in ordered), default=0.0)
        if duration_s - last_end >= 0.4 and ordered:
            tail_key = f"shot_tail_{version}"
            tail_end_key = f"shot_tail_{version}_end"
            _capture(tail_key, last_end, f"Extended tail ({last_end:.2f}s-{duration_s:.2f}s) from {version}")
            _capture(tail_end_key, duration_s, f"Final hold frame from {version}")
            last_id = ordered[-1][0]
            nodes[last_id].setdefault("links", {})[tail_key] = ""
            nodes[tail_key] = {
                "order": len(ordered),
                "start_s": round(last_end, 3),
                "end_s": duration_s,
                "start_frame": tail_key,
                "end_frame": tail_end_key,
                "end_hold": 0,
                "note": f"Living idle tail ({last_end:.2f}s-{duration_s:.2f}s) promoted from {version}.",
                "links": {},
            }
            screen_block = (
                f'\nscreen "Living idle tail ({last_end:.3f}s-{duration_s:.3f}s)" id={tail_key} '
                f'route="/shot/{tail_key}" layout=v2 vw=1280 ph=720 bg=dark\n'
                f'  section w=fill grow=1 flow=col gap=16 pad="24"\n'
                f'    heading "Living idle tail" fs=28 tone=light\n'
                f'    text "Living idle tail promoted from {version}." fs=18 tone=light\n'
            )
            if flow_match:
                content = content[: flow_match.start()] + screen_block + "\n" + content[flow_match.start() :]
                flow_match = _FLOW_LINE_RE.search(content)
            else:
                content = content + screen_block

        if _DUR_LINE_RE.search(content):
            content = _DUR_LINE_RE.sub(f"# decisions-board-duration: {duration_s:.2f}", content, count=1)
        else:
            content = f"# decisions-board-duration: {duration_s:.2f}\n" + content

        new_flow_line = "# decisions-flow: " + json.dumps({"v": 1, "nodes": nodes})
        if flow_match:
            content = _FLOW_LINE_RE.sub(lambda _m: new_flow_line, content, count=1)
        else:
            content = content.rstrip() + "\n" + new_flow_line + "\n"

        service.update_item(board_id, content=content)
    finally:
        cap.release()

    # Copy promoted final to media/ and write canonical scene_lock.json
    media_final: str | None = None
    if project_folder and Path(project_folder).is_dir():
        media_dir = Path(project_folder) / "media"
        media_dir.mkdir(parents=True, exist_ok=True)
        slug = re.sub(r"[^A-Za-z0-9_-]+", "-", Path(project_folder).name).strip("-") or f"board-{board_id}"
        dest = media_dir / f"{slug}-Final.mp4"
        shutil.copy2(final_mp4, dest)
        media_final = str(dest)

    scene_lock = {
        "board_id": int(board_id),
        "workspace_id": int(workspace_id),
        "final_version": version,
        "duration_s": duration_s,
        "fps": round(fps, 3),
        "frames": total_frames,
        "shot_keys": extracted,
        "media_final": media_final,
        "promoted_at": _now_iso(),
    }
    (pdir / "scene_lock.json").write_text(json.dumps(scene_lock, indent=2), encoding="utf-8")
    return scene_lock
