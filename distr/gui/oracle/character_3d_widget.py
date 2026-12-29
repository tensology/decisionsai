"""Character3DWidget -- native transparent PySide6 3D GLB character renderer.

Parses rigged GLB meshes directly with NumPy + Pillow + OpenCV and renders the
3D character onto a premultiplied transparent QImage (no QWebEngineView /
Chromium subprocess, avoiding macOS QPlatformAccessibility SIGTRAP crashes).
Supports natural 3D head motion, automatic eye blinking, and live 20 ms
audio-reactive ARKit/Oculus mouth morph targets.
"""

from __future__ import annotations

import io
import json
import logging
import math
import os
import struct
import time
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import cv2
import numpy as np
from PIL import Image
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QImage, QPainter
from PySide6.QtWidgets import QWidget

logger = logging.getLogger(__name__)

_CTYPE = {
    5120: np.int8,
    5121: np.uint8,
    5122: np.int16,
    5123: np.uint16,
    5125: np.uint32,
    5126: np.float32,
}
_CCOUNT = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4, "MAT4": 16}

# Morph targets we actively drive for speech, expressions, and blinking.
_ACTIVE_MORPHS = (
    "jawOpen",
    "mouthOpen",
    "viseme_aa",
    "viseme_O",
    "viseme_E",
    "viseme_I",
    "mouthFunnel",
    "mouthPucker",
    "mouthSmileLeft",
    "mouthSmileRight",
    "eyeBlinkLeft",
    "eyeBlinkRight",
    "browInnerUp",
)

# Skip lower-body meshes outside the bust camera to keep software rendering fast.
_SKIP_MESH_KEYWORDS = ("bottom", "footwear", "shoe", "leg", "pant")


@dataclass
class _MeshPart:
    name: str
    positions: np.ndarray        # (V, 3) float32
    normals: np.ndarray          # (V, 3) float32
    indices: np.ndarray          # (T, 3) int32
    tri_rgb: np.ndarray          # (T, 3) float32 in 0..1 (base color per triangle)
    tri_alpha: np.ndarray        # (T,) float32 in 0..1
    morph_deltas: Dict[str, np.ndarray]  # target_name -> (V, 3) float32
    is_head: bool = False


def _read_accessor(gltf: dict, blob: bytes, acc_idx: int) -> np.ndarray:
    acc = gltf["accessors"][acc_idx]
    bv = gltf["bufferViews"][acc["bufferView"]]
    dt = np.dtype(_CTYPE[acc["componentType"]])
    nc = _CCOUNT[acc["type"]]
    count = int(acc["count"])
    offset = int(bv.get("byteOffset", 0)) + int(acc.get("byteOffset", 0))
    elem_bytes = dt.itemsize * nc
    stride = int(bv.get("byteStride", elem_bytes))

    if stride == elem_bytes:
        arr = np.frombuffer(blob, dtype=dt, count=count * nc, offset=offset)
        return arr.reshape((count, nc)).copy() if nc > 1 else arr.copy()

    raw = np.ndarray(
        shape=(count, nc),
        dtype=dt,
        buffer=blob,
        offset=offset,
        strides=(stride, dt.itemsize),
    )
    return raw.copy() if nc > 1 else raw[:, 0].copy()


