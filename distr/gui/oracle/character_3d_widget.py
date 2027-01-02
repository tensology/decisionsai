"""Character3DWidget -- native transparent PySide6 3D GLB character renderer.

Parses rigged GLB meshes directly with NumPy + Pillow + OpenCV and renders the
3D character onto a premultiplied transparent QImage (no QWebEngineView /
Chromium subprocess, avoiding macOS QPlatformAccessibility SIGTRAP crashes).

Supports:
- Real linear-blend skeletal skinning across upper-body & arm bones
- All 14 Hayley avatar event-hook poses with smooth interpolation
- Realistic co-articulated ARKit/Oculus speech lip-sync (phoneme-aware + 3-band)
- Automatic natural eye blinking and expressive brow/gaze micro-motions
"""

from __future__ import annotations

import io
import json
import logging
import math
import os
import struct
import time
from .lip_sync import MouthMotionGraph
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import cv2
import numpy as np
from PIL import Image
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QImage, QPainter
from PySide6.QtWidgets import QWidget

logger = logging.getLogger(__name__)

try:
    from .portrait_raster import draw
except ImportError:  # Minimal installs retain the OpenCV renderer.
    draw = None

_CTYPE = {
    5120: np.int8,
    5121: np.uint8,
    5122: np.int16,
    5123: np.uint16,
    5125: np.uint32,
    5126: np.float32,
}
_CCOUNT = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4, "MAT4": 16}

# Morph targets actively driven for realistic speech, expressions, and blinking.
_ACTIVE_MORPHS = (
    "jawOpen",
    "mouthOpen",
    "mouthClose",
    "viseme_PP",
    "viseme_FF",
    "viseme_TH",
    "viseme_DD",
    "viseme_SS",
    "viseme_aa",
    "viseme_E",
    "viseme_I",
    "viseme_O",
    "viseme_U",
    "mouthFunnel",
    "mouthPucker",
    "mouthStretchLeft",
    "mouthStretchRight",
    "mouthPressLeft",
    "mouthPressRight",
    "mouthSmileLeft",
    "mouthSmileRight",
    "cheekSquintLeft",
    "cheekSquintRight",
    "eyeBlinkLeft",
    "eyeBlinkRight",
    "eyeWideLeft",
    "eyeWideRight",
    "eyeLookUpLeft",
    "eyeLookUpRight",
    "eyeLookDownLeft",
    "eyeLookDownRight",
    "eyeLookInLeft",
    "eyeLookOutRight",
    "browInnerUp",
    "browOuterUpLeft",
    "browOuterUpRight",
    "browDownLeft",
    "browDownRight",
)

# Skip lower-body meshes outside the bust camera to keep software rendering fast.
_SKIP_MESH_KEYWORDS = ("bottom", "footwear", "shoe", "leg", "pant")

