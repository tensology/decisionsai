"""Headless Blender 4.x/5.x runner for inspection, 3D previz, flow diagrams, and keyframe export.

Invoked via:
    Blender --background --factory-startup --python blender_previz_runner.py -- --mode ...
(For opening user .blend files or rerendering, omit --factory-startup or open_mainfile directly.)
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from pathlib import Path

import bpy
from mathutils import Vector


def _parse_args() -> argparse.Namespace:
    argv = sys.argv[sys.argv.index("--") + 1 :] if "--" in sys.argv else []
    parser = argparse.ArgumentParser(description="DecisionsAI Blender Previz Runner")
    parser.add_argument("--mode", required=True, choices=["inspect", "render", "rerender", "keyframes", "overlay"])
    parser.add_argument("--blend", default="")
    parser.add_argument("--spec", default="")
    parser.add_argument("--out-dir", default="")
    parser.add_argument("--out", default="")
    return parser.parse_args(argv)


def _world_bounds_of(obj: bpy.types.Object) -> tuple[Vector, Vector] | None:
    if obj.type in {"MESH", "CURVE", "SURFACE", "META", "FONT"} and hasattr(obj, "bound_box") and obj.bound_box:
        corners = [obj.matrix_world @ Vector(corner) for corner in obj.bound_box]
        xs = [c.x for c in corners]
        ys = [c.y for c in corners]
        zs = [c.z for c in corners]
        return Vector((min(xs), min(ys), min(zs))), Vector((max(xs), max(ys), max(zs)))
    pos = obj.matrix_world.translation.copy()
    return pos - Vector((0.25, 0.25, 0.25)), pos + Vector((0.25, 0.25, 0.25))


def _collect_manifest(blend_path: Path | None) -> dict:
    scene = bpy.context.scene
    notable = []
    cameras = []
    min_pt = Vector((1e9, 1e9, 1e9))
    max_pt = Vector((-1e9, -1e9, -1e9))
    found_geo = False

    # Detect repetitive particle/clutter series (e.g. Dust_0..150, Spark_0..99)
    prefix_counts: dict[str, int] = {}
    for obj in bpy.data.objects:
        m = re.match(r"^(.+?)_\d+$", obj.name)
        if m:
            prefix = m.group(1)
            prefix_counts[prefix] = prefix_counts.get(prefix, 0) + 1
    swarm_prefixes = {k for k, v in prefix_counts.items() if v > 8}

    prev_frame = int(scene.frame_current)
    sample_frames = []
    f_start = int(scene.frame_start)
    f_end = max(f_start, int(scene.frame_end))
    if f_end > f_start:
        sample_frames = sorted({f_start + int(round((f_end - f_start) * i / 5.0)) for i in range(6)})

    def _has_anim(obj: bpy.types.Object) -> bool:
        ad = getattr(obj, "animation_data", None)
        return bool(ad and (ad.action or ad.drivers))

    def _best_active_center(obj: bpy.types.Object, current_center: Vector) -> Vector:
        if not sample_frames or (abs(current_center.z) <= 6.0 and current_center.length <= 16.0):
            return current_center
        best = current_center
        best_dist = current_center.length
        for fr in sample_frames:
            scene.frame_set(fr)
            bpy.context.view_layer.update()
            b = _world_bounds_of(obj)
            if b is None:
                continue
            c = (b[0] + b[1]) * 0.5
            if c.length < best_dist:
                best_dist = c.length
                best = c
        return best

    for obj in bpy.data.objects:
        if obj.name.startswith("Previz"):
            continue
        is_swarm = False
        m = re.match(r"^(.+?)_\d+$", obj.name)
        if m and m.group(1) in swarm_prefixes:
            is_swarm = True

        if obj.type == "CAMERA":
            lens = float(getattr(obj.data, "lens", 35.0) or 35.0)
            cameras.append({
                "name": obj.name,
                "location": [round(float(v), 3) for v in obj.matrix_world.translation],
                "lens": round(lens, 2),
                "has_animation": _has_anim(obj),
            })
            continue
        if obj.type in {"LIGHT", "SPEAKER", "LIGHT_PROBE"}:
            continue
        b = _world_bounds_of(obj)
        if b is None:
            continue
        lo, hi = b
        size = hi - lo
        vol = max(0.001, float(size.x) * float(size.y) * float(size.z))
        # Ignore giant backdrop domes (> 250m) when computing stage bounds
        if max(size.x, size.y, size.z) < 250.0 and not is_swarm:
            min_pt.x = min(min_pt.x, lo.x)
            min_pt.y = min(min_pt.y, lo.y)
            min_pt.z = min(min_pt.z, lo.z)
            max_pt.x = max(max_pt.x, hi.x)
            max_pt.y = max(max_pt.y, hi.y)
            max_pt.z = max(max_pt.z, hi.z)
            found_geo = True

        center = (lo + hi) * 0.5
        anim_flag = _has_anim(obj)
        if anim_flag and not is_swarm:
            center = _best_active_center(obj, center)

        cols = [c.name for c in getattr(obj, "users_collection", []) if c]
        type_rank = 3 if obj.type in {"MESH", "FONT", "CURVE"} else 2
        if "Root" in obj.name or "Text" in obj.name or "Oracle" in obj.name or "Hero" in obj.name:
            type_rank += 2
        notable.append({
            "name": obj.name,
            "type": obj.type,
            "center": [round(float(center.x), 3), round(float(center.y), 3), round(float(center.z), 3)],
            "size": [round(float(size.x), 3), round(float(size.y), 3), round(float(size.z), 3)],
            "collection": cols[0] if cols else "",
            "has_animation": anim_flag,
            "_score": (0 if is_swarm else 1, type_rank, min(vol, 1000.0)),
        })

    if sample_frames:
        scene.frame_set(prev_frame)
        bpy.context.view_layer.update()

    if not found_geo:
        min_pt = Vector((-5.0, -4.0, 0.0))
        max_pt = Vector((5.0, 4.0, 3.0))

    center = (min_pt + max_pt) * 0.5
    span = max_pt - min_pt
    radius = max(3.5, min(60.0, float(span.length) * 0.55))

    notable.sort(key=lambda item: item["_score"], reverse=True)
    cleaned_objects = [{k: v for k, v in item.items() if k != "_score"} for item in notable[:60]]

    active_cam_name = scene.camera.name if scene.camera else (cameras[0]["name"] if cameras else None)
    active_cam_anim = any(c["name"] == active_cam_name and c.get("has_animation") for c in cameras)

    return {
        "mode": "blend" if blend_path else "generated_3d",
        "blend_name": blend_path.name if blend_path else None,
        "object_count": len(bpy.data.objects),
        "objects": cleaned_objects,
        "cameras": cameras,
        "active_camera": active_cam_name,
        "active_camera_animated": bool(active_cam_anim),
        "bounds": {
            "min": [round(float(v), 3) for v in min_pt],
            "max": [round(float(v), 3) for v in max_pt],
            "center": [round(float(v), 3) for v in center],
            "radius": round(radius, 3),
        },
        "frame_range": [int(f_start), int(f_end)],
    }


def _configure_engine(scene: bpy.types.Scene, engine: str) -> None:
    if engine == "eevee":
        for engine_id in ("BLENDER_EEVEE", "BLENDER_EEVEE_NEXT"):
            try:
                scene.render.engine = engine_id
                break
            except TypeError:
                continue
        if hasattr(scene, "eevee") and hasattr(scene.eevee, "taa_render_samples"):
            scene.eevee.taa_render_samples = 8
        if hasattr(scene, "view_settings"):
            for vt in ("AgX", "Filmic"):
                try:
                    scene.view_settings.view_transform = vt
                    break
                except TypeError:
                    continue
        return

    scene.render.engine = "BLENDER_WORKBENCH"
    shading = getattr(getattr(scene, "display", None), "shading", None)
    if shading:
        for attr, val in (("light", "STUDIO"), ("color_type", "MATERIAL"), ("show_shadows", True)):
            if hasattr(shading, attr):
                try:
                    setattr(shading, attr, val)
                except Exception:
                    pass


def _normalize_rendered_mp4(out_dir: Path, target_mp4: Path) -> None:
    if target_mp4.is_file() and target_mp4.stat().st_size > 0:
        return
    candidates = sorted(
        (p for p in out_dir.glob("*.mp4") if p.name not in {"previz.mp4", target_mp4.name}),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if candidates:
        candidates[0].replace(target_mp4)
        return
    raise RuntimeError(f"Blender finished rendering without producing {target_mp4.name}.")


def _configure_video_output(scene: bpy.types.Scene, out_mp4: Path, *, width: int, height: int, fps: int, frame_end: int) -> None:
    scene.render.resolution_x = int(width)
    scene.render.resolution_y = int(height)
    scene.render.resolution_percentage = 100
    scene.render.fps = int(fps)
    scene.render.fps_base = 1.0
    scene.frame_start = 1
    scene.frame_end = max(1, int(frame_end))
    scene.render.use_file_extension = True
    scene.render.filepath = str(out_mp4.with_suffix(""))
    if hasattr(scene.render.image_settings, "media_type"):
        scene.render.image_settings.media_type = "VIDEO"
    scene.render.image_settings.file_format = "FFMPEG"
    scene.render.ffmpeg.format = "MPEG4"
    scene.render.ffmpeg.codec = "H264"
    scene.render.ffmpeg.constant_rate_factor = "MEDIUM"
    scene.render.ffmpeg.audio_codec = "NONE"


def _ensure_collection(name: str, *, clear: bool = True) -> bpy.types.Collection:
    scene = bpy.context.scene
    col = bpy.data.collections.get(name)
    if col and clear:
        for obj in list(col.objects):
            bpy.data.objects.remove(obj, do_unlink=True)
    if not col:
        col = bpy.data.collections.new(name)
        scene.collection.children.link(col)
    return col


def _link_only(obj: bpy.types.Object, col: bpy.types.Collection) -> None:
    for existing in list(obj.users_collection):
        existing.objects.unlink(obj)
    col.objects.link(obj)


def _make_pbr_material(
    name: str,
    rgba: tuple[float, float, float, float],
    *,
    style: str = "matte",
    roughness: float = 0.5,
    emission_strength: float = 0.0,
    alpha: float = 1.0,
) -> bpy.types.Material:
    mat = bpy.data.materials.new(name=name)
    mat.use_nodes = True
    nt = mat.node_tree
    bsdf = next((n for n in nt.nodes if n.type == "BSDF_PRINCIPLED"), None)
    if bsdf is None:
        bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")

    s = str(style or "matte").lower()
    col = (float(rgba[0]), float(rgba[1]), float(rgba[2]), 1.0)
    bsdf.inputs["Base Color"].default_value = col

    if s == "glass":
        r_val = 0.05
        a_val = max(0.18, min(0.55, float(alpha) if alpha < 0.99 else 0.28))
        if "Transmission Weight" in bsdf.inputs:
            bsdf.inputs["Transmission Weight"].default_value = 0.72
        if "Coat Weight" in bsdf.inputs:
            bsdf.inputs["Coat Weight"].default_value = 0.85
        if "Alpha" in bsdf.inputs:
            bsdf.inputs["Alpha"].default_value = a_val
        if hasattr(mat, "surface_render_method"):
            mat.surface_render_method = "BLENDED"
        elif hasattr(mat, "blend_method"):
            mat.blend_method = "BLEND"
    elif s == "metallic":
        r_val = min(0.32, float(roughness))
        if "Metallic" in bsdf.inputs:
            bsdf.inputs["Metallic"].default_value = 0.9
    elif s == "glossy":
        r_val = 0.1
        if "Coat Weight" in bsdf.inputs:
            bsdf.inputs["Coat Weight"].default_value = 0.55
    else:
        r_val = float(roughness)

    if "Roughness" in bsdf.inputs:
        bsdf.inputs["Roughness"].default_value = r_val

    em_val = float(emission_strength)
    if s == "emissive" and em_val <= 0.0:
        em_val = 4.5
    if s == "glass" and em_val <= 0.0:
        em_val = 0.25
    if em_val > 0.0 and "Emission Color" in bsdf.inputs:
        bsdf.inputs["Emission Color"].default_value = col
        if "Emission Strength" in bsdf.inputs:
            bsdf.inputs["Emission Strength"].default_value = em_val
    return mat


def _rgba(raw, default=(0.25, 0.75, 1.0, 1.0)) -> tuple[float, float, float, float]:
    if isinstance(raw, str):
        s = raw.strip().lstrip("#")
        if len(s) == 3:
            s = "".join(c * 2 for c in s)
        if len(s) in (6, 8):
            try:
                r = int(s[0:2], 16) / 255.0
                g = int(s[2:4], 16) / 255.0
                b = int(s[4:6], 16) / 255.0
                a = int(s[6:8], 16) / 255.0 if len(s) == 8 else 1.0
                return (r, g, b, a)
            except ValueError:
                return default
    if isinstance(raw, (list, tuple)) and len(raw) >= 3:
        r = max(0.0, min(1.0, float(raw[0])))
        g = max(0.0, min(1.0, float(raw[1])))
        b = max(0.0, min(1.0, float(raw[2])))
        a = max(0.0, min(1.0, float(raw[3]))) if len(raw) >= 4 else 1.0
        return (r, g, b, a)
    return default


def _shade_smooth(obj: bpy.types.Object) -> None:
    if obj and obj.type == "MESH" and obj.data and hasattr(obj.data, "polygons"):
        for poly in obj.data.polygons:
            poly.use_smooth = True


def _iter_hierarchy(root: bpy.types.Object) -> list[bpy.types.Object]:
    out = [root]
    queue = [root]
    while queue:
        cur = queue.pop(0)
        for ch in bpy.data.objects:
            if ch.parent == cur and ch not in out:
                out.append(ch)
                queue.append(ch)
    return out


def _keyframe_hierarchy_visibility(
    root: bpy.types.Object,
    vis_start_f: int | None,
    vis_until_f: int | None,
    total_frames: int,
) -> None:
    if vis_start_f is None and vis_until_f is None:
        return
    objs = _iter_hierarchy(root)
    sf = max(1, int(vis_start_f or 1))
    ef = int(vis_until_f) if vis_until_f is not None else total_frames + 1

    def _set_vis_at(frame: int, hidden: bool) -> None:
        for o in objs:
            o.hide_viewport = hidden
            o.hide_render = hidden
            o.keyframe_insert(data_path="hide_viewport", frame=frame)
            o.keyframe_insert(data_path="hide_render", frame=frame)

    if sf > 1:
        _set_vis_at(1, True)
        if sf > 2:
            _set_vis_at(sf - 1, True)
    _set_vis_at(sf, False)
    if ef <= total_frames:
        _set_vis_at(ef, False)
        _set_vis_at(ef + 1, True)


def _create_empty_root(name: str, loc: tuple[float, float, float], rot_deg: tuple[float, float, float], scale: tuple[float, float, float], col: bpy.types.Collection) -> bpy.types.Object:
    root = bpy.data.objects.new(name, None)
    root.empty_display_type = "PLAIN_AXES"
    root.empty_display_size = 0.35
    root.location = loc
    root.rotation_euler = tuple(math.radians(v) for v in rot_deg)
    root.scale = scale
    _link_only(root, col)
    return root


def _add_child_mesh(
    name: str,
    parent: bpy.types.Object,
    col: bpy.types.Collection,
    mat: bpy.types.Material,
    primitive: str,
    loc: tuple[float, float, float] = (0.0, 0.0, 0.0),
    rot_deg: tuple[float, float, float] = (0.0, 0.0, 0.0),
    scale: tuple[float, float, float] = (1.0, 1.0, 1.0),
    smooth: bool = True,
) -> bpy.types.Object:
    p = str(primitive or "cube").lower()
    if p == "sphere":
        bpy.ops.mesh.primitive_uv_sphere_add(segments=32, ring_count=16, radius=1.0, location=(0.0, 0.0, 0.0))
    elif p == "icosphere":
        bpy.ops.mesh.primitive_ico_sphere_add(subdivisions=1, radius=1.0, location=(0.0, 0.0, 0.0))
    elif p == "cylinder":
        bpy.ops.mesh.primitive_cylinder_add(vertices=28, radius=1.0, depth=2.0, location=(0.0, 0.0, 0.0))
    elif p == "cone":
        bpy.ops.mesh.primitive_cone_add(vertices=24, radius1=1.0, radius2=0.05, depth=2.0, location=(0.0, 0.0, 0.0))
    elif p == "torus":
        bpy.ops.mesh.primitive_torus_add(major_segments=48, minor_segments=14, major_radius=1.0, minor_radius=0.032, location=(0.0, 0.0, 0.0))
    elif p == "plane":
        bpy.ops.mesh.primitive_plane_add(size=2.0, location=(0.0, 0.0, 0.0))
    else:
        bpy.ops.mesh.primitive_cube_add(size=2.0, location=(0.0, 0.0, 0.0))
    obj = bpy.context.active_object
    obj.name = name
    obj.parent = parent
    obj.location = loc
    obj.rotation_euler = tuple(math.radians(v) for v in rot_deg)
    obj.scale = scale
    if mat:
        obj.data.materials.append(mat)
    if smooth and p in {"sphere", "cylinder", "cone", "torus"}:
        _shade_smooth(obj)
    _link_only(obj, col)
    return obj


def _add_poly_curve(
    name: str,
    parent: bpy.types.Object,
    col: bpy.types.Collection,
    mat: bpy.types.Material,
    points: list[tuple[float, float, float]],
    thickness: float = 0.06,
) -> bpy.types.Object:
    cdata = bpy.data.curves.new(f"{name}_Data", type="CURVE")
    cdata.dimensions = "3D"
    cdata.bevel_depth = max(0.01, float(thickness))
    cdata.bevel_resolution = 4
    spline = cdata.splines.new("POLY")
    spline.points.add(len(points) - 1)
    for i, pt in enumerate(points):
        spline.points[i].co = (float(pt[0]), float(pt[1]), float(pt[2]), 1.0)
    cobj = bpy.data.objects.new(name, cdata)
    cobj.parent = parent
    if mat:
        cobj.data.materials.append(mat)
    _link_only(cobj, col)
    return cobj


def _build_entity(entity: dict, col: bpy.types.Collection, fps: int, total_frames: int) -> None:
    name = str(entity.get("name") or "Entity").strip()
    kind = str(entity.get("kind") or "cube").lower()
    loc = tuple(float(v) for v in (entity.get("location") or [0.0, 0.0, 1.2]))
    raw_rot = entity.get("rotation_deg") or entity.get("rotation") or [0.0, 0.0, 0.0]
    rot = tuple(float(v) for v in raw_rot)
    raw_rot_end = entity.get("rotation_end_deg") or entity.get("rotation_end")
    scale = tuple(float(v) for v in (entity.get("scale") or [1.0, 1.0, 1.0]))
    primary_rgba = _rgba(entity.get("color"), (0.22, 0.76, 1.0, 1.0))
    accent_rgba = _rgba(entity.get("accent_color"), (1.0, 0.58, 0.16, 1.0))
    mat_style = str(entity.get("material") or entity.get("material_style") or "matte").lower()
    em = float(entity.get("emission_strength") or 0.0)

    root = _create_empty_root(name, loc, rot, scale, col)
    if isinstance(raw_rot_end, (list, tuple)) and len(raw_rot_end) == 3 and total_frames > 1:
        root.keyframe_insert(data_path="rotation_euler", frame=1)
        root.rotation_euler = tuple(math.radians(float(v)) for v in raw_rot_end)
        root.keyframe_insert(data_path="rotation_euler", frame=total_frames)
        root.rotation_euler = tuple(math.radians(v) for v in rot)

    if kind in {"glass_orb", "orb"}:
        shell_mat = _make_pbr_material(f"{name}_ShellMat", primary_rgba, style="glass", emission_strength=min(1.4, max(0.35, em * 0.2)), alpha=0.28)
        core_mat = _make_pbr_material(f"{name}_CoreMat", accent_rgba if entity.get("accent_color") else primary_rgba, style="emissive", emission_strength=min(5.0, max(3.0, em)))
        ring_mat = _make_pbr_material(f"{name}_RingMat", primary_rgba, style="emissive", emission_strength=min(3.2, max(2.2, em * 0.45)))
        _add_child_mesh(f"{name}_Shell", root, col, shell_mat, "sphere", scale=(1.0, 1.0, 1.0))
        _add_child_mesh(f"{name}_Core", root, col, core_mat, "sphere", scale=(0.48, 0.48, 0.48))
        _add_child_mesh(f"{name}_HaloA", root, col, ring_mat, "torus", rot_deg=(72.0, 18.0, 0.0), scale=(1.22, 1.22, 0.35))
        _add_child_mesh(f"{name}_HaloB", root, col, ring_mat, "torus", rot_deg=(115.0, -28.0, 42.0), scale=(1.12, 1.12, 0.32))

    elif kind in {"character", "mascot", "figure"}:
        body_mat = _make_pbr_material(f"{name}_BodyMat", primary_rgba, style=mat_style if mat_style != "glass" else "matte", roughness=0.55, emission_strength=max(0.15, em * 0.1))
        trim_mat = _make_pbr_material(f"{name}_TrimMat", accent_rgba, style="metallic", roughness=0.22, emission_strength=0.25)
        eye_mat = _make_pbr_material(f"{name}_EyeMat", (0.04, 0.06, 0.1, 1.0), style="glossy")
        lens_mat = _make_pbr_material(f"{name}_LensMat", (0.08, 0.52, 0.92, 1.0), style="glossy", emission_strength=1.4)

        # Torso & shoulders (front faces -Y)
        _add_child_mesh(f"{name}_Torso", root, col, body_mat, "cylinder", loc=(0.0, 0.0, -0.45), scale=(0.44, 0.32, 0.55))
        _add_child_mesh(f"{name}_ArmL", root, col, body_mat, "cylinder", loc=(-0.56, 0.0, -0.42), rot_deg=(12.0, 16.0, 0.0), scale=(0.13, 0.13, 0.42))
        _add_child_mesh(f"{name}_ArmR", root, col, body_mat, "cylinder", loc=(0.56, 0.0, -0.42), rot_deg=(12.0, -16.0, 0.0), scale=(0.13, 0.13, 0.42))
        _add_child_mesh(f"{name}_Neck", root, col, body_mat, "cylinder", loc=(0.0, -0.02, 0.25), scale=(0.24, 0.22, 0.3))
        _add_child_mesh(f"{name}_Head", root, col, body_mat, "sphere", loc=(0.0, -0.06, 0.68), scale=(0.44, 0.42, 0.46))

        ears = str(entity.get("ears") or "none").lower()
        if ears == "tall":
            # Elongated llama snout & muzzle + tall upright ears
            _add_child_mesh(f"{name}_Snout", root, col, body_mat, "sphere", loc=(0.0, -0.44, 0.56), rot_deg=(15.0, 0.0, 0.0), scale=(0.22, 0.28, 0.19))
            _add_child_mesh(f"{name}_EarL", root, col, body_mat, "cone", loc=(-0.22, 0.04, 1.24), rot_deg=(-8.0, 14.0, 0.0), scale=(0.12, 0.09, 0.28))
            _add_child_mesh(f"{name}_EarR", root, col, body_mat, "cone", loc=(0.22, 0.04, 1.24), rot_deg=(-8.0, -14.0, 0.0), scale=(0.12, 0.09, 0.28))
        elif ears == "round":
            _add_child_mesh(f"{name}_EarL", root, col, body_mat, "sphere", loc=(-0.34, 0.0, 1.06), scale=(0.14, 0.08, 0.16))
            _add_child_mesh(f"{name}_EarR", root, col, body_mat, "sphere", loc=(0.34, 0.0, 1.06), scale=(0.14, 0.08, 0.16))

        if entity.get("glasses"):
            _add_child_mesh(f"{name}_LensL", root, col, lens_mat, "cylinder", loc=(-0.18, -0.47, 0.72), rot_deg=(90.0, 0.0, 0.0), scale=(0.14, 0.12, 0.04))
            _add_child_mesh(f"{name}_LensR", root, col, lens_mat, "cylinder", loc=(0.18, -0.47, 0.72), rot_deg=(90.0, 0.0, 0.0), scale=(0.14, 0.12, 0.04))
            _add_child_mesh(f"{name}_Bridge", root, col, trim_mat, "cube", loc=(0.0, -0.48, 0.76), scale=(0.22, 0.02, 0.025))
        else:
            _add_child_mesh(f"{name}_EyeL", root, col, eye_mat, "sphere", loc=(-0.15, -0.43, 0.73), scale=(0.06, 0.05, 0.06))
            _add_child_mesh(f"{name}_EyeR", root, col, eye_mat, "sphere", loc=(0.15, -0.43, 0.73), scale=(0.06, 0.05, 0.06))

        if entity.get("headphones"):
            _add_child_mesh(f"{name}_Headband", root, col, trim_mat, "torus", loc=(0.0, -0.02, 0.72), rot_deg=(90.0, 0.0, 0.0), scale=(0.48, 0.48, 0.46))
            _add_child_mesh(f"{name}_CupL", root, col, trim_mat, "cylinder", loc=(-0.47, -0.02, 0.72), rot_deg=(0.0, 90.0, 0.0), scale=(0.17, 0.17, 0.08))
            _add_child_mesh(f"{name}_CupR", root, col, trim_mat, "cylinder", loc=(0.47, -0.02, 0.72), rot_deg=(0.0, 90.0, 0.0), scale=(0.17, 0.17, 0.08))

    elif kind in {"waveform", "ribbon"}:
        length = float(entity.get("length") or 12.0)
        amp = float(entity.get("amplitude") or 0.85)
        strands = max(1, min(4, int(entity.get("strands") or 3)))
        colors = [
            (primary_rgba, max(5.0, em)),
            (accent_rgba, max(4.5, em * 0.85)),
            ((0.92, 0.98, 1.0, 1.0), max(7.0, em * 1.15)),
            ((0.35, 0.95, 0.65, 1.0), max(4.5, em * 0.85)),
        ]
        n_pts = 56
        for s_idx in range(strands):
            c_col, c_em = colors[s_idx % len(colors)]
            smat = _make_pbr_material(f"{name}_StrandMat_{s_idx}", c_col, style="emissive", emission_strength=c_em)
            pts = []
            phase = s_idx * 1.25
            for i in range(n_pts):
                u = (i / (n_pts - 1)) - 0.5
                x = u * length
                z = math.sin(u * math.pi * 3.5 + phase) * amp + math.cos(u * math.pi * 6.0 - phase) * (amp * 0.28)
                y = math.cos(u * math.pi * 2.5 + phase) * (amp * 0.65)
                pts.append((x, y, z))
            _add_poly_curve(f"{name}_Strand_{s_idx}", root, col, smat, pts, thickness=0.028 if s_idx == 2 else 0.044)

    elif kind == "lightning":
        bolt_mat = _make_pbr_material(f"{name}_BoltMat", primary_rgba, style="emissive", emission_strength=max(12.0, em))
        fork_mat = _make_pbr_material(f"{name}_ForkMat", accent_rgba if entity.get("accent_color") else primary_rgba, style="emissive", emission_strength=max(8.0, em * 0.7))
        main_pts = [
            (-0.6, 0.1, 4.6), (-0.15, -0.1, 3.3), (-0.75, 0.15, 2.2), (0.28, -0.08, 1.15),
            (-0.35, 0.05, 0.25), (0.32, -0.05, -0.65), (-0.12, 0.0, -1.6),
        ]
        fork_a = [(-0.15, -0.1, 3.3), (-1.1, -0.25, 2.55), (-1.65, -0.15, 1.65)]
        fork_b = [(0.28, -0.08, 1.15), (1.15, 0.22, 0.35), (1.7, 0.1, -0.45)]
        _add_poly_curve(f"{name}_MainBolt", root, col, bolt_mat, main_pts, thickness=0.11)
        _add_poly_curve(f"{name}_ForkA", root, col, fork_mat, fork_a, thickness=0.065)
        _add_poly_curve(f"{name}_ForkB", root, col, fork_mat, fork_b, thickness=0.055)

    elif kind in {"shard_burst", "explosion"}:
        shard_mat = _make_pbr_material(f"{name}_ShardMat", primary_rgba, style="glass", emission_strength=min(2.8, max(1.8, em * 0.4)), alpha=0.6)
        ring_mat = _make_pbr_material(f"{name}_ShockMat", accent_rgba if entity.get("accent_color") else primary_rgba, style="emissive", emission_strength=min(3.8, max(2.6, em * 0.5)))
        for i in range(16):
            theta = (i / 16.0) * math.tau
            phi = ((i % 5) - 2) * 0.36
            dist = 1.2 + (i % 3) * 0.45
            sx = math.cos(theta) * math.cos(phi) * dist
            sy = math.sin(theta) * math.cos(phi) * dist * 0.75
            sz = math.sin(phi) * dist
            _add_child_mesh(
                f"{name}_Shard_{i}", root, col, shard_mat, "icosphere",
                loc=(sx, sy, sz), rot_deg=(i * 29.0, i * 47.0, i * 19.0),
                scale=(0.14, 0.08, 0.24), smooth=False,
            )
        _add_child_mesh(f"{name}_ShockRing_0", root, col, ring_mat, "torus", rot_deg=(88.0, 0.0, 0.0), scale=(1.8, 1.8, 0.3))
        _add_child_mesh(f"{name}_ShockRing_1", root, col, ring_mat, "torus", rot_deg=(72.0, 24.0, 15.0), scale=(1.35, 1.35, 0.25))

    elif kind in {"text_3d", "logo"}:
        text_val = str(entity.get("text") or "TITLE").strip()[:48]
        accent_val = str(entity.get("accent_text") or "").strip()[:16]
        text_mat = _make_pbr_material(f"{name}_TextMat", primary_rgba, style="emissive", emission_strength=min(2.6, max(1.6, em * 0.45)))
        tdata = bpy.data.curves.new(f"{name}_FontData", type="FONT")
        tdata.body = text_val
        tdata.align_x = "RIGHT" if accent_val else "CENTER"
        tdata.align_y = "CENTER"
        tdata.extrude = 0.14
        tdata.bevel_depth = 0.02
        tdata.size = 1.1
        tobj = bpy.data.objects.new(f"{name}_MainText", tdata)
        tobj.parent = root
        tobj.location = (0.45 if accent_val else 0.0, 0.0, 0.0)
        tobj.rotation_euler = (math.pi * 0.5, 0.0, 0.0)
        tobj.data.materials.append(text_mat)
        _link_only(tobj, col)

        if accent_val:
            badge_mat = _make_pbr_material(f"{name}_BadgeMat", accent_rgba, style="glossy", emission_strength=1.25)
            accent_txt_mat = _make_pbr_material(f"{name}_AccentTxtMat", (0.98, 0.99, 1.0, 1.0), style="emissive", emission_strength=3.6)
            bx = 1.35
            _add_child_mesh(f"{name}_BadgePlate", root, col, badge_mat, "cube", loc=(bx, 0.04, 0.0), scale=(0.68, 0.12, 0.62), smooth=False)
            adata = bpy.data.curves.new(f"{name}_AccentFontData", type="FONT")
            adata.body = accent_val
            adata.align_x = "CENTER"
            adata.align_y = "CENTER"
            adata.extrude = 0.06
            adata.size = 0.9
            aobj = bpy.data.objects.new(f"{name}_AccentText", adata)
            aobj.parent = root
            aobj.location = (bx, -0.14, 0.0)
            aobj.rotation_euler = (math.pi * 0.5, 0.0, 0.0)
            aobj.data.materials.append(accent_txt_mat)
            _link_only(aobj, col)

    elif kind == "arch":
        arch_mat = _make_pbr_material(f"{name}_Mat", primary_rgba, style=mat_style, emission_strength=em)
        _add_child_mesh(f"{name}_PillarL", root, col, arch_mat, "cube", loc=(-1.4, 0.0, 0.0), scale=(0.25, 0.25, 1.5), smooth=False)
        _add_child_mesh(f"{name}_PillarR", root, col, arch_mat, "cube", loc=(1.4, 0.0, 0.0), scale=(0.25, 0.25, 1.5), smooth=False)
        _add_child_mesh(f"{name}_Beam", root, col, arch_mat, "cube", loc=(0.0, 0.0, 1.65), scale=(1.8, 0.3, 0.25), smooth=False)

    elif kind == "pedestal":
        ped_mat = _make_pbr_material(f"{name}_Mat", primary_rgba, style=mat_style or "metallic", emission_strength=em)
        _add_child_mesh(f"{name}_Column", root, col, ped_mat, "cylinder", loc=(0.0, 0.0, 0.0), scale=(0.75, 0.75, 0.45))
        if entity.get("accent_color"):
            ring_mat = _make_pbr_material(f"{name}_Trim", accent_rgba, style="emissive", emission_strength=max(3.0, em))
            _add_child_mesh(f"{name}_TrimRing", root, col, ring_mat, "torus", loc=(0.0, 0.0, 0.42), scale=(0.78, 0.78, 0.25))

    else:
        mesh_kind = {"pillar": "cylinder", "ring": "torus"}.get(kind, kind)
        if mesh_kind not in {"sphere", "cube", "cylinder", "cone", "torus", "plane"}:
            mesh_kind = "cube"
        mat = _make_pbr_material(f"{name}_Mat", primary_rgba, style=mat_style, emission_strength=em)
        _add_child_mesh(f"{name}_Geo", root, col, mat, mesh_kind)

    vis_from = entity.get("visible_from_s")
    vis_until = entity.get("visible_until_s")
    sf = max(1, int(round(float(vis_from) * fps)) + 1) if vis_from is not None else None
    ef = max(sf or 1, int(round(float(vis_until) * fps))) if vis_until is not None else None
    _keyframe_hierarchy_visibility(root, sf, ef, total_frames)


def _aim_light_at(light_obj: bpy.types.Object, target_pt: tuple[float, float, float]) -> None:
    dx = target_pt[0] - light_obj.location.x
    dy = target_pt[1] - light_obj.location.y
    dz = target_pt[2] - light_obj.location.z
    direction = Vector((dx, dy, dz))
    if direction.length > 1e-4:
        light_obj.rotation_euler = direction.to_track_quat("-Z", "Y").to_euler()


def _build_ai_3d_scene(spec: dict) -> None:
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    blueprint = spec.get("scene_blueprint") if isinstance(spec.get("scene_blueprint"), dict) else {}
    stage = blueprint.get("stage") if isinstance(blueprint.get("stage"), dict) else {}

    world_rgb = _rgba(stage.get("world_color"), (0.015, 0.022, 0.04, 1.0))
    world = bpy.data.worlds.new("PrevizWorld")
    scene.world = world
    world.use_nodes = True
    bg = next((n for n in world.node_tree.nodes if n.type == "BACKGROUND"), None)
    if bg:
        bg.inputs["Color"].default_value = world_rgb
        bg.inputs["Strength"].default_value = 1.0

    stage_col = _ensure_collection("Previz_Stage", clear=True)
    floor_style = str(stage.get("floor_style") or "reflective_wet").lower()
    floor_rgb = _rgba(stage.get("floor_color"), (0.025, 0.032, 0.055, 1.0))

    if floor_style != "none":
        bpy.ops.mesh.primitive_plane_add(size=48.0, location=(0.0, 0.0, 0.0))
        floor = bpy.context.active_object
        floor.name = "PrevizStageFloor"
        if floor_style == "reflective_wet":
            mat = _make_pbr_material("PrevizFloorWetMat", floor_rgb, style="metallic", roughness=0.09)
            nt = mat.node_tree
            bsdf = next((n for n in nt.nodes if n.type == "BSDF_PRINCIPLED"), None)
            if bsdf:
                if "Metallic" in bsdf.inputs:
                    bsdf.inputs["Metallic"].default_value = 0.25
                if "Coat Weight" in bsdf.inputs:
                    bsdf.inputs["Coat Weight"].default_value = 0.75
                noise = nt.nodes.new("ShaderNodeTexNoise")
                noise.inputs["Scale"].default_value = 7.5
                noise.inputs["Detail"].default_value = 4.0
                ramp = nt.nodes.new("ShaderNodeMapRange")
                ramp.inputs["To Min"].default_value = 0.04
                ramp.inputs["To Max"].default_value = 0.22
                nt.links.new(noise.outputs["Fac"], ramp.inputs["Value"])
                if "Roughness" in bsdf.inputs:
                    nt.links.new(ramp.outputs["Result"], bsdf.inputs["Roughness"])
                bump = nt.nodes.new("ShaderNodeBump")
                bump.inputs["Strength"].default_value = 0.06
                nt.links.new(noise.outputs["Fac"], bump.inputs["Height"])
                if "Normal" in bsdf.inputs:
                    nt.links.new(bump.outputs["Normal"], bsdf.inputs["Normal"])
            floor.data.materials.append(mat)
        elif floor_style == "light_cyclorama":
            floor.data.materials.append(_make_pbr_material("PrevizFloorLightMat", (0.76, 0.80, 0.86, 1.0), roughness=0.65))
        elif floor_style == "studio_grid":
            floor.data.materials.append(_make_pbr_material("PrevizFloorStudioMat", floor_rgb, roughness=0.72))
            grid_mat = _make_pbr_material("StageGridMat", (0.18, 0.28, 0.42, 1.0), roughness=0.5, emission_strength=0.35)
            for offset in range(-12, 13, 4):
                bpy.ops.mesh.primitive_cube_add(size=1.0, location=(float(offset), 0.0, 0.004), scale=(0.03, 28.0, 0.008))
                bx = bpy.context.active_object
                bx.name = f"StageGridX_{offset}"
                bx.data.materials.append(grid_mat)
                _link_only(bx, stage_col)
                bpy.ops.mesh.primitive_cube_add(size=1.0, location=(0.0, float(offset), 0.004), scale=(28.0, 0.03, 0.008))
                by = bpy.context.active_object
                by.name = f"StageGridY_{offset}"
                by.data.materials.append(grid_mat)
                _link_only(by, stage_col)
        else:
            floor.data.materials.append(_make_pbr_material("PrevizFloorMatteMat", floor_rgb, roughness=0.82))
        _link_only(floor, stage_col)

    raw_lights = stage.get("lights") if isinstance(stage.get("lights"), list) else []
    if raw_lights:
        for i, ld in enumerate(raw_lights[:6]):
            if not isinstance(ld, dict):
                continue
            ltype = str(ld.get("type") or "AREA").upper()
            if ltype not in {"AREA", "POINT", "SPOT"}:
                ltype = "AREA"
            ldata = bpy.data.lights.new(name=str(ld.get("name") or f"PrevizLight_{i + 1}"), type=ltype)
            ldata.energy = max(5.0, min(5000.0, float(ld.get("energy") or 500.0)))
            col_rgb = _rgba(ld.get("color"), (1.0, 0.96, 0.92, 1.0))[:3]
            ldata.color = col_rgb
            if hasattr(ldata, "size"):
                ldata.size = max(0.25, min(15.0, float(ld.get("size") or 4.0)))
            lobj = bpy.data.objects.new(ldata.name, ldata)
            loc = ld.get("location") or [4.0, -6.0, 5.0]
            lobj.location = (float(loc[0]), float(loc[1]), float(loc[2]))
            tgt = ld.get("target") or [0.0, 0.0, 1.2]
            _aim_light_at(lobj, (float(tgt[0]), float(tgt[1]), float(tgt[2])))
            _link_only(lobj, stage_col)
    else:
        default_lights = [
            ("PrevizKeyLight", "AREA", (-5.5, -6.5, 5.5), (0.0, 0.0, 1.5), 650.0, (0.35, 0.85, 1.0), 5.0),
            ("PrevizFillLight", "AREA", (6.0, -5.0, 4.5), (0.0, 0.0, 1.5), 420.0, (1.0, 0.65, 0.35), 6.0),
            ("PrevizRimLight", "AREA", (0.0, 8.0, 6.0), (0.0, 0.0, 1.5), 550.0, (0.55, 0.88, 1.0), 7.0),
        ]
        for lname, ltype, loc, tgt, energy, col_rgb, size in default_lights:
            ldata = bpy.data.lights.new(name=lname, type=ltype)
            ldata.energy = energy
            ldata.color = col_rgb
            if hasattr(ldata, "size"):
                ldata.size = size
            lobj = bpy.data.objects.new(lname, ldata)
            lobj.location = loc
            _aim_light_at(lobj, tgt)
            _link_only(lobj, stage_col)

    fps = int(spec.get("fps") or 24)
    total_frames = max(1, int(round(float(spec.get("duration_s") or 5.0) * fps)))
    entities = blueprint.get("entities") if isinstance(blueprint.get("entities"), list) else []
    ent_col = _ensure_collection("Previz_Entities", clear=True)
    for ent in entities[:32]:
        if isinstance(ent, dict) and ent.get("name"):
            _build_entity(ent, ent_col, fps, total_frames)


def _pose_close(a, b, tol: float = 0.08) -> bool:
    try:
        return len(a) == len(b) and all(abs(float(x) - float(y)) <= tol for x, y in zip(a, b))
    except (TypeError, ValueError):
        return False


def _linearize_keys(*objects) -> None:
    """Pass-through beats should not ease to a stop on every key. ponytail: Blender 4 action.fcurves; skip if the API moved."""
    try:
        for obj in objects:
            action = obj.animation_data.action if getattr(obj, "animation_data", None) else None
            for curve in getattr(action, "fcurves", None) or []:
                for key in curve.keyframe_points:
                    key.interpolation = "LINEAR"
    except Exception:
        pass


def _ensure_previz_camera(spec: dict) -> tuple[bpy.types.Object, bpy.types.Object, int]:
    scene = bpy.context.scene
    col = _ensure_collection("Previz_Rig", clear=True)

    target = bpy.data.objects.new("PrevizLookTarget", None)
    target.empty_display_type = "PLAIN_AXES"
    target.empty_display_size = 0.6
    _link_only(target, col)

    cam_data = bpy.data.cameras.new("PrevizCameraData")
    cam_data.clip_start = 0.05
    cam_data.clip_end = 1000.0
    cam = bpy.data.objects.new("PrevizCamera", cam_data)
    _link_only(cam, col)

    constraint = cam.constraints.new(type="TRACK_TO")
    constraint.target = target
    constraint.track_axis = "TRACK_NEGATIVE_Z"
    constraint.up_axis = "UP_Y"

    fps = int(spec.get("fps") or 24)
    shots = spec.get("shots") or []
    prev_end_f = 0
    total_frames = max(1, int(round(float(spec.get("duration_s") or 1.0) * fps)))

    for idx, shot in enumerate(shots):
        start_f = max(1, int(round(float(shot["start_s"]) * fps)) + 1)
        if prev_end_f >= start_f:
            start_f = prev_end_f + 1
        end_f = max(start_f, int(round(float(shot["end_s"]) * fps)))
        if idx == len(shots) - 1:
            end_f = max(end_f, total_frames)
        shot["_start_frame"] = start_f
        shot["_end_frame"] = end_f

        # Prevent drift across gaps between shots by holding previous pose right before the cut
        if idx > 0 and start_f - prev_end_f > 1:
            prev = shots[idx - 1]
            hold_f = start_f - 1
            cam.location = tuple(prev["cam_end"])
            cam.keyframe_insert(data_path="location", frame=hold_f)
            target.location = tuple(prev["target_end"])
            target.keyframe_insert(data_path="location", frame=hold_f)
            cam_data.lens = float(prev["lens_mm"])
            cam_data.keyframe_insert(data_path="lens", frame=hold_f)

        cam.location = tuple(shot["cam_start"])
        cam.keyframe_insert(data_path="location", frame=start_f)
        target.location = tuple(shot["target_start"])
        target.keyframe_insert(data_path="location", frame=start_f)
        cam_data.lens = float(shot["lens_mm"])
        cam_data.keyframe_insert(data_path="lens", frame=start_f)

        nxt = shots[idx + 1] if idx + 1 < len(shots) else None
        passes_through = bool(nxt) and _pose_close(shot.get("cam_end"), nxt.get("cam_start")) and _pose_close(shot.get("target_end"), nxt.get("target_start"))
        # A beat the next shot continues does not get an end key. That key was easing the move to a stop.
        if end_f > start_f and not passes_through:
            cam.location = tuple(shot["cam_end"])
            cam.keyframe_insert(data_path="location", frame=end_f)
            target.location = tuple(shot["target_end"])
            target.keyframe_insert(data_path="location", frame=end_f)
            cam_data.lens = float(shot["lens_mm"])
            cam_data.keyframe_insert(data_path="lens", frame=end_f)

        prev_end_f = end_f

    _linearize_keys(cam, target, cam_data)
    scene.camera = cam
    return cam, target, max(total_frames, prev_end_f)


def _install_hud_handler(spec: dict) -> None:
    shots = spec.get("shots") or []
    fps = int(spec.get("fps") or 24)
    ranges = []
    for idx, shot in enumerate(shots):
        sf = int(shot.get("_start_frame") or (int(round(float(shot["start_s"]) * fps)) + 1))
        ef = int(shot.get("_end_frame") or max(sf, int(round(float(shot["end_s"]) * fps))))
        move_label = str(shot.get("camera_move") or "static").replace("_", " ")
        lens_val = int(round(float(shot.get("lens_mm") or 35)))
        caption = str(shot.get("caption") or f"Shot {idx + 1}")[:48]
        ranges.append((sf, ef, f"S{idx + 1}: {caption}  |  {move_label}  |  {lens_val}mm"))

    bpy.app.handlers.frame_change_pre.clear()

    def _update_stamp(scene: bpy.types.Scene) -> None:
        f = int(scene.frame_current)
        note = ranges[-1][2] if ranges else ""
        for sf, ef, label in ranges:
            if sf <= f <= ef:
                note = label
                break
        scene.render.stamp_note_text = note

    bpy.app.handlers.frame_change_pre.append(_update_stamp)
    _update_stamp(bpy.context.scene)


def _apply_hud(scene: bpy.types.Scene, enabled: bool) -> None:
    r = scene.render
    r.use_stamp = bool(enabled)
    r.use_stamp_frame = bool(enabled)
    r.use_stamp_time = bool(enabled)
    r.use_stamp_lens = bool(enabled)
    r.use_stamp_note = bool(enabled)
    r.use_stamp_date = False
    r.use_stamp_camera = False
    r.use_stamp_scene = False
    r.use_stamp_filename = False
    r.use_stamp_render_time = False
    r.stamp_font_size = 18
    r.stamp_foreground = (0.95, 0.97, 1.0, 1.0)
    r.stamp_background = (0.05, 0.07, 0.13, 0.78)


def _sample_shot_poses_from_scene(scene: bpy.types.Scene, spec: dict) -> list[dict]:
    """Use active PrevizCamera / scene.camera in a blend for flow diagram sampling."""
    cam = scene.camera
    if cam is None:
        return list(spec.get("shots") or [])
    target = bpy.data.objects.get("PrevizLookTarget")
    fps = int(spec.get("fps") or scene.render.fps or 24)
    sampled = []
    for shot in spec.get("shots") or []:
        sf = max(1, int(round(float(shot["start_s"]) * fps)) + 1)
        ef = max(sf, int(round(float(shot["end_s"]) * fps)))
        scene.frame_set(sf)
        bpy.context.view_layer.update()
        cam_start = [round(float(v), 3) for v in cam.matrix_world.translation]
        if target:
            tgt_s_vec = target.matrix_world.translation
        else:
            tgt_s_vec = cam.matrix_world.translation + (cam.matrix_world.to_quaternion() @ Vector((0.0, 0.0, -5.0)))
        target_start = [round(float(v), 3) for v in tgt_s_vec]

        scene.frame_set(ef)
        bpy.context.view_layer.update()
        cam_end = [round(float(v), 3) for v in cam.matrix_world.translation]
        if target:
            tgt_e_vec = target.matrix_world.translation
        else:
            tgt_e_vec = cam.matrix_world.translation + (cam.matrix_world.to_quaternion() @ Vector((0.0, 0.0, -5.0)))
        target_end = [round(float(v), 3) for v in tgt_e_vec]

        lens_mm = round(float(getattr(cam.data, "lens", shot.get("lens_mm", 35.0)) or 35.0), 1)
        sampled.append({
            **shot,
            "cam_start": cam_start,
            "cam_end": cam_end,
            "target_start": target_start,
            "target_end": target_end,
            "lens_mm": lens_mm,
        })
    return sampled


def _render_flow_diagram(scene: bpy.types.Scene, spec_shots: list[dict], out_dir: Path) -> None:
    xs: list[float] = []
    ys: list[float] = []
    max_z = 5.0

    for obj in bpy.data.objects:
        if obj.name.startswith(("Previz_Flow", "PrevizDiagram", "PrevizStage", "StageGrid")):
            continue
        if obj.type in {"LIGHT", "CAMERA"}:
            continue
        b = _world_bounds_of(obj)
        if b is None:
            continue
        lo, hi = b
        dx, dy, dz = float(hi.x - lo.x), float(hi.y - lo.y), float(hi.z - lo.z)
        center = (lo + hi) * 0.5
        # Skip giant studio floors or parked offstage actor copies
        if max(dx, dy) > 22.0 and dz < 0.35:
            continue
        if abs(center.z) > 12.0 or center.length > 26.0:
            continue
        if max(dx, dy) < 120.0:
            xs.extend([float(lo.x), float(hi.x)])
            ys.extend([float(lo.y), float(hi.y)])
            max_z = max(max_z, float(hi.z))

    for shot in spec_shots:
        for key in ("cam_start", "cam_end", "target_start", "target_end"):
            pt = shot.get(key)
            if isinstance(pt, (list, tuple)) and len(pt) == 3:
                xs.append(float(pt[0]))
                ys.append(float(pt[1]))
                max_z = max(max_z, float(pt[2]))

    if not xs or not ys:
        xs, ys = [-6.0, 6.0], [-4.0, 4.0]

    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    cx = (min_x + max_x) * 0.5
    cy = (min_y + max_y) * 0.5
    span_x = max(6.0, max_x - min_x)
    span_y = max(4.0, max_y - min_y)
    ortho_scale = max(span_x, span_y * (16.0 / 9.0)) * 1.42

    overlay_col = _ensure_collection("Previz_Flow_Overlay", clear=True)
    overlay_col.hide_render = False

    # Draw 3D camera trajectory ribbon in world space for the top-down orthographic render
    curve_data = bpy.data.curves.new("PrevizCameraPathCurve", type="CURVE")
    curve_data.dimensions = "3D"
    curve_data.bevel_depth = max(0.04, ortho_scale * 0.0045)
    path_pts = []
    for shot in spec_shots:
        path_pts.append(shot["cam_start"])
        path_pts.append(shot["cam_end"])
    if len(path_pts) >= 2:
        spline = curve_data.splines.new("POLY")
        spline.points.add(len(path_pts) - 1)
        for i, pt in enumerate(path_pts):
            spline.points[i].co = (float(pt[0]), float(pt[1]), float(pt[2]) + 0.15, 1.0)
    curve_obj = bpy.data.objects.new("PrevizCameraPath", curve_data)
    curve_obj.data.materials.append(_make_pbr_material("PrevizPathMat", (0.28, 0.72, 1.0, 1.0), style="emissive", emission_strength=1.5))
    _link_only(curve_obj, overlay_col)

    cam_data = bpy.data.cameras.new("PrevizDiagramCamData")
    cam_data.type = "ORTHO"
    cam_data.ortho_scale = ortho_scale
    cam_data.clip_start = 0.1
    cam_data.clip_end = max(500.0, max_z + 100.0)
    dcam = bpy.data.objects.new("PrevizDiagramCam", cam_data)
    dcam.location = (cx, cy, max_z + 35.0)
    dcam.rotation_euler = (0.0, 0.0, 0.0)
    _link_only(dcam, overlay_col)

    prev_cam = scene.camera
    prev_frame = scene.frame_current
    prev_media_type = getattr(scene.render.image_settings, "media_type", None)
    prev_fmt = scene.render.image_settings.file_format
    prev_path = scene.render.filepath
    prev_stamp = scene.render.use_stamp

    raw_png = out_dir / "flow-diagram-raw.png"
    scene.camera = dcam
    scene.frame_set(1)
    scene.render.use_stamp = False
    scene.render.resolution_x = 1280
    scene.render.resolution_y = 720
    scene.render.resolution_percentage = 100
    if hasattr(scene.render.image_settings, "media_type"):
        scene.render.image_settings.media_type = "IMAGE"
    scene.render.image_settings.file_format = "PNG"
    scene.render.filepath = str(raw_png)
    bpy.ops.render.render(write_still=True)

    proj = {
        "cam_x": round(float(cx), 4),
        "cam_y": round(float(cy), 4),
        "ortho_scale": round(float(ortho_scale), 4),
        "width": 1280,
        "height": 720,
        "shots": [
            {
                "index": idx,
                "caption": shot.get("caption", f"Shot {idx + 1}"),
                "camera_move": shot.get("camera_move", "static"),
                "lens_mm": shot.get("lens_mm", 35.0),
                "target_object": shot.get("target_object", ""),
                "cam_start": shot.get("cam_start"),
                "cam_end": shot.get("cam_end"),
                "target_start": shot.get("target_start"),
                "target_end": shot.get("target_end"),
            }
            for idx, shot in enumerate(spec_shots)
        ],
    }
    (out_dir / "diagram-projection.json").write_text(json.dumps(proj, indent=2), encoding="utf-8")

    # Hide overlay from animation render while leaving it inspectable in desktop viewport
    overlay_col.hide_render = True
    dcam.hide_render = True
    scene.camera = prev_cam
    scene.frame_set(prev_frame)
    if prev_media_type is not None and hasattr(scene.render.image_settings, "media_type"):
        scene.render.image_settings.media_type = prev_media_type
    scene.render.image_settings.file_format = prev_fmt
    scene.render.filepath = prev_path
    scene.render.use_stamp = prev_stamp


def _run_inspect(args: argparse.Namespace) -> None:
    blend_path = Path(args.blend) if args.blend else None
    if blend_path and blend_path.is_file():
        bpy.ops.wm.open_mainfile(filepath=str(blend_path))
    manifest = _collect_manifest(blend_path if blend_path and blend_path.is_file() else None)
    Path(args.out).write_text(json.dumps(manifest, indent=2), encoding="utf-8")


def _set_object_color(obj: bpy.types.Object, rgb: list[float] | tuple[float, ...]) -> None:
    if len(rgb) < 3:
        return
    rgba = (float(rgb[0]), float(rgb[1]), float(rgb[2]), float(rgb[3]) if len(rgb) >= 4 else 1.0)
    targets = [item for item in _iter_hierarchy(obj) if item.data and hasattr(item.data, "materials")]
    for target in targets:
        mat_name = f"PrevizEditMat_{target.name[:32]}"
        mat = bpy.data.materials.get(mat_name) or bpy.data.materials.new(name=mat_name)
        mat.use_nodes = True
        bsdf = next((n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED"), None)
        if bsdf is None:
            bsdf = mat.node_tree.nodes.new("ShaderNodeBsdfPrincipled")
        bsdf.inputs["Base Color"].default_value = rgba
        if len(target.data.materials) == 0:
            target.data.materials.append(mat)
        else:
            target.data.materials[0] = mat


def _spawn_primitive(kind: str, loc: tuple[float, float, float]) -> bpy.types.Object:
    k = str(kind or "cube").lower()
    if k == "sphere":
        bpy.ops.mesh.primitive_uv_sphere_add(radius=0.65, location=loc)
    elif k == "cylinder":
        bpy.ops.mesh.primitive_cylinder_add(radius=0.5, depth=1.2, location=loc)
    elif k == "plane":
        bpy.ops.mesh.primitive_plane_add(size=2.0, location=loc)
    elif k == "cone":
        bpy.ops.mesh.primitive_cone_add(radius1=0.6, depth=1.2, location=loc)
    else:
        bpy.ops.mesh.primitive_cube_add(size=1.0, location=loc)
    return bpy.context.active_object


_LIGHTING_PRESETS = {
    "dark_cinematic": {"world": (0.025, 0.032, 0.055, 1.0), "energy": 0.75, "key_color": (0.88, 0.94, 1.0)},
    "bright_studio": {"world": (0.22, 0.25, 0.30, 1.0), "energy": 1.65, "key_color": (1.0, 0.99, 0.97)},
    "neon_cyan": {"world": (0.02, 0.06, 0.11, 1.0), "energy": 1.2, "key_color": (0.35, 0.88, 1.0)},
    "warm_golden": {"world": (0.09, 0.05, 0.025, 1.0), "energy": 1.35, "key_color": (1.0, 0.78, 0.48)},
    "dramatic_rim": {"world": (0.015, 0.018, 0.03, 1.0), "energy": 0.65, "key_color": (1.0, 0.92, 0.82)},
}


def _apply_scene_edits(scene: bpy.types.Scene, spec: dict) -> None:
    edits = spec.get("scene_edits")
    if not isinstance(edits, dict):
        return
    lighting = edits.get("lighting")
    if isinstance(lighting, dict):
        preset = _LIGHTING_PRESETS.get(str(lighting.get("preset") or "").lower(), {})
        energy_scale = float(lighting.get("energy_scale") or preset.get("energy") or 1.0)
        world_rgb = lighting.get("world_color") or preset.get("world")
        if world_rgb:
            if not scene.world:
                scene.world = bpy.data.worlds.new("PrevizWorld")
            scene.world.use_nodes = True
            bg = next((n for n in scene.world.node_tree.nodes if n.type == "BACKGROUND"), None)
            if bg:
                bg.inputs["Color"].default_value = (float(world_rgb[0]), float(world_rgb[1]), float(world_rgb[2]), 1.0)
        key_color = preset.get("key_color")
        for obj in bpy.data.objects:
            if obj.type == "LIGHT" and obj.data:
                obj.data.energy = max(5.0, float(obj.data.energy) * energy_scale)
                if key_color and "Key" in obj.name:
                    obj.data.color = key_color

    obj_edits = edits.get("objects")
    if not isinstance(obj_edits, list) or not obj_edits:
        return
    ai_col = _ensure_collection("Previz_AI_Objects", clear=False)
    for item in obj_edits:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        action = str(item.get("action") or "transform").lower()
        if not name:
            continue
        if action == "add_primitive":
            loc = tuple(float(v) for v in (item.get("location") or [0.0, 0.0, 1.0]))
            obj = _spawn_primitive(item.get("primitive") or "cube", loc)
            obj.name = name
            _link_only(obj, ai_col)
        else:
            obj = bpy.data.objects.get(name)
            if obj is None:
                continue
        if action == "hide":
            obj.hide_render = True
            obj.hide_viewport = True
            continue
        if action == "show":
            obj.hide_render = False
            obj.hide_viewport = False
        if item.get("location"):
            obj.location = tuple(float(v) for v in item["location"])
        if item.get("rotation_deg"):
            obj.rotation_euler = tuple(math.radians(float(v)) for v in item["rotation_deg"])
        if item.get("scale"):
            obj.scale = tuple(float(v) for v in item["scale"])
        if item.get("color"):
            _set_object_color(obj, item["color"])


def _set_hierarchy_emission(obj: bpy.types.Object, strength: float, frame: int) -> None:
    for item in _iter_hierarchy(obj):
        mats = getattr(getattr(item, "data", None), "materials", None) or []
        for mat in mats:
            if not mat or not mat.use_nodes or not mat.node_tree:
                continue
            bsdf = next((n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED"), None)
            if bsdf and "Emission Strength" in bsdf.inputs:
                bsdf.inputs["Emission Strength"].default_value = float(strength)
                bsdf.inputs["Emission Strength"].keyframe_insert(data_path="default_value", frame=frame)


def _apply_object_animations(spec: dict, total_frames: int) -> None:
    for shot in spec.get("shots") or []:
        anims = shot.get("object_animations")
        if not isinstance(anims, list) or not anims:
            continue
        sf = int(shot.get("_start_frame") or 1)
        ef = int(shot.get("_end_frame") or max(sf, sf + 1))
        for anim in anims:
            if not isinstance(anim, dict):
                continue
            obj = bpy.data.objects.get(str(anim.get("object") or "").strip())
            if obj is None:
                continue
            if "visible" in anim and isinstance(anim["visible"], bool):
                hidden = not anim["visible"]
                for item in _iter_hierarchy(obj):
                    if sf > 1 and not hidden:
                        item.hide_viewport = True
                        item.hide_render = True
                        item.keyframe_insert(data_path="hide_viewport", frame=sf - 1)
                        item.keyframe_insert(data_path="hide_render", frame=sf - 1)
                    item.hide_viewport = hidden
                    item.hide_render = hidden
                    item.keyframe_insert(data_path="hide_viewport", frame=sf)
                    item.keyframe_insert(data_path="hide_render", frame=sf)
                    item.keyframe_insert(data_path="hide_viewport", frame=ef)
                    item.keyframe_insert(data_path="hide_render", frame=ef)
            if anim.get("start_location"):
                obj.location = tuple(float(v) for v in anim["start_location"])
                obj.keyframe_insert(data_path="location", frame=sf)
            if anim.get("end_location"):
                obj.location = tuple(float(v) for v in anim["end_location"])
                obj.keyframe_insert(data_path="location", frame=ef)
            if anim.get("start_scale"):
                obj.scale = tuple(float(v) for v in anim["start_scale"])
                obj.keyframe_insert(data_path="scale", frame=sf)
            if anim.get("end_scale"):
                obj.scale = tuple(float(v) for v in anim["end_scale"])
                obj.keyframe_insert(data_path="scale", frame=ef)
            if anim.get("start_rotation_deg"):
                obj.rotation_euler = tuple(math.radians(float(v)) for v in anim["start_rotation_deg"])
                obj.keyframe_insert(data_path="rotation_euler", frame=sf)
            if anim.get("end_rotation_deg"):
                obj.rotation_euler = tuple(math.radians(float(v)) for v in anim["end_rotation_deg"])
                obj.keyframe_insert(data_path="rotation_euler", frame=ef)
            if anim.get("start_emission") is not None:
                _set_hierarchy_emission(obj, float(anim["start_emission"]), sf)
            if anim.get("end_emission") is not None:
                _set_hierarchy_emission(obj, float(anim["end_emission"]), ef)


def _run_render(args: argparse.Namespace) -> None:
    spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    blend_path = Path(args.blend) if args.blend else None

    if spec.get("scene_mode") == "blend" and blend_path and blend_path.is_file():
        bpy.ops.wm.open_mainfile(filepath=str(blend_path))
    else:
        _build_ai_3d_scene(spec)

    scene = bpy.context.scene
    _apply_scene_edits(scene, spec)
    _configure_engine(scene, spec.get("engine", "workbench"))

    fps = int(spec.get("fps") or scene.render.fps or 24)
    shots = spec.get("shots") or []
    preserve_cam = bool(spec.get("scene_mode") == "blend" and spec.get("preserve_blend_camera") and scene.camera is not None)
    if preserve_cam:
        total_frames = max(1, int(round(float(spec.get("duration_s") or 1.0) * fps)))
        for idx, shot in enumerate(shots):
            sf = max(1, int(round(float(shot["start_s"]) * fps)) + 1)
            ef = max(sf, int(round(float(shot["end_s"]) * fps)))
            if idx == len(shots) - 1:
                ef = max(ef, total_frames)
            shot["_start_frame"] = sf
            shot["_end_frame"] = ef
        diagram_shots = _sample_shot_poses_from_scene(scene, spec)
    else:
        _, _, total_frames = _ensure_previz_camera(spec)
        diagram_shots = shots

    _apply_object_animations(spec, total_frames)
    _render_flow_diagram(scene, diagram_shots, out_dir)

    _configure_video_output(
        scene,
        out_dir / "raw.mp4",
        width=int(spec.get("width", 1280)),
        height=int(spec.get("height", 720)),
        fps=fps,
        frame_end=total_frames,
    )
    _apply_hud(scene, bool(spec.get("hud", True)))
    _install_hud_handler(spec)

    scene.frame_set(1)
    saved_blend = out_dir / "scene.blend"
    bpy.ops.wm.save_as_mainfile(filepath=str(saved_blend))
    bpy.ops.render.render(animation=True)
    _normalize_rendered_mp4(out_dir, out_dir / "raw.mp4")


def _run_rerender(args: argparse.Namespace) -> None:
    spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    bpy.ops.wm.open_mainfile(filepath=str(Path(args.blend)))

    scene = bpy.context.scene
    if scene.camera is None:
        cam_obj = bpy.data.objects.get("PrevizCamera")
        if cam_obj:
            scene.camera = cam_obj
    _configure_engine(scene, spec.get("engine", "workbench"))

    sampled_shots = _sample_shot_poses_from_scene(scene, spec)
    _render_flow_diagram(scene, sampled_shots, out_dir)

    fps = int(spec.get("fps") or scene.render.fps or 24)
    total_frames = max(int(scene.frame_end), int(round(float(spec.get("duration_s") or 1.0) * fps)))
    _configure_video_output(
        scene,
        out_dir / "raw.mp4",
        width=int(spec.get("width", 1280)),
        height=int(spec.get("height", 720)),
        fps=fps,
        frame_end=total_frames,
    )
    _apply_hud(scene, bool(spec.get("hud", True)))
    _install_hud_handler(spec)

    scene.frame_set(1)
    bpy.ops.wm.save_as_mainfile(filepath=str(out_dir / "scene.blend"))
    bpy.ops.render.render(animation=True)
    _normalize_rendered_mp4(out_dir, out_dir / "raw.mp4")


def _run_keyframes(args: argparse.Namespace) -> None:
    spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    bpy.ops.wm.open_mainfile(filepath=str(Path(args.blend)))

    scene = bpy.context.scene
    if scene.camera is None:
        cam_obj = bpy.data.objects.get("PrevizCamera")
        if cam_obj:
            scene.camera = cam_obj
    _configure_engine(scene, spec.get("engine", "workbench"))
    _apply_hud(scene, False)
    scene.render.resolution_x = int(spec.get("width", 1280))
    scene.render.resolution_y = int(spec.get("height", 720))
    scene.render.resolution_percentage = 100
    if hasattr(scene.render.image_settings, "media_type"):
        scene.render.image_settings.media_type = "IMAGE"
    scene.render.image_settings.file_format = "PNG"

    fps = int(spec.get("fps") or scene.render.fps or 24)
    for shot in spec.get("shots") or []:
        key = str(shot.get("safe_shot_key") or shot.get("shot_key") or f"shot_{shot.get('index', 0)}").strip()
        sf = max(1, int(round(float(shot["start_s"]) * fps)) + 1)
        ef = max(sf, int(round(float(shot["end_s"]) * fps)))
        mid_f = max(sf, min(ef, int((sf + ef) // 2)))
        scene.frame_set(mid_f)
        scene.render.filepath = str(out_dir / f"{key}.png")
        bpy.ops.render.render(write_still=True)


def _run_overlay(args: argparse.Namespace) -> None:
    """Render an alpha-transparent 3D overlay PNG sequence (`frame_0001.png`...) for Cutroom + MP4 export."""
    spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
    out_dir = Path(args.out_dir)
    frames_dir = out_dir / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    fps = int(spec.get("fps") or 24)
    dur = max(0.2, float(spec.get("duration_s") or 4.0))
    total_frames = max(2, int(round(dur * fps)))
    blend_path = Path(args.blend) if args.blend else None

    if blend_path and blend_path.is_file():
        bpy.ops.wm.open_mainfile(filepath=str(blend_path))
        scene = bpy.context.scene
        if spec.get("transparent", True):
            for obj in list(bpy.data.objects):
                if obj.name.lower() in {"floor", "ground", "stagefloor", "previzstagefloor", "backdrop", "plane"}:
                    obj.hide_render = True
        if scene.camera is None:
            _ensure_previz_camera(spec)
    else:
        _build_ai_3d_scene(spec)
        scene = bpy.context.scene
        _, _, total_frames = _ensure_previz_camera(spec)

    _configure_engine(scene, str(spec.get("engine") or "eevee"))
    _apply_object_animations(spec, total_frames)
    _apply_hud(scene, False)

    scene.render.film_transparent = bool(spec.get("transparent", True))
    scene.render.resolution_x = max(64, int(spec.get("width", 720)))
    scene.render.resolution_y = max(64, int(spec.get("height", 720)))
    scene.render.resolution_percentage = 100
    scene.render.fps = fps
    scene.render.fps_base = 1.0
    scene.frame_start = 1
    scene.frame_end = total_frames
    scene.render.use_stamp = False
    scene.render.use_file_extension = True
    if hasattr(scene.render.image_settings, "media_type"):
        scene.render.image_settings.media_type = "IMAGE"
    scene.render.image_settings.file_format = "PNG"
    scene.render.image_settings.color_mode = "RGBA"
    scene.render.filepath = str(frames_dir / "frame_")
    scene.frame_set(1)
    bpy.ops.render.render(animation=True)


def main() -> None:
    args = _parse_args()
    if args.mode == "inspect":
        _run_inspect(args)
    elif args.mode == "render":
        _run_render(args)
    elif args.mode == "rerender":
        _run_rerender(args)
    elif args.mode == "keyframes":
        _run_keyframes(args)
    elif args.mode == "overlay":
        _run_overlay(args)


if __name__ == "__main__":
    main()