def _load_glb_parts(glb_path: str) -> Tuple[List[_MeshPart], np.ndarray, float]:
    """Load bust-relevant mesh primitives, textures, and active morph targets."""
    with open(glb_path, "rb") as fh:
        raw = fh.read()
    if len(raw) < 28 or raw[:4] != b"glTF":
        raise ValueError(f"Not a valid GLB file: {glb_path}")

    json_len, _ = struct.unpack_from("<II", raw, 12)
    gltf = json.loads(raw[20 : 20 + json_len].decode("utf-8"))
    bin_off = 20 + json_len
    bin_len, _ = struct.unpack_from("<II", raw, bin_off)
    blob = raw[bin_off + 8 : bin_off + 8 + bin_len]

    # Decode material baseColor textures once.
    mat_textures: Dict[int, np.ndarray] = {}
    mat_factors: Dict[int, Tuple[float, float, float, float]] = {}
    for mi, mat in enumerate(gltf.get("materials", [])):
        pbr = mat.get("pbrMetallicRoughness") or {}
        factor = pbr.get("baseColorFactor") or [1.0, 1.0, 1.0, 1.0]
        mat_factors[mi] = (float(factor[0]), float(factor[1]), float(factor[2]), float(factor[3]))
        bct = pbr.get("baseColorTexture")
        if bct is not None:
            try:
                tex = gltf["textures"][bct["index"]]
                img_def = gltf["images"][tex["source"]]
                bv = gltf["bufferViews"][img_def["bufferView"]]
                off = int(bv.get("byteOffset", 0))
                img_bytes = blob[off : off + int(bv["byteLength"])]
                im = Image.open(io.BytesIO(img_bytes)).convert("RGBA")
                mat_textures[mi] = np.asarray(im, dtype=np.float32) / 255.0
            except Exception:
                logger.debug("Character3DWidget: skipped texture for material %d", mi, exc_info=True)

    parts: List[_MeshPart] = []
    head_bounds: List[np.ndarray] = []

    for mesh in gltf.get("meshes", []):
        mname = str(mesh.get("name") or "")
        lower_name = mname.lower()
        if any(kw in lower_name for kw in _SKIP_MESH_KEYWORDS):
            continue

        target_names: List[str] = list((mesh.get("extras") or {}).get("targetNames") or [])
        is_head = any(k in lower_name for k in ("head", "eye", "teeth", "hair", "glass", "face"))

        for prim in mesh.get("primitives", []):
            attrs = prim.get("attributes") or {}
            if "POSITION" not in attrs:
                continue
            pos = _read_accessor(gltf, blob, attrs["POSITION"]).astype(np.float32)
            if "NORMAL" in attrs:
                nrm = _read_accessor(gltf, blob, attrs["NORMAL"]).astype(np.float32)
            else:
                nrm = np.tile(np.array([[0.0, 0.0, 1.0]], dtype=np.float32), (len(pos), 1))

            if "indices" in prim:
                idx = _read_accessor(gltf, blob, prim["indices"]).astype(np.int32).reshape(-1, 3)
            else:
                idx = np.arange(len(pos) - (len(pos) % 3), dtype=np.int32).reshape(-1, 3)

            # Sample base color per triangle from UV centroid.
            mat_idx = prim.get("material", -1)
            fr, fg, fb, fa = mat_factors.get(mat_idx, (0.85, 0.85, 0.88, 1.0))
            tex = mat_textures.get(mat_idx)
            if tex is not None and "TEXCOORD_0" in attrs:
                uv = _read_accessor(gltf, blob, attrs["TEXCOORD_0"]).astype(np.float32)
                tri_uv = (uv[idx[:, 0]] + uv[idx[:, 1]] + uv[idx[:, 2]]) / 3.0
                th, tw = tex.shape[:2]
                u = np.clip((tri_uv[:, 0] % 1.0) * (tw - 1), 0, tw - 1).astype(np.int32)
                v = np.clip((tri_uv[:, 1] % 1.0) * (th - 1), 0, th - 1).astype(np.int32)
                sampled = tex[v, u]
                tri_rgb = np.clip(sampled[:, :3] * np.array([fr, fg, fb], dtype=np.float32), 0.0, 1.0)
                tri_alpha = np.clip(sampled[:, 3] * fa, 0.0, 1.0)
            else:
                tri_rgb = np.tile(np.array([[fr, fg, fb]], dtype=np.float32), (len(idx), 1))
                tri_alpha = np.full(len(idx), fa, dtype=np.float32)

            # Load only the morph targets we drive.
            morph_deltas: Dict[str, np.ndarray] = {}
            for ti, targ in enumerate(prim.get("targets") or []):
                tname = target_names[ti] if ti < len(target_names) else ""
                if tname in _ACTIVE_MORPHS and "POSITION" in targ:
                    morph_deltas[tname] = _read_accessor(gltf, blob, targ["POSITION"]).astype(np.float32)

            if is_head and "head" in lower_name:
                head_bounds.append(pos)

            parts.append(
                _MeshPart(
                    name=mname,
                    positions=pos,
                    normals=nrm,
                    indices=idx,
                    tri_rgb=tri_rgb,
                    tri_alpha=tri_alpha,
                    morph_deltas=morph_deltas,
                    is_head=is_head,
                )
            )

    if head_bounds:
        hb = np.concatenate(head_bounds, axis=0)
        h_min, h_max = hb.min(axis=0), hb.max(axis=0)
        center = np.array(
            [
                float((h_min[0] + h_max[0]) * 0.5),
                float(h_min[1] + (h_max[1] - h_min[1]) * 0.42),
                float((h_min[2] + h_max[2]) * 0.5),
            ],
            dtype=np.float32,
        )
        head_h = float(max(0.18, h_max[1] - h_min[1]))
    elif parts:
        all_p = np.concatenate([p.positions for p in parts], axis=0)
        p_min, p_max = all_p.min(axis=0), all_p.max(axis=0)
        center = ((p_min + p_max) * 0.5).astype(np.float32)
        head_h = float(max(0.25, (p_max[1] - p_min[1]) * 0.25))
    else:
        center = np.array([0.0, 1.55, 0.0], dtype=np.float32)
        head_h = 0.28

    return parts, center, head_h