# All 14 Hayley event-hook skeletal poses (local Euler XYZ delta offsets in radians
# applied on top of each bone's A-pose rest rotation).
# Calibrated axes for character.glb:
#   Arm +x = lower arm toward sides, -x = raise arm out/up
#   RightArm -z / LeftArm +z = swing arm forward in front of torso
#   RightForeArm -z / LeftForeArm +z = bend elbow up/forward; +x = angle forearm inward
HOOK_POSES: Dict[str, Dict[str, Tuple[float, float, float]]] = {
    "idle": {
        "Spine1": (0.0, 0.0, 0.0),
        "Neck": (0.0, 0.0, 0.0),
        "Head": (-0.02, 0.0, 0.0),
        "LeftArm": (0.36, 0.0, 0.06),
        "RightArm": (0.36, 0.0, -0.06),
        "LeftForeArm": (0.12, 0.0, 0.18),
        "RightForeArm": (0.12, 0.0, -0.18),
    },
    "hands_free_listening": {
        "Spine1": (0.06, 0.05, 0.0),
        "Neck": (0.03, -0.06, 0.05),
        "Head": (0.02, -0.08, 0.10),
        "LeftArm": (0.34, 0.0, 0.08),
        "RightArm": (-0.55, 0.10, -0.65),
        "LeftForeArm": (0.15, 0.0, 0.22),
        "RightForeArm": (0.85, 0.0, -1.55),
    },
    "ptt_active": {
        "Spine1": (0.08, 0.0, 0.0),
        "Neck": (0.04, 0.0, 0.0),
        "Head": (0.02, 0.0, 0.04),
        "LeftArm": (0.12, 0.0, 0.42),
        "RightArm": (0.12, 0.0, -0.42),
        "LeftForeArm": (0.45, 0.0, 1.05),
        "RightForeArm": (0.45, 0.0, -1.05),
    },
    "dictation": {
        "Spine1": (0.05, 0.04, 0.0),
        "Neck": (0.07, 0.04, -0.03),
        "Head": (0.08, 0.04, -0.03),
        "LeftArm": (0.15, 0.0, 0.50),
        "RightArm": (0.10, 0.0, -0.58),
        "LeftForeArm": (0.65, 0.0, 1.15),
        "RightForeArm": (0.75, 0.0, -1.25),
    },
    "ticket_dictation": {
        "Spine1": (0.05, -0.04, 0.0),
        "Neck": (0.05, -0.03, 0.02),
        "Head": (0.05, -0.04, 0.03),
        "LeftArm": (0.12, 0.0, 0.52),
        "RightArm": (0.08, 0.0, -0.52),
        "LeftForeArm": (0.70, 0.0, 1.20),
        "RightForeArm": (0.65, 0.0, -1.18),
    },
    "recording_action": {
        "Spine1": (0.04, 0.0, 0.0),
        "Neck": (0.02, 0.0, 0.0),
        "Head": (0.0, 0.0, 0.0),
        "LeftArm": (-0.15, 0.0, 0.52),
        "RightArm": (-0.15, 0.0, -0.52),
        "LeftForeArm": (0.65, 0.0, 1.35),
        "RightForeArm": (0.65, 0.0, -1.35),
    },
    "file_drop_success": {
        "Spine1": (-0.04, 0.0, 0.0),
        "Neck": (-0.03, 0.0, 0.0),
        "Head": (-0.05, 0.04, -0.05),
        "LeftArm": (-0.55, 0.0, 0.35),
        "RightArm": (-0.55, 0.0, -0.35),
        "LeftForeArm": (0.25, 0.0, 1.25),
        "RightForeArm": (0.25, 0.0, -1.25),
    },
    "tts_response": {
        "Spine1": (0.03, 0.0, 0.0),
        "Neck": (0.01, 0.0, 0.0),
        "Head": (-0.01, 0.0, 0.02),
        "LeftArm": (0.18, 0.0, 0.38),
        "RightArm": (0.14, 0.0, -0.42),
        "LeftForeArm": (0.42, 0.0, 0.92),
        "RightForeArm": (0.45, 0.0, -0.98),
    },
    "talking": {
        "Spine1": (0.04, 0.02, 0.0),
        "Neck": (0.01, -0.02, 0.02),
        "Head": (-0.01, 0.02, 0.03),
        "LeftArm": (0.10, 0.0, 0.45),
        "RightArm": (0.06, 0.0, -0.48),
        "LeftForeArm": (0.48, 0.0, 1.05),
        "RightForeArm": (0.50, 0.0, -1.12),
    },
    "running_action": {
        "Spine1": (0.07, 0.0, 0.0),
        "Neck": (0.05, 0.0, 0.0),
        "Head": (0.04, 0.0, 0.0),
        "LeftArm": (0.12, 0.0, 0.55),
        "RightArm": (0.12, 0.0, -0.55),
        "LeftForeArm": (0.65, 0.0, 1.18),
        "RightForeArm": (0.65, 0.0, -1.18),
    },
    "running_step_runner": {
        "Spine1": (0.05, 0.0, 0.0),
        "Neck": (0.03, 0.0, 0.0),
        "Head": (0.02, 0.0, 0.02),
        "LeftArm": (0.05, 0.0, 0.45),
        "RightArm": (0.05, 0.0, -0.45),
        "LeftForeArm": (0.45, 0.0, 1.10),
        "RightForeArm": (0.45, 0.0, -1.10),
    },
    "snippet_copied": {
        "Spine1": (-0.02, -0.04, 0.0),
        "Neck": (-0.02, 0.03, -0.04),
        "Head": (-0.04, 0.06, -0.07),
        "LeftArm": (0.34, 0.0, 0.08),
        "RightArm": (-0.35, 0.0, -0.52),
        "LeftForeArm": (0.14, 0.0, 0.20),
        "RightForeArm": (0.50, 0.0, -1.30),
    },
    "thinking": {
        "Spine1": (0.02, -0.05, 0.0),
        "Neck": (-0.03, 0.08, -0.05),
        "Head": (-0.08, 0.12, -0.09),
        "LeftArm": (0.28, 0.0, 0.42),
        "RightArm": (-0.35, 0.05, -0.68),
        "LeftForeArm": (0.70, 0.0, 0.85),
        "RightForeArm": (0.95, 0.0, -1.62),
    },
    "needs_attention": {
        "Spine1": (0.06, 0.0, 0.0),
        "Neck": (-0.02, 0.0, 0.04),
        "Head": (-0.04, 0.0, 0.06),
        "LeftArm": (0.32, 0.0, 0.08),
        "RightArm": (-0.58, 0.0, -0.58),
        "LeftForeArm": (0.14, 0.0, 0.20),
        "RightForeArm": (0.55, 0.0, -1.45),
    },
}

