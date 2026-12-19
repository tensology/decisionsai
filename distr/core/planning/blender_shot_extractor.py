"""Headless Blender helper for the marker-driven shot pipeline.

Modes:
  --mode markers   : Parse scene.timeline_markers + camera poses and write JSON manifest.
  --mode keyframes : Render first/last frame PNGs (+ optional depth/normal control passes) per shot.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import bpy


def _parse_args() -> argparse.Namespace:
    argv = sys.argv[sys.argv.index("--") + 1 :] if "--" in sys.argv else []
    p = argparse.ArgumentParser(description="DecisionsAI Blender Shot Pipeline Extractor")
    p.add_argument("--mode", required=True, choices=["markers", "keyframes"])
    p.add_argument("--out", required=True)
    p.add_argument("--shots-json", default="")
    p.add_argument("--width", type=int, default=1280)
    p.add_argument("--height", type=int, default=720)
    p.add_argument("--control-passes", action="store_true")
    return p.parse_args(argv)


def _camera_pose(scene: bpy.types.Scene, frame: int) -> dict:
    scene.frame_set(int(frame))
    bpy.context.view_layer.update()
    cam = scene.camera
    if not cam:
        return {"camera": None, "location": [0.0, 0.0, 0.0], "rotation_euler": [0.0, 0.0, 0.0], "lens_mm": 35.0}
    mat = cam.matrix_world
    loc = mat.translation
    rot = mat.to_euler()
    lens = float(getattr(cam.data, "lens", 35.0) or 35.0)
    return {
        "camera": cam.name,
        "location": [round(float(loc.x), 4), round(float(loc.y), 4), round(float(loc.z), 4)],
        "rotation_euler": [round(float(rot.x), 4), round(float(rot.y), 4), round(float(rot.z), 4)],
        "lens_mm": round(lens, 2),
    }


def _mode_markers(out_path: Path) -> None:
    scene = bpy.context.scene
    fps = float(scene.render.fps) / float(scene.render.fps_base or 1.0)
    markers = sorted(
        [{"name": m.name, "frame": int(m.frame)} for m in scene.timeline_markers],
        key=lambda item: (item["frame"], item["name"]),
    )
    # Sample camera pose at every marker frame and scene end
    frames_to_sample = sorted({int(m["frame"]) for m in markers} | {int(scene.frame_start), int(scene.frame_end)})
    poses = {str(f): _camera_pose(scene, f) for f in frames_to_sample}
    payload = {
        "fps": round(fps, 4),
        "frame_start": int(scene.frame_start),
        "frame_end": int(scene.frame_end),
        "resolution": [int(scene.render.resolution_x), int(scene.render.resolution_y)],
        "markers": markers,
        "camera_poses": poses,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _configure_control_compositor(scene: bpy.types.Scene, out_dir: Path) -> tuple[bpy.types.Node, bpy.types.Node] | None:
    """Enable Z-depth and Normal passes and wire normalized compositor File Output nodes."""
    vl = bpy.context.view_layer
    vl.use_pass_z = True
    vl.use_pass_normal = True
    # Blender 4.x/5.x compositor setup
    if hasattr(scene, "use_nodes"):
        try:
            scene.use_nodes = True
        except Exception:
            pass
    tree = getattr(scene, "node_tree", None) or getattr(scene, "compositing_node_group", None)
    if tree is None:
        return None
    nodes = tree.nodes
    links = tree.links
    rl = next((n for n in nodes if n.type == "R_LAYERS"), None)
    if rl is None:
        rl = nodes.new("CompositorNodeRLayers")

    norm_depth = nodes.new("CompositorNodeNormalize")
    depth_out = nodes.new("CompositorNodeOutputFile")
    depth_out.base_path = str(out_dir / "depth")
    depth_out.format.file_format = "PNG"

    normal_out = nodes.new("CompositorNodeOutputFile")
    normal_out.base_path = str(out_dir / "normal")
    normal_out.format.file_format = "PNG"

    depth_sock = rl.outputs.get("Depth")
    normal_sock = rl.outputs.get("Normal")
    if depth_sock is not None:
        links.new(depth_sock, norm_depth.inputs[0])
        links.new(norm_depth.outputs[0], depth_out.inputs[0])
    if normal_sock is not None:
        links.new(normal_sock, normal_out.inputs[0])
    return depth_out, normal_out


def _mode_keyframes(out_dir: Path, shots_json: Path, width: int, height: int, control_passes: bool) -> None:
    scene = bpy.context.scene
    shots = json.loads(shots_json.read_text(encoding="utf-8"))
    out_dir.mkdir(parents=True, exist_ok=True)

    # Use fast workbench or eevee for reliable headless still rendering
    available_engines = {e.identifier for e in bpy.types.RenderSettings.bl_rna.properties["engine"].enum_items}
    if "BLENDER_EEVEE" in available_engines:
        scene.render.engine = "BLENDER_EEVEE"
    elif "BLENDER_EEVEE_NEXT" in available_engines:
        scene.render.engine = "BLENDER_EEVEE_NEXT"
    elif "BLENDER_WORKBENCH" in available_engines:
        scene.render.engine = "BLENDER_WORKBENCH"

    scene.render.resolution_x = int(width)
    scene.render.resolution_y = int(height)
    scene.render.resolution_percentage = 100
    scene.render.image_settings.file_format = "PNG"

    pass_nodes = None
    if control_passes:
        try:
            pass_nodes = _configure_control_compositor(scene, out_dir)
        except Exception:
            pass_nodes = None

    manifest: list[dict] = []
    for shot in shots:
        sid = str(shot["shot_id"])
        f_start = int(shot["start_frame"])
        f_end = int(shot["end_frame"])
        first_png = out_dir / f"{sid}_first.png"
        last_png = out_dir / f"{sid}_last.png"

        start_pose = _camera_pose(scene, f_start)
        scene.frame_set(f_start)
        scene.render.filepath = str(first_png)
        bpy.ops.render.render(write_still=True)

        end_pose = _camera_pose(scene, f_end)
        scene.frame_set(f_end)
        scene.render.filepath = str(last_png)
        bpy.ops.render.render(write_still=True)

        entry = {
            "shot_id": sid,
            "start_frame": f_start,
            "end_frame": f_end,
            "first_frame_path": str(first_png),
            "last_frame_path": str(last_png),
            "camera_start": start_pose,
            "camera_end": end_pose,
            "control_passes": {},
        }
        if control_passes:
            # Locate depth/normal outputs if compositor produced them
            for kind in ("depth", "normal"):
                kdir = out_dir / kind
                if kdir.is_dir():
                    files = sorted(kdir.glob("*.png"))
                    if files:
                        entry["control_passes"][kind] = [str(f) for f in files[-2:]]
        manifest.append(entry)

    (out_dir / "keyframes_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")


def main() -> None:
    args = _parse_args()
    if args.mode == "markers":
        _mode_markers(Path(args.out))
    else:
        _mode_keyframes(
            Path(args.out),
            Path(args.shots_json),
            width=args.width,
            height=args.height,
            control_passes=bool(args.control_passes),
        )


if __name__ == "__main__":
    main()