class Character3DWidget(QWidget):
    """Native transparent desktop 3D character renderer mounted inside OracleWindow."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

        self._parts: List[_MeshPart] = []
        self._center = np.array([0.0, 1.55, 0.0], dtype=np.float32)
        self._head_h = 0.28
        self._model_path: Optional[str] = None
        self._hook_state: str = "idle"

        # Audio / lip-sync state
        self._rms = 0.0
        self._bass = 0.0
        self._mid = 0.0
        self._treble = 0.0
        self._smooth_rms = 0.0
        self._smooth_jaw = 0.0
        self._smooth_funnel = 0.0
        self._smooth_smile = 0.0
        self._last_audio_at = 0.0

        # Blink state
        self._start_time = time.monotonic()
        self._next_blink_at = self._start_time + 2.6
        self._blink_started_at = -1.0

        self._frame_image: Optional[QImage] = None
        self._timer = QTimer(self)
        self._timer.setInterval(33)  # ~30 FPS
        self._timer.timeout.connect(self._on_tick)

    def load_model(self, glb_path: str) -> None:
        if not glb_path or not os.path.isfile(glb_path):
            logger.warning("Character3DWidget: model not found at %s", glb_path)
            return
        abs_path = os.path.abspath(glb_path)
        if abs_path == self._model_path and self._parts:
            if not self._timer.isActive():
                self._timer.start()
            return
        try:
            parts, center, head_h = _load_glb_parts(abs_path)
            self._parts = parts
            self._center = center
            self._head_h = head_h
            self._model_path = abs_path
            self._render_frame()
            self.update()
            if not self._timer.isActive():
                self._timer.start()
            logger.info("Character3DWidget: loaded %d mesh parts from %s", len(parts), os.path.basename(abs_path))
        except Exception:
            logger.exception("Character3DWidget: failed to load %s", abs_path)

    def set_hook_state(self, hook: str) -> None:
        self._hook_state = str(hook or "idle")
        if self._hook_state not in ("talking", "tts_response"):
            self._rms = self._bass = self._mid = self._treble = 0.0

    def push_tts_levels(
        self,
        levels: Sequence[float] | Iterable[float],
        bands: Sequence[Sequence[float]] | None = None,
        hop_ms: int = 20,
        play_at: float | None = None,
    ) -> None:
        lvls = list(levels) if levels else []
        if not lvls:
            return
        rms = max(0.0, min(1.0, float(lvls[-1])))
        if bands:
            b = list(bands)[-1]
            bass = max(0.0, min(1.0, float(b[0]))) if len(b) > 0 else rms * 0.9
            mid = max(0.0, min(1.0, float(b[1]))) if len(b) > 1 else rms
            treble = max(0.0, min(1.0, float(b[2]))) if len(b) > 2 else rms * 0.75
        else:
            bass, mid, treble = rms * 0.9, rms, rms * 0.75
        self._rms = rms
        self._bass = bass
        self._mid = mid
        self._treble = treble
        self._last_audio_at = time.monotonic()

    def reset_audio(self) -> None:
        self._rms = self._bass = self._mid = self._treble = 0.0

    def stop(self) -> None:
        self._timer.stop()
        self.reset_audio()

    def _on_tick(self) -> None:
        if not self._parts:
            return
        self._render_frame()
        self.update()

    def _compute_morph_weights(self, now: float) -> Dict[str, float]:
        t = now - self._start_time
        # Decay audio if no fresh batch arrived in the last 160 ms.
        if (now - self._last_audio_at) > 0.16:
            self._rms *= 0.72
            self._bass *= 0.72
            self._mid *= 0.72
            self._treble *= 0.72

        self._smooth_rms += (self._rms - self._smooth_rms) * 0.42
        jaw_target = min(0.88, self._smooth_rms * 1.15)
        funnel_target = min(0.65, self._bass * 0.75) if self._smooth_rms > 0.06 else 0.0
        smile_target = (0.14 + min(0.35, self._treble * 0.45)) if self._smooth_rms > 0.06 else 0.10

        self._smooth_jaw += (jaw_target - self._smooth_jaw) * 0.45
        self._smooth_funnel += (funnel_target - self._smooth_funnel) * 0.35
        self._smooth_smile += (smile_target - self._smooth_smile) * 0.25

        # Natural eye blink every 3.0-5.2 seconds
        blink = 0.0
        if self._blink_started_at < 0 and now >= self._next_blink_at:
            self._blink_started_at = now
        if self._blink_started_at >= 0:
            bt = now - self._blink_started_at
            dur = 0.16
            if bt >= dur:
                self._blink_started_at = -1.0
                self._next_blink_at = now + 3.0 + (math.sin(t * 7.13) * 0.5 + 0.5) * 2.2
            else:
                blink = math.sin((bt / dur) * math.pi)

        jaw = self._smooth_jaw
        return {
            "jawOpen": jaw * 0.62,
            "mouthOpen": jaw * 0.22,
            "viseme_aa": jaw * 0.22,
            "viseme_O": self._smooth_funnel * 0.45,
            "viseme_E": min(0.35, self._mid * 0.35) if jaw > 0.08 else 0.0,
            "mouthFunnel": self._smooth_funnel * 0.45,
            "mouthPucker": self._smooth_funnel * 0.20,
            "mouthSmileLeft": self._smooth_smile,
            "mouthSmileRight": self._smooth_smile,
            "eyeBlinkLeft": blink,
            "eyeBlinkRight": blink,
            "browInnerUp": min(0.28, jaw * 0.28),
        }

    def render_rgba_array(self, size: int = 240, now: Optional[float] = None) -> np.ndarray:
        """Render the 3D character into a (size, size, 4) uint8 RGBA array."""
        if now is None:
            now = time.monotonic()
        size = max(64, min(360, int(size)))
        canvas = np.zeros((size, size, 4), dtype=np.uint8)
        if not self._parts:
            return canvas

        t = now - self._start_time
        weights = self._compute_morph_weights(now)

        # Gentle 3D head/bust sway + nod
        speaking_boost = 1.0 + self._smooth_rms * 1.4
        yaw = math.sin(t * 0.75) * 0.09 * speaking_boost
        pitch = math.sin(t * 1.15) * 0.035 * speaking_boost - 0.02
        bob_y = math.sin(t * 1.6) * 0.003

        cy, sy = math.cos(yaw), math.sin(yaw)
        cp, sp = math.cos(pitch), math.sin(pitch)
        rot_y = np.array([[cy, 0.0, sy], [0.0, 1.0, 0.0], [-sy, 0.0, cy]], dtype=np.float32)
        rot_x = np.array([[1.0, 0.0, 0.0], [0.0, cp, -sp], [0.0, sp, cp]], dtype=np.float32)
        rot = rot_y @ rot_x

        # Perspective camera centered on head & upper shoulders
        cam_dist = self._head_h * 2.75
        focal = size * 1.72
        cx = size * 0.5
        cy_px = size * 0.50
        pivot = self._center + np.array([0.0, bob_y, 0.0], dtype=np.float32)

        # 3-point studio lighting directions (normalized)
        key_dir = np.array([0.42, 0.55, 0.72], dtype=np.float32)
        key_dir /= np.linalg.norm(key_dir)
        fill_dir = np.array([-0.65, 0.25, 0.72], dtype=np.float32)
        fill_dir /= np.linalg.norm(fill_dir)
        rim_dir = np.array([0.0, 0.60, -0.80], dtype=np.float32)
        rim_dir /= np.linalg.norm(rim_dir)

        all_pts2d: List[np.ndarray] = []
        all_depths: List[np.ndarray] = []
        all_colors: List[np.ndarray] = []

        for part in self._parts:
            pos = part.positions
            if part.morph_deltas:
                pos = pos.copy()
                for mname, delta in part.morph_deltas.items():
                    w = weights.get(mname, 0.0)
                    if w > 1e-4:
                        pos += delta * w

            rel = pos - pivot
            p_rot = rel @ rot.T
            n_rot = part.normals @ rot.T

            z_cam = cam_dist - p_rot[:, 2]
            inv_z = focal / np.maximum(0.05, z_cam)
            sx = cx + p_rot[:, 0] * inv_z
            sy_p = cy_px - p_rot[:, 1] * inv_z

            idx = part.indices
            v0, v1, v2 = idx[:, 0], idx[:, 1], idx[:, 2]

            # Backface culling in screen space (2D cross product)
            ax = sx[v1] - sx[v0]
            ay = sy_p[v1] - sy_p[v0]
            bx = sx[v2] - sx[v0]
            by = sy_p[v2] - sy_p[v0]
            cross = ax * by - ay * bx
            front = (cross < 0.0) & (part.tri_alpha > 0.15)
            if not np.any(front):
                continue

            fv0, fv1, fv2 = v0[front], v1[front], v2[front]
            # Cull triangles completely outside viewport
            min_x = np.minimum(np.minimum(sx[fv0], sx[fv1]), sx[fv2])
            max_x = np.maximum(np.maximum(sx[fv0], sx[fv1]), sx[fv2])
            min_y = np.minimum(np.minimum(sy_p[fv0], sy_p[fv1]), sy_p[fv2])
            max_y = np.maximum(np.maximum(sy_p[fv0], sy_p[fv1]), sy_p[fv2])
            vis = (max_x >= 0) & (min_x < size) & (max_y >= 0) & (min_y < size)
            if not np.any(vis):
                continue

            fv0, fv1, fv2 = fv0[vis], fv1[vis], fv2[vis]
            # Mean normal & depth per visible triangle
            tn = (n_rot[fv0] + n_rot[fv1] + n_rot[fv2])
            tn_len = np.linalg.norm(tn, axis=1, keepdims=True)
            tn = tn / np.maximum(1e-5, tn_len)

            ndotl_key = np.clip(tn @ key_dir, 0.0, 1.0)
            ndotl_fill = np.clip(tn @ fill_dir, 0.0, 1.0)
            ndotl_rim = np.clip(tn @ rim_dir, 0.0, 1.0)
            light = (0.36 + 0.62 * ndotl_key + 0.24 * ndotl_fill + 0.16 * ndotl_rim)[:, None]

            base_rgb = part.tri_rgb[front][vis]
            lit_rgb = np.clip(base_rgb * light, 0.0, 1.0)
            lit_a = part.tri_alpha[front][vis]
            rgba = np.empty((len(fv0), 4), dtype=np.uint8)
            rgba[:, :3] = (lit_rgb * 255.0).astype(np.uint8)
            rgba[:, 3] = (lit_a * 255.0).astype(np.uint8)

            depth = (z_cam[fv0] + z_cam[fv1] + z_cam[fv2]) * (1.0 / 3.0)
            pts = np.stack(
                [
                    np.stack([sx[fv0], sy_p[fv0]], axis=-1),
                    np.stack([sx[fv1], sy_p[fv1]], axis=-1),
                    np.stack([sx[fv2], sy_p[fv2]], axis=-1),
                ],
                axis=1,
            ).astype(np.int32)

            all_pts2d.append(pts)
            all_depths.append(depth)
            all_colors.append(rgba)

        if not all_pts2d:
            return canvas

        pts_cat = np.concatenate(all_pts2d, axis=0)
        depths_cat = np.concatenate(all_depths, axis=0)
        colors_cat = np.concatenate(all_colors, axis=0)

        # Painter's algorithm: draw farthest triangles first
        order = np.argsort(-depths_cat)
        pts_sorted = pts_cat[order]
        cols_sorted = colors_cat[order]

        for tri, col in zip(pts_sorted, cols_sorted):
            cv2.fillConvexPoly(
                canvas,
                tri,
                (int(col[0]), int(col[1]), int(col[2]), int(col[3])),
                lineType=cv2.LINE_AA,
            )

        return canvas

    def _render_frame(self) -> None:
        side = max(96, min(280, max(self.width(), self.height(), 220)))
        rgba = self.render_rgba_array(size=side)
        # Premultiply RGB by alpha for crisp borderless macOS compositing
        alpha = rgba[:, :, 3:4].astype(np.uint16)
        premul = rgba.copy()
        premul[:, :, :3] = ((rgba[:, :, :3].astype(np.uint16) * alpha + 127) // 255).astype(np.uint8)
        self._frame_image = QImage(
            premul.data,
            side,
            side,
            side * 4,
            QImage.Format.Format_RGBA8888_Premultiplied,
        ).copy()

    def paintEvent(self, event) -> None:
        if self._frame_image is None or self._frame_image.isNull():
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        painter.drawImage(self.rect(), self._frame_image)
        painter.end()