_POSE_BONES = ("Spine1", "Neck", "Head", "LeftArm", "RightArm", "LeftForeArm", "RightForeArm")


def _quat_to_mat3(q: Sequence[float]) -> np.ndarray:
    x, y, z, w = float(q[0]), float(q[1]), float(q[2]), float(q[3])
    n = math.sqrt(x * x + y * y + z * z + w * w)
    if n > 1e-8:
        x, y, z, w = x / n, y / n, z / n, w / n
    return np.array(
        [
            [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
            [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
            [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
        ],
        dtype=np.float32,
    )


def _euler_xyz_to_mat3(rx: float, ry: float, rz: float) -> np.ndarray:
    cx, sx = math.cos(rx), math.sin(rx)
    cy, sy = math.cos(ry), math.sin(ry)
    cz, sz = math.cos(rz), math.sin(rz)
    mx = np.array([[1.0, 0.0, 0.0], [0.0, cx, -sx], [0.0, sx, cx]], dtype=np.float32)
    my = np.array([[cy, 0.0, sy], [0.0, 1.0, 0.0], [-sy, 0.0, cy]], dtype=np.float32)
    mz = np.array([[cz, -sz, 0.0], [sz, cz, 0.0], [0.0, 0.0, 1.0]], dtype=np.float32)
    return mx @ my @ mz


@dataclass
class _SkeletonData:
    joint_names: List[str]
    name_to_joint: Dict[str, int]
    parent_joint: List[int]             # -1 if root
    rest_t: np.ndarray                  # (J, 3) float32
    rest_r: np.ndarray                  # (J, 3, 3) float32
    inv_bind: np.ndarray                # (J, 4, 4) float32


@dataclass
class _MeshPart:
    name: str
    positions: np.ndarray               # (V, 3) float32
    normals: np.ndarray                 # (V, 3) float32
    indices: np.ndarray                 # (T, 3) int32
    joints: Optional[np.ndarray]        # (V, 4) int32
    weights: Optional[np.ndarray]       # (V, 4) float32
    tri_rgb: np.ndarray                 # (T, 3) float32 in 0..1
    tri_alpha: np.ndarray               # (T,) float32 in 0..1
    morph_deltas: Dict[str, np.ndarray] # target_name -> (V, 3) float32
    uv: np.ndarray
    texture: np.ndarray
    color: np.ndarray
    knit: bool
    tint: np.ndarray
    is_head: bool = False
    rigid_joint: Optional[int] = None

    def __post_init__(self):
        # Rigid pieces such as hair share a single joint across all vertices.
        if self.weights is None or self.joints is None or not len(self.weights):
            return
        active = self.weights != 0
        if np.all(active.sum(axis=1) == 1) and np.all(self.weights[active] == 1):
            joints = self.joints[active]
            if np.all(joints == joints[0]):
                self.rigid_joint = int(joints[0])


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


def _load_glb_assets(glb_path: str) -> Tuple[List[_MeshPart], Optional[_SkeletonData], np.ndarray, float]:
    """Load bust-relevant mesh primitives, skeleton, textures, and active morph targets."""
    with open(glb_path, "rb") as fh:
        raw = fh.read()
    if len(raw) < 28 or raw[:4] != b"glTF":
        raise ValueError(f"Not a valid GLB file: {glb_path}")

    json_len, _ = struct.unpack_from("<II", raw, 12)
    gltf = json.loads(raw[20 : 20 + json_len].decode("utf-8"))
    bin_off = 20 + json_len
    bin_len, _ = struct.unpack_from("<II", raw, bin_off)
    blob = raw[bin_off + 8 : bin_off + 8 + bin_len]

    # Parse skeleton hierarchy if present
    skeleton: Optional[_SkeletonData] = None
    skins = gltf.get("skins") or []
    if skins:
        skin = skins[0]
        nodes = gltf.get("nodes") or []
        joints = list(skin.get("joints") or [])
        node_to_joint = {ni: ji for ji, ni in enumerate(joints)}
        node_parent: Dict[int, int] = {}
        for ni, nd in enumerate(nodes):
            for ch in nd.get("children") or []:
                node_parent[ch] = ni

        j_count = len(joints)
        joint_names: List[str] = []
        parent_joint: List[int] = []
        rest_t = np.zeros((j_count, 3), dtype=np.float32)
        rest_r = np.zeros((j_count, 3, 3), dtype=np.float32)
        for ji, ni in enumerate(joints):
            nd = nodes[ni]
            joint_names.append(str(nd.get("name") or f"joint_{ji}"))
            pn = node_parent.get(ni, -1)
            parent_joint.append(node_to_joint.get(pn, -1))
            t = nd.get("translation") or [0.0, 0.0, 0.0]
            rest_t[ji] = [float(t[0]), float(t[1]), float(t[2])]
            r = nd.get("rotation")
            rest_r[ji] = _quat_to_mat3(r) if r else np.eye(3, dtype=np.float32)

        if "inverseBindMatrices" in skin:
            ibm_raw = _read_accessor(gltf, blob, skin["inverseBindMatrices"]).astype(np.float32)
            # glTF MAT4 is column-major -> transpose each 4x4 to row-major
            inv_bind = ibm_raw.reshape(j_count, 4, 4).transpose(0, 2, 1).copy()
        else:
            inv_bind = np.broadcast_to(np.eye(4, dtype=np.float32), (j_count, 4, 4)).copy()

        skeleton = _SkeletonData(
            joint_names=joint_names,
            name_to_joint={nm: i for i, nm in enumerate(joint_names)},
            parent_joint=parent_joint,
            rest_t=rest_t,
            rest_r=rest_r,
            inv_bind=inv_bind,
        )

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

            joints_attr = None
            weights_attr = None
            if skeleton is not None and "JOINTS_0" in attrs and "WEIGHTS_0" in attrs:
                joints_attr = _read_accessor(gltf, blob, attrs["JOINTS_0"]).astype(np.int32)
                weights_attr = _read_accessor(gltf, blob, attrs["WEIGHTS_0"]).astype(np.float32)
                wsum = weights_attr.sum(axis=1, keepdims=True)
                weights_attr = np.where(wsum > 1e-6, weights_attr / np.maximum(1e-6, wsum), weights_attr)

            mat_idx = prim.get("material", -1)
            fr, fg, fb, fa = mat_factors.get(mat_idx, (0.85, 0.85, 0.88, 1.0))
            knit = bool((mesh.get("extras") or {}).get("knit"))
            uv = pos[:, :2].copy() if knit else np.zeros((len(pos), 2), np.float32)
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

            morph_deltas: Dict[str, np.ndarray] = {}
            for ti, targ in enumerate(prim.get("targets") or []):
                tname = target_names[ti] if ti < len(target_names) else ""
                if tname in _ACTIVE_MORPHS and "POSITION" in targ:
                    delta = _read_accessor(gltf, blob, targ["POSITION"]).astype(np.float32)
                    if np.any(delta):
                        morph_deltas[tname] = delta

            if is_head and "head" in lower_name:
                head_bounds.append(pos)

            tint = np.ones_like(pos)
            if mname == "Wolf3D_Head" and gltf.get("extras", {}).get("portrait") == "cedar":
                # Anchor the five o'clock shadow and brows in bind space.
                x, y, z = pos.T
                front = np.clip((z - .06) / .045, 0., 1.)
                beard = np.clip((1.573 + .36 * abs(x) - y) / .023, 0., 1.)
                lips = np.exp(-((y - 1.561)/.012)**2 - (x/.03)**4)
                brow = np.exp(-((y - 1.649 - .006*np.cos((abs(x)-.04)*65))/.005)**2
                              - ((abs(x)-.035)/.026)**6)
                tint -= (front * beard * (1. - lips))[:, None] * [.28, .21, .16]
                tint -= (front * brow)[:, None] * .69

            parts.append(
                _MeshPart(
                    name=mname,
                    positions=pos,
                    normals=nrm,
                    indices=idx,
                    joints=joints_attr,
                    weights=weights_attr,
                    tri_rgb=tri_rgb,
                    tri_alpha=tri_alpha,
                    morph_deltas=morph_deltas,
                    uv=uv,
                    texture=tex if tex is not None else np.ones((1, 1, 4), np.float32),
                    color=np.array([fr, fg, fb], np.float32),
                    knit=knit,
                    tint=tint,
                    is_head=is_head,
                )
            )

    if head_bounds:
        hb = np.concatenate(head_bounds, axis=0)
        h_min, h_max = hb.min(axis=0), hb.max(axis=0)
        center = np.array(
            [
                float((h_min[0] + h_max[0]) * 0.5),
                float(h_min[1] + (h_max[1] - h_min[1]) * 0.34),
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
        center = np.array([0.0, 1.52, 0.0], dtype=np.float32)
        head_h = 0.28

    return parts, skeleton, center, head_h


def _speech_morphs(state, phone):
    """Distribute a single jaw budget across the rig's overlapping vowel shapes."""
    jaw = state.openness
    wide, rounded = max(0., state.width), max(0., -state.width)
    accent = {"dental": "viseme_TH" if phone in ("θ", "ð") else "viseme_FF",
              "narrow": "viseme_SS", "parted": "viseme_DD"}.get(state.accent)
    detail = state.strength * .65 if accent else 0.
    amount = jaw * (1. - detail)
    shapes = {
        "jawOpen": jaw * .38,
        "viseme_aa": amount * (1 - wide - rounded),
        "viseme_E": amount * wide,
        "viseme_O": amount * rounded,
        "mouthFunnel": rounded * .26,
        "mouthPucker": rounded * .22,
        "mouthStretchLeft": wide * .2,
        "mouthStretchRight": wide * .2,
    }
    if accent:
        shapes[accent] = detail
    if phone in ("m", "b", "p"):
        shapes["viseme_PP"] = .7 * max(0., 1 - jaw * 6)
    return shapes


class Character3DWidget(QWidget):
    """Native transparent desktop 3D character renderer mounted inside OracleWindow."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

        self._parts: List[_MeshPart] = []
        self._skeleton: Optional[_SkeletonData] = None
        self._center = np.array([0.0, 1.52, 0.0], dtype=np.float32)
        self._head_h = 0.28
        self._model_path: Optional[str] = None
        self._hook_state: str = "idle"
        self._hook_changed_at: float = time.monotonic()

        # Smoothed skeletal Euler angles per posed bone
        self._bone_angles: Dict[str, List[float]] = {
            b: list(HOOK_POSES["idle"][b]) for b in _POSE_BONES
        }

        # Audio / phoneme lip-sync state
        self._speech = MouthMotionGraph()
        self._speech.soft_speech = True
        self._smooth_rms = 0.
        self._smooth_morphs: Dict[str, float] = {}


        # Blink state
        self._start_time = time.monotonic()
        self._last_tick_at = self._start_time
        self._next_blink_at = self._start_time + 2.6
        self._blink_started_at = -1.0

        self._frame_image: Optional[QImage] = None
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.setInterval(33)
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
            parts, skeleton, center, head_h = _load_glb_assets(abs_path)
            self._parts = parts
            self._skeleton = skeleton
            self._center = center
            self._head_h = head_h
            self._model_path = abs_path
            self._render_frame()
            self.update()
            if not self._timer.isActive():
                self._timer.start()
            logger.info(
                "Character3DWidget: loaded %d mesh parts (%d joints) from %s",
                len(parts),
                len(skeleton.joint_names) if skeleton else 0,
                os.path.basename(abs_path),
            )
        except Exception:
            logger.exception("Character3DWidget: failed to load %s", abs_path)

    def set_hook_state(self, hook: str) -> None:
        normalized = str(hook or "idle").strip().lower()
        if normalized not in HOOK_POSES:
            normalized = "idle"
        if normalized != self._hook_state:
            self._hook_state = normalized
            self._timer.setInterval(20 if normalized in ("talking", "tts_response") else 33)
            self._hook_changed_at = time.monotonic()
            if normalized not in ("talking", "tts_response"):
                self.reset_audio()

    def schedule_phones(self, start: float, phones: Sequence[Tuple[float, float, str]]) -> None:
        self._speech.schedule_phones(start, phones)

    def push_tts_levels(
        self,
        levels: Sequence[float] | Iterable[float],
        bands: Sequence[Sequence[float]] | None = None,
        hop_ms: int = 20,
        play_at: float | None = None,
    ) -> None:
        self._speech.push_levels(list(levels), bands, hop_ms, play_at)

    def reset_audio(self) -> None:
        self._speech.reset()
        self._smooth_rms = 0.
        self._smooth_morphs.clear()

    def stop(self) -> None:
        self._timer.stop()
        self.reset_audio()

    def _on_tick(self) -> None:
        if not self._parts:
            return
        self._render_frame()
        self.update()

    def _update_bone_poses(self, now: float, dt: float) -> Dict[str, Tuple[float, float, float]]:
        t = now - self._start_time
        hook = self._hook_state
        base = HOOK_POSES.get(hook, HOOK_POSES["idle"])
        blend = min(1.0, dt * 8.5)

        # Dynamic live motion overlays per hook
        dyn: Dict[str, Tuple[float, float, float]] = {b: (0.0, 0.0, 0.0) for b in _POSE_BONES}
        breath = math.sin(t * 1.55) * 0.015
        dyn["Spine1"] = (breath, math.sin(t * 0.65) * 0.02, 0.0)
        dyn["Neck"] = (math.sin(t * 0.95) * 0.02, math.sin(t * 0.6) * 0.04, 0.0)
        dyn["Head"] = (math.cos(t * 0.85) * 0.025, math.sin(t * 0.52 + 0.7) * 0.05, math.sin(t * 0.45) * 0.025)

        if hook in ("talking", "tts_response"):
            talk_energy = max(0.0, self._smooth_rms)
            nod = talk_energy * 0.09 * math.sin(t * 6.5)
            gest = talk_energy * 0.22 * math.sin(t * 4.2)
            dyn["Head"] = (nod + math.sin(t * 1.2) * 0.02, math.sin(t * 0.9) * 0.07, math.sin(t * 0.7) * 0.04)
            dyn["LeftForeArm"] = (gest * 0.4, 0.0, gest)
            dyn["RightForeArm"] = (-gest * 0.4, 0.0, -gest * 1.15)
        elif hook == "hands_free_listening":
            dyn["Head"] = (math.sin(t * 2.2) * 0.04, 0.0, math.sin(t * 1.1) * 0.03)
        elif hook == "ptt_active":
            dyn["Head"] = (math.sin(t * 2.8) * 0.035, 0.0, 0.0)
            dyn["LeftForeArm"] = (0.0, 0.0, math.sin(t * 2.0) * 0.06)
            dyn["RightForeArm"] = (0.0, 0.0, -math.sin(t * 2.0) * 0.06)
        elif hook in ("dictation", "ticket_dictation"):
            jot = math.sin(t * 9.0) * 0.08
            dyn["RightForeArm"] = (jot * 0.4, 0.0, jot)
            dyn["Head"] = (math.sin(t * 2.1) * 0.03, 0.0, 0.0)
        elif hook == "running_action":
            work = math.sin(t * 10.5) * 0.10
            dyn["LeftForeArm"] = (work * 0.5, 0.0, work)
            dyn["RightForeArm"] = (-work * 0.5, 0.0, -work)
        elif hook == "running_step_runner":
            beat = math.sin(t * 5.2) * 0.14
            dyn["LeftForeArm"] = (0.0, 0.0, beat)
            dyn["RightForeArm"] = (0.0, 0.0, beat)
        elif hook == "thinking":
            dyn["Head"] = (math.sin(t * 0.9) * 0.025, math.sin(t * 0.55) * 0.04, 0.0)
            dyn["RightForeArm"] = (0.0, 0.0, math.sin(t * 1.8) * 0.05)
        elif hook == "needs_attention":
            wave = math.sin(t * 9.5) * 0.34
            dyn["RightForeArm"] = (0.0, 0.0, wave)
            dyn["Head"] = (math.sin(t * 3.5) * 0.04, 0.0, math.sin(t * 4.5) * 0.05)
        elif hook == "file_drop_success":
            cheer = math.sin(t * 5.0) * 0.10
            dyn["LeftForeArm"] = (0.0, 0.0, cheer)
            dyn["RightForeArm"] = (0.0, 0.0, -cheer)
        elif hook == "snippet_copied":
            dyn["RightForeArm"] = (0.0, 0.0, math.sin(t * 5.5) * 0.12)

        result: Dict[str, Tuple[float, float, float]] = {}
        for b in _POSE_BONES:
            tgt = base.get(b, HOOK_POSES["idle"][b])
            d = dyn[b]
            cur = self._bone_angles[b]
            for k in range(3):
                cur[k] += ((tgt[k] + d[k]) - cur[k]) * blend
            result[b] = (cur[0], cur[1], cur[2])
        return result

    def _compute_skin_matrices(self, bone_angles: Dict[str, Tuple[float, float, float]]) -> Optional[np.ndarray]:
        skel = self._skeleton
        if skel is None:
            return None
        j_count = len(skel.joint_names)
        world = np.zeros((j_count, 4, 4), dtype=np.float32)
        for ji in range(j_count):
            name = skel.joint_names[ji]
            r = skel.rest_r[ji]
            if name in bone_angles:
                rx, ry, rz = bone_angles[name]
                r = r @ _euler_xyz_to_mat3(rx, ry, rz)
            local = np.eye(4, dtype=np.float32)
            local[:3, :3] = r
            local[:3, 3] = skel.rest_t[ji]
            pj = skel.parent_joint[ji]
            if pj >= 0 and pj < ji:
                world[ji] = world[pj] @ local
            else:
                world[ji] = local
        # Resolve any joints whose parent index > child index in a second pass
        for ji in range(j_count):
            pj = skel.parent_joint[ji]
            if pj > ji:
                name = skel.joint_names[ji]
                r = skel.rest_r[ji]
                if name in bone_angles:
                    rx, ry, rz = bone_angles[name]
                    r = r @ _euler_xyz_to_mat3(rx, ry, rz)
                local = np.eye(4, dtype=np.float32)
                local[:3, :3] = r
                local[:3, 3] = skel.rest_t[ji]
                world[ji] = world[pj] @ local
        return world @ skel.inv_bind

    def _compute_morph_weights(self, now: float, dt: float) -> Dict[str, float]:
        t = now - self._start_time
        hook = self._hook_state
        state = self._speech.advance(now)
        self._smooth_rms += (state.openness - self._smooth_rms) * min(1., dt * 12.)

        # Natural eye blink every 2.8-5.0s
        blink = 0.0
        if self._blink_started_at < 0 and now >= self._next_blink_at:
            self._blink_started_at = now
        if self._blink_started_at >= 0:
            bt = now - self._blink_started_at
            dur = 0.16
            if bt >= dur:
                self._blink_started_at = -1.0
                self._next_blink_at = now + 2.8 + (math.sin(t * 7.13) * 0.5 + 0.5) * 2.2
            else:
                blink = math.sin((bt / dur) * math.pi)

        targets: Dict[str, float] = {
            "eyeBlinkLeft": blink,
            "eyeBlinkRight": blink,
            "mouthSmileLeft": 0.10,
            "mouthSmileRight": 0.10,
        }

        # Hook-specific facial expressions
        if hook == "hands_free_listening":
            targets["browInnerUp"] = 0.25
            targets["eyeWideLeft"] = 0.18
            targets["eyeWideRight"] = 0.18
            targets["mouthSmileLeft"] = 0.18
            targets["mouthSmileRight"] = 0.18
        elif hook == "ptt_active":
            targets["browOuterUpLeft"] = 0.22
            targets["browOuterUpRight"] = 0.22
            targets["eyeWideLeft"] = 0.15
            targets["eyeWideRight"] = 0.15
        elif hook in ("dictation", "ticket_dictation"):
            targets["eyeLookDownLeft"] = 0.35
            targets["eyeLookDownRight"] = 0.35
            targets["browDownLeft"] = 0.12
            targets["browDownRight"] = 0.12
        elif hook == "recording_action":
            targets["eyeWideLeft"] = 0.22
            targets["eyeWideRight"] = 0.22
        elif hook == "file_drop_success":
            targets["mouthSmileLeft"] = 0.65
            targets["mouthSmileRight"] = 0.65
            targets["cheekSquintLeft"] = 0.45
            targets["cheekSquintRight"] = 0.45
            targets["browOuterUpLeft"] = 0.25
            targets["browOuterUpRight"] = 0.25
        elif hook == "snippet_copied":
            targets["mouthSmileLeft"] = 0.48
            targets["mouthSmileRight"] = 0.48
            targets["eyeBlinkRight"] = max(blink, 0.85 if math.sin(t * 2.2) > 0.35 else 0.0)
        elif hook == "thinking":
            targets["eyeLookUpLeft"] = 0.45
            targets["eyeLookUpRight"] = 0.45
            targets["eyeLookInLeft"] = 0.30
            targets["eyeLookOutRight"] = 0.30
            targets["browInnerUp"] = 0.28
            targets["browOuterUpLeft"] = 0.35
            targets["mouthSmileLeft"] = 0.04
            targets["mouthSmileRight"] = 0.04
            targets["mouthPressLeft"] = 0.22
            targets["mouthPressRight"] = 0.22
        elif hook == "needs_attention":
            targets["eyeWideLeft"] = 0.42
            targets["eyeWideRight"] = 0.42
            targets["browInnerUp"] = 0.45
            targets["browOuterUpLeft"] = 0.40
            targets["browOuterUpRight"] = 0.40
            targets["mouthSmileLeft"] = 0.28
            targets["mouthSmileRight"] = 0.28
        elif hook in ("running_action", "running_step_runner"):
            targets["browDownLeft"] = 0.16
            targets["browDownRight"] = 0.16
            targets["mouthSmileLeft"] = 0.14
            targets["mouthSmileRight"] = 0.14

        speech = _speech_morphs(state, self._speech.current_phone)
        targets.update(speech)

        # Smooth morph transitions so visemes co-articulate without popping
        m_blend = min(1.0, dt * 18.0)
        out: Dict[str, float] = {}
        for mname in _ACTIVE_MORPHS:
            tgt_v = targets.get(mname, 0.0)
            prev_v = self._smooth_morphs.get(mname, 0.0)
            cur_v = tgt_v if mname in speech else prev_v + (tgt_v - prev_v) * m_blend
            self._smooth_morphs[mname] = cur_v
            if cur_v > 1e-3:
                out[mname] = min(1.0, cur_v)
        return out

    def render_rgba_array(self, size: int = 240, now: Optional[float] = None) -> np.ndarray:
        """Render the posed 3D character into a (size, size, 4) uint8 RGBA array."""
        if now is None:
            now = time.monotonic()
        dt = max(0.008, min(0.08, now - self._last_tick_at))
        self._last_tick_at = now
        size = max(64, min(360, int(size)))
        output_size = size
        if draw:
            size *= 2
            depth_buffer = np.full((size, size), np.inf, np.float32)
        canvas = np.zeros((size, size, 4), dtype=np.uint8)
        if not self._parts:
            return canvas

        bone_angles = self._update_bone_poses(now, dt)
        skin_mats = self._compute_skin_matrices(bone_angles)
        weights = self._compute_morph_weights(now, dt)

        # Perspective bust camera framed to show head + shoulders + expressive hand gestures
        cam_dist = self._head_h * 3.45
        focal = size * 1.65
        cx = size * 0.5
        cy_px = size * 0.45
        pivot = self._center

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

            nrm = part.normals
            if skin_mats is not None and part.rigid_joint is not None:
                transform = skin_mats[part.rigid_joint]
                p_world = pos @ transform[:3, :3].T + transform[:3, 3]
                n_world = nrm @ transform[:3, :3].T
            elif skin_mats is not None and part.joints is not None and part.weights is not None:
                # Vectorized 4-bone Linear Blend Skinning
                j = part.joints
                w = part.weights
                m0 = skin_mats[j[:, 0]]
                m1 = skin_mats[j[:, 1]]
                m2 = skin_mats[j[:, 2]]
                m3 = skin_mats[j[:, 3]]
                m = (
                    m0 * w[:, 0:1, None]
                    + m1 * w[:, 1:2, None]
                    + m2 * w[:, 2:3, None]
                    + m3 * w[:, 3:4, None]
                )
                p_world = np.einsum("vij,vj->vi", m[:, :3, :3], pos) + m[:, :3, 3]
                n_world = np.einsum("vij,vj->vi", m[:, :3, :3], nrm)
            else:
                p_world = pos
                n_world = nrm

            rel = p_world - pivot
            z_cam = cam_dist - rel[:, 2]
            inv_z = focal / np.maximum(0.05, z_cam)
            sx = cx + rel[:, 0] * inv_z
            sy_p = cy_px - rel[:, 1] * inv_z

            idx = part.indices
            if draw:
                # Warm window light, cool reflected fill and an amber hair rim.
                light = np.array([.32, .36, .39], np.float32) + (
                    np.maximum(n_world @ key_dir, 0)[:, None] * [.85, .68, .52]
                    + np.maximum(n_world @ fill_dir, 0)[:, None] * [.17, .23, .23]
                    + np.maximum(n_world @ rim_dir, 0)[:, None] * [.74, .44, .25]
                )
                draw(canvas, depth_buffer, idx, sx, sy_p, z_cam, light * part.tint,
                     part.uv, part.texture, part.color, part.knit)
                continue
            v0, v1, v2 = idx[:, 0], idx[:, 1], idx[:, 2]

            ax = sx[v1] - sx[v0]
            ay = sy_p[v1] - sy_p[v0]
            bx = sx[v2] - sx[v0]
            by = sy_p[v2] - sy_p[v0]
            cross = ax * by - ay * bx
            front = (cross < 0.0) & (part.tri_alpha > 0.15)
            if not np.any(front):
                continue

            fv0, fv1, fv2 = v0[front], v1[front], v2[front]
            min_x = np.minimum(np.minimum(sx[fv0], sx[fv1]), sx[fv2])
            max_x = np.maximum(np.maximum(sx[fv0], sx[fv1]), sx[fv2])
            min_y = np.minimum(np.minimum(sy_p[fv0], sy_p[fv1]), sy_p[fv2])
            max_y = np.maximum(np.maximum(sy_p[fv0], sy_p[fv1]), sy_p[fv2])
            vis = (max_x >= 0) & (min_x < size) & (max_y >= 0) & (min_y < size)
            if not np.any(vis):
                continue

            fv0, fv1, fv2 = fv0[vis], fv1[vis], fv2[vis]
            tn = n_world[fv0] + n_world[fv1] + n_world[fv2]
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

        if draw:
            # Downsample in premultiplied space and return straight RGBA.
            result = cv2.resize(canvas, (output_size, output_size), interpolation=cv2.INTER_AREA)
            edges = (result[:, :, 3] > 0) & (result[:, :, 3] < 255)
            result[edges, :3] = np.minimum(255, result[edges, :3].astype(np.float32)
                                           * 255 / result[edges, 3:4])
            return result

        if not all_pts2d:
            return canvas

        pts_cat = np.concatenate(all_pts2d, axis=0)
        depths_cat = np.concatenate(all_depths, axis=0)
        colors_cat = np.concatenate(all_colors, axis=0)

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
