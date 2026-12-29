"""Real-time procedural Winamp/MilkDrop-inspired desktop visualizer widget.

Renders drifting volumetric smoke/mist when idle and erupts into psychedelic,
audio-reactive colour and motion when TTS speaks, driven by the live 20 ms
RMS + 3-band FFT stream from ``OracleWindow.push_tts_levels``.
"""

from __future__ import annotations

import math
import time
from collections import deque
from typing import Iterable, Sequence

import numpy as np
from PySide6 import QtCore, QtGui, QtWidgets

from distr.core.skin_config import VisualizationConfig
from distr.gui.oracle.render_strategy import build_shape_path

_FIELD_SIZE = 96
_TICK_MS = 33  # ~30 FPS keeps CPU tiny while staying silky smooth


def _hex_to_rgb(color: str) -> tuple[float, float, float]:
    raw = (color or "#94a3b8").strip().lstrip("#")
    if len(raw) == 3:
        raw = "".join(ch * 2 for ch in raw)
    if len(raw) != 6:
        return (148.0, 163.0, 184.0)
    try:
        return (float(int(raw[0:2], 16)), float(int(raw[2:4], 16)), float(int(raw[4:6], 16)))
    except ValueError:
        return (148.0, 163.0, 184.0)


def _sample_palette(palette: np.ndarray, t: np.ndarray) -> np.ndarray:
    """Vectorized cyclic linear interpolation across an (N, 3) RGB palette."""
    count = len(palette)
    if count <= 1:
        return np.broadcast_to(palette[0], t.shape + (3,)).copy()
    wrapped = np.mod(t, 1.0) * count
    idx0 = np.floor(wrapped).astype(np.int32) % count
    idx1 = (idx0 + 1) % count
    frac = (wrapped - np.floor(wrapped))[..., None]
    return palette[idx0] * (1.0 - frac) + palette[idx1] * frac


def _hue_rotate_rgb(rgb: np.ndarray, angle_rad: float, saturation: float) -> np.ndarray:
    """Fast vectorized hue rotation + saturation boost on an (H, W, 3) float array."""
    cos_a = math.cos(angle_rad)
    sin_a = math.sin(angle_rad)
    # Rodrigues rotation around (1, 1, 1) luminance axis
    k = 1.0 / 3.0
    sqrt_k = math.sqrt(k)
    m00 = cos_a + k * (1.0 - cos_a)
    m01 = k * (1.0 - cos_a) - sqrt_k * sin_a
    m02 = k * (1.0 - cos_a) + sqrt_k * sin_a
    m10 = k * (1.0 - cos_a) + sqrt_k * sin_a
    m11 = cos_a + k * (1.0 - cos_a)
    m12 = k * (1.0 - cos_a) - sqrt_k * sin_a
    m20 = k * (1.0 - cos_a) - sqrt_k * sin_a
    m21 = k * (1.0 - cos_a) + sqrt_k * sin_a
    m22 = cos_a + k * (1.0 - cos_a)

    r, g, b = rgb[..., 0], rgb[..., 1], rgb[..., 2]
    nr = r * m00 + g * m01 + b * m02
    ng = r * m10 + g * m11 + b * m12
    nb = r * m20 + g * m21 + b * m22
    out = np.stack((nr, ng, nb), axis=-1)

    if abs(saturation - 1.0) > 1e-3:
        lum = (0.299 * out[..., 0] + 0.587 * out[..., 1] + 0.114 * out[..., 2])[..., None]
        out = lum + (out - lum) * saturation
    return np.clip(out, 0.0, 255.0)


class VisualizerWidget(QtWidgets.QWidget):
    """Procedural, audio-reactive visualizer widget mounted inside OracleWindow."""

    def __init__(self, config: VisualizationConfig | None = None, parent=None) -> None:
        super().__init__(parent)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_TranslucentBackground)

        self._config: VisualizationConfig = config or VisualizationConfig()
        self._hook_state: str = "idle"
        self._phase: float = 0.0
        self._last_tick: float = time.monotonic()

        # Live TTS energy state
        self._level_queue: deque[tuple[float, float, float, float]] = deque(maxlen=64)
        self._rms: float = 0.0
        self._bass: float = 0.0
        self._mid: float = 0.0
        self._treble: float = 0.0
        self._tts_blend: float = 0.0  # 0 = idle mist, 1 = full psychedelic TTS

        # Precompute normalized coordinate grids for the procedural field
        lin = np.linspace(-1.0, 1.0, _FIELD_SIZE, dtype=np.float32)
        self._gx, self._gy = np.meshgrid(lin, lin)
        self._gr = np.sqrt(self._gx * self._gx + self._gy * self._gy)
        self._ga = np.arctan2(self._gy, self._gx)
        self._trail_rgba = np.zeros((_FIELD_SIZE, _FIELD_SIZE, 4), dtype=np.float32)
        self._rgba_buf = np.zeros((_FIELD_SIZE, _FIELD_SIZE, 4), dtype=np.uint8)
        self._last_image: QtGui.QImage | None = None

        self._rebuild_palettes()

        self._timer = QtCore.QTimer(self)
        self._timer.setInterval(_TICK_MS)
        self._timer.timeout.connect(self._tick)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def set_config(self, config: VisualizationConfig | None) -> None:
        self._config = config or VisualizationConfig()
        self._rebuild_palettes()
        self.update()

    def set_hook_state(self, hook: str) -> None:
        self._hook_state = (hook or "idle").strip().lower()
        if self._hook_state == "idle":
            self._level_queue.clear()

    def push_tts_levels(
        self,
        levels: Sequence[float] | Iterable[float],
        bands: Sequence[Sequence[float]] | None = None,
        hop_ms: int = 20,
        play_at: float | None = None,
    ) -> None:
        """Ingest live 20 ms TTS loudness and optional 3-band FFT samples."""
        if not levels:
            return
        levels_list = list(levels)
        bands_list = list(bands) if bands else []
        for idx, raw_lvl in enumerate(levels_list):
            lvl = max(0.0, min(1.0, float(raw_lvl)))
            if idx < len(bands_list) and len(bands_list[idx]) >= 3:
                b0, b1, b2 = bands_list[idx][0], bands_list[idx][1], bands_list[idx][2]
                bass = max(0.0, min(1.0, float(b0)))
                mid = max(0.0, min(1.0, float(b1)))
                treble = max(0.0, min(1.0, float(b2)))
            else:
                bass = lvl * 0.9
                mid = lvl
                treble = lvl * 0.75
            self._level_queue.append((lvl, bass, mid, treble))

    def reset_audio(self) -> None:
        self._level_queue.clear()

    def start(self) -> None:
        self._last_tick = time.monotonic()
        if not self._timer.isActive():
            self._timer.start()

    def stop(self) -> None:
        if self._timer.isActive():
            self._timer.stop()

    def setVisible(self, visible: bool) -> None:
        super().setVisible(visible)
        if visible:
            self.start()
        else:
            self.stop()

    # ------------------------------------------------------------------
    # Internal rendering
    # ------------------------------------------------------------------

    def _rebuild_palettes(self) -> None:
        self._idle_pal = np.array([_hex_to_rgb(c) for c in self._config.idle_palette], dtype=np.float32)
        self._tts_pal = np.array([_hex_to_rgb(c) for c in self._config.tts_palette], dtype=np.float32)

    def _advance_audio(self, dt: float) -> None:
        cfg = self._config
        if self._level_queue:
            lvl, bass, mid, treble = self._level_queue.popleft()
            # Drain one extra sample if queue backs up so visuals stay live
            if len(self._level_queue) > 6:
                lvl2, b2, m2, t2 = self._level_queue.popleft()
                lvl = max(lvl, lvl2)
                bass = max(bass, b2)
                mid = max(mid, m2)
                treble = max(treble, t2)
        elif self._hook_state in ("talking", "tts_response"):
            # Gentle synthetic pulse if TTS hook is active without level tap
            t = self._phase
            lvl = 0.28 + 0.16 * abs(math.sin(t * 4.5))
            bass, mid, treble = lvl * 0.9, lvl, lvl * 0.75
        else:
            lvl = bass = mid = treble = 0.0

        attack = min(1.0, dt * 16.0)
        release = min(1.0, dt * 4.2)
        self._rms += (lvl - self._rms) * (attack if lvl > self._rms else release)
        self._bass += (bass - self._bass) * (attack if bass > self._bass else release)
        self._mid += (mid - self._mid) * (attack if mid > self._mid else release)
        self._treble += (treble - self._treble) * (attack if treble > self._treble else release)

        speaking = (self._rms > 0.035) or (self._hook_state in ("talking", "tts_response"))
        target_blend = min(1.0, (self._rms * cfg.tts_reactivity * 1.45) + (0.35 if speaking else 0.0))
        blend_rate = min(1.0, dt * (7.5 if target_blend > self._tts_blend else 2.2))
        self._tts_blend += (target_blend - self._tts_blend) * blend_rate

    def render_frame_image(self) -> QtGui.QImage:
        """Compute one procedural frame into a QImage (also testable headlessly)."""
        cfg = self._config
        t = self._phase
        react = cfg.tts_reactivity
        bass_e = self._bass * cfg.bass_weight * react
        mid_e = self._mid * cfg.mid_weight * react
        treble_e = self._treble * cfg.treble_weight * react
        energy = min(2.5, (bass_e * 0.45 + mid_e * 0.35 + treble_e * 0.25))

        # Scale & subtle rotation
        inv_scale = 1.0 / max(0.3, cfg.scale)
        rot = t * cfg.rotation_speed + bass_e * 0.22
        cos_r, sin_r = math.cos(rot), math.sin(rot)
        x = (self._gx * cos_r - self._gy * sin_r) * inv_scale
        y = (self._gx * sin_r + self._gy * cos_r) * inv_scale
        r = self._gr * inv_scale
        ang = self._ga + rot

        turb = cfg.turbulence * (1.0 + energy * 0.65)
        mode = cfg.mode

        if mode == "plasma":
            v1 = np.sin(x * 3.4 * turb + t * 1.3)
            v2 = np.sin(y * 3.1 * turb - t * 1.1)
            v3 = np.sin((x + y) * 2.5 * turb + t * 0.9)
            v4 = np.sin(r * (5.2 + bass_e * 2.5) - t * 2.0)
            field = (v1 + v2 + v3 + v4) * 0.25 + 0.5
            color_idx = field + t * 0.18
        elif mode == "milkdrop":
            warp_r = r + 0.14 * np.sin(ang * 4.0 + t * 1.8) * (0.4 + mid_e)
            swirl = ang + warp_r * (2.2 + bass_e * 1.8) - t * 1.4
            field = 0.5 + 0.5 * np.sin(warp_r * (7.0 + treble_e * 3.0) - t * 2.6 + np.cos(swirl * 3.0))
            field *= np.clip(1.15 - r * 0.65, 0.0, 1.0)
            color_idx = (swirl / (2.0 * math.pi)) + warp_r * 0.7 + t * 0.22
        elif mode == "aurora":
            curtain = np.sin(x * (3.0 * turb) + np.sin(y * 2.4 - t * 1.2) * (1.2 + mid_e))
            wave = np.cos(y * 2.2 - t * 1.5 + curtain * 1.4)
            field = np.clip(0.55 + 0.45 * (curtain * 0.6 + wave * 0.4), 0.0, 1.0)
            color_idx = x * 0.4 + field * 0.7 + t * 0.15
        elif mode == "vortex":
            twist = ang * 3.0 + r * (5.0 * turb + bass_e * 2.5) - t * 2.4
            field = 0.5 + 0.5 * np.sin(twist) * np.exp(-r * 0.75)
            color_idx = (twist / (2.0 * math.pi)) + t * 0.2
        elif mode == "rain":
            # Slanted falling rain streaks + gentle mist below
            streak = np.sin((x * 16.0 + y * 3.5) * turb) * np.sin(y * 7.5 - t * 6.5 - np.sin(x * 11.0) * 2.5)
            drops = np.power(np.clip(streak, 0.0, 1.0), 1.6)
            haze = 0.25 + 0.25 * np.sin(x * 2.5 + t * 0.6) * np.cos(y * 2.0 - t * 0.5)
            field = np.clip(drops * (0.85 + treble_e * 0.4) + haze, 0.0, 1.0)
            color_idx = y * 0.35 + drops * 0.6 + t * 0.14
        elif mode == "storm":
            # Brooding storm clouds with lightning veins on bass/mid spikes
            wx = x + 0.38 * turb * np.sin(y * 2.6 + t * 1.1)
            wy = y + 0.35 * turb * np.cos(x * 2.4 - t * 0.9)
            cloud = np.clip((np.sin(wx * 3.2 + t) * np.cos(wy * 2.9 - t * 0.8)) * 0.45 + 0.48, 0.0, 1.0)
            bolt = np.exp(-np.abs(x + 0.28 * np.sin(y * 6.0 + t * 3.5)) * 11.0) * (0.35 + bass_e * 0.85)
            field = np.clip(cloud * 0.75 + bolt, 0.0, 1.0)
            color_idx = cloud * 0.6 + bolt * 0.9 + t * 0.2
        elif mode == "snow":
            # Soft drifting snowflakes across gentle cold mist
            s1 = np.power(np.clip(np.sin(x * 10.5 + np.sin(y * 3.0 + t * 0.7)) * np.sin(y * 10.5 - t * 1.8), 0.0, 1.0), 2.4)
            s2 = np.power(np.clip(np.cos(x * 15.0 - t * 0.6) * np.cos(y * 14.0 - t * 2.3), 0.0, 1.0), 2.8)
            drift = 0.22 + 0.2 * np.sin(x * 2.2 + t * 0.4) * np.cos(y * 2.0 - t * 0.3)
            field = np.clip((s1 + s2 * 0.8) * (1.2 + treble_e * 0.4) + drift, 0.0, 1.0)
            color_idx = (s1 + s2) * 0.5 + y * 0.25 + t * 0.08
        elif mode == "fire":
            # Rising flickering flames and floating embers
            rise = y + t * (1.5 + bass_e * 0.8)
            flicker = np.sin(x * 4.5 * turb + np.sin(rise * 3.2) * 1.3) * np.cos(rise * 3.8 + x * 2.0)
            plume = np.clip(0.65 - y * 0.45 - np.abs(x) * 0.55 + flicker * 0.35, 0.0, 1.0)
            field = np.clip(plume * (1.0 + energy * 0.35), 0.0, 1.0)
            color_idx = field * 0.85 - y * 0.25 + t * 0.16
        elif mode == "ocean":
            # Rolling layered ocean swells and sea-foam crests
            w1 = np.sin(x * 3.8 * turb + t * 1.4 + np.cos(y * 2.2 - t * 0.8))
            w2 = np.cos(y * 4.6 - t * 1.9 + np.sin(x * 3.0 + t) * (1.0 + bass_e * 0.6))
            field = np.clip(0.5 + 0.35 * w1 + 0.28 * w2, 0.0, 1.0)
            color_idx = y * 0.45 + field * 0.55 + t * 0.12
        elif mode == "nebula":
            # Deep cosmic gas clouds with bright starlight knots
            wx = x + 0.42 * turb * np.sin(y * 2.1 + t * 0.55)
            wy = y + 0.42 * turb * np.cos(x * 2.3 - t * 0.48)
            gas = 0.5 + 0.5 * np.sin(wx * 3.1 + wy * 2.7 + t * 0.6) * np.cos(wx * 2.4 - wy * 3.3 - t * 0.5)
            stars = np.power(np.clip(np.sin(x * 17.0 + y * 13.0) * np.cos(x * 11.0 - y * 19.0), 0.0, 1.0), 4.0)
            field = np.clip(gas * 0.82 + stars * (0.65 + treble_e * 0.5), 0.0, 1.0)
            color_idx = gas * 1.1 + r * 0.4 + t * 0.14
        elif mode == "spectrum_ring":
            ring_r = 0.48 + 0.16 * np.sin(ang * 6.0 + t * 2.0) * (0.25 + treble_e) + bass_e * 0.12
            ring = np.exp(-((r - ring_r) ** 2) / (0.025 + 0.03 * cfg.smoke_density))
            smoke = 0.5 + 0.5 * np.sin(x * 3.0 + t) * np.cos(y * 3.0 - t * 0.8)
            field = np.clip(ring * 1.15 + smoke * 0.35 * (1.0 - r * 0.7), 0.0, 1.0)
            color_idx = (ang / (2.0 * math.pi)) + r * 0.5 + t * 0.25
        else:
            # Default "mist": layered domain-warped volumetric smoke
            wx = x + 0.32 * turb * np.sin(y * 2.4 + t * 0.85) + 0.18 * np.cos(x * 3.6 - t * 0.65)
            wy = y + 0.32 * turb * np.cos(x * 2.2 - t * 0.75) + 0.18 * np.sin(y * 3.4 + t * 0.95)
            n1 = np.sin(wx * 2.8 + t * 0.7) * np.cos(wy * 2.6 - t * 0.6)
            n2 = np.sin((wx * 4.7 - wy * 3.9) + t * 1.35) * 0.5
            n3 = np.cos((wx * 7.2 + wy * 6.4) - t * 1.9) * (0.28 + treble_e * 0.2)
            field = np.clip((n1 + n2 + n3) * 0.36 + 0.52, 0.0, 1.0)
            color_idx = field * 0.9 + (wx - wy) * 0.22 + t * 0.16

        # TTS style modulation (how speech reshapes the mist)
        if self._tts_blend > 0.02:
            ts = cfg.tts_style
            if ts == "ripple":
                ripple = np.sin(r * (11.0 + bass_e * 4.0) - t * 6.5) * 0.25 * self._tts_blend
                field = np.clip(field + ripple, 0.0, 1.0)
            elif ts == "tendrils":
                tendril = np.abs(np.sin(ang * 5.0 + r * 4.0 - t * 3.2)) * 0.35 * self._tts_blend
                field = np.clip(field * 0.82 + tendril, 0.0, 1.0)
            elif ts == "warp":
                warp = np.sin(x * y * 6.0 + t * 4.0) * 0.32 * self._tts_blend
                field = np.clip(field + warp, 0.0, 1.0)
            elif ts == "spectrum_ring":
                pulse_r = 0.42 + bass_e * 0.18
                ring = np.exp(-((r - pulse_r) ** 2) / 0.03) * 0.55 * self._tts_blend
                field = np.clip(field + ring, 0.0, 1.0)
            else:
                # "bloom": luminous expanding core + energetic smoke boost
                bloom = np.exp(-(r * r) / (0.35 + bass_e * 0.35)) * 0.45 * self._tts_blend
                field = np.clip(field * (1.0 + 0.35 * self._tts_blend) + bloom, 0.0, 1.0)

        # Idle smoke vs psychedelic TTS palette blend
        idle_rgb = _sample_palette(self._idle_pal, color_idx)
        tts_rgb = _sample_palette(self._tts_pal, color_idx + t * 0.15 * cfg.hue_shift_speed)

        # Subtle state hint when listening / thinking / needs_attention
        hook_tint = 0.0
        if self._hook_state in ("hands_free_listening", "ptt_active", "dictation"):
            hook_tint = 0.28
            tint_rgb = np.array([0.0, 210.0, 255.0], dtype=np.float32)
            idle_rgb = idle_rgb * (1.0 - hook_tint) + tint_rgb * hook_tint
        elif self._hook_state == "thinking":
            hook_tint = 0.32
            tint_rgb = np.array([168.0, 144.0, 255.0], dtype=np.float32)
            idle_rgb = idle_rgb * (1.0 - hook_tint) + tint_rgb * hook_tint
        elif self._hook_state == "needs_attention":
            hook_tint = 0.38
            tint_rgb = np.array([249.0, 115.0, 22.0], dtype=np.float32)
            idle_rgb = idle_rgb * (1.0 - hook_tint) + tint_rgb * hook_tint

        rgb = idle_rgb * (1.0 - self._tts_blend) + tts_rgb * self._tts_blend

        base_hue_rad = math.radians(float(getattr(cfg, "hue_offset", 0.0) or 0.0))
        dyn_hue_rad = (
            (t * cfg.hue_shift_speed * 1.4 + mid_e * 1.1) * self._tts_blend
            if (cfg.psychedelic_mode and self._tts_blend > 0.02)
            else 0.0
        )
        total_hue_rad = base_hue_rad + dyn_hue_rad
        if abs(total_hue_rad) > 1e-3 or abs(cfg.color_saturation - 1.0) > 1e-3:
            rgb = _hue_rotate_rgb(rgb, total_hue_rad, cfg.color_saturation)

        # Radial soft feathering: organic Gaussian dissolve so mist has zero hard border
        feather = cfg.edge_feather
        if feather > 0.01:
            # Irregular wispy contour perturbation for freeform mist
            wisp = 0.14 * np.sin(self._ga * 3.0 + t * 0.7) + 0.09 * np.cos(self._ga * 5.0 - t * 0.5)
            eff_r = np.clip(self._gr + (wisp * feather if cfg.shape == "freeform" else 0.0), 0.0, 1.4)
            gauss = np.exp(-(eff_r * eff_r) * (1.4 + feather * 2.8))
            outer = np.clip((1.0 - self._gr) / max(0.18, feather * 0.75), 0.0, 1.0)
            outer = outer * outer * (3.0 - 2.0 * outer)
            radial_mask = gauss * outer
        else:
            radial_mask = np.ones_like(self._gr)

        # Clamp field cleanly to [0, 1] before power/alpha ops
        field = np.clip(field, 0.0, 1.0)

        # Alpha driven by smoke density + energy
        density = cfg.smoke_density * (0.72 + 0.45 * self._tts_blend + bass_e * 0.22)
        alpha = np.clip(field * density * radial_mask, 0.0, 1.0)

        # Glow boost on bright filaments
        if cfg.glow_intensity > 0.01:
            glow = np.power(field, 2.2) * cfg.glow_intensity * (0.35 + 0.75 * self._tts_blend)
            rgb = np.clip(rgb * (0.85 + glow[..., None]), 0.0, 255.0)

        # Feedback trail decay (MilkDrop-style smooth persistence)
        decay = min(0.95, max(0.35, cfg.trail_decay * (0.86 if cfg.background_mode == "transparent" else 0.94)))
        current_rgba = np.empty((_FIELD_SIZE, _FIELD_SIZE, 4), dtype=np.float32)
        current_rgba[..., :3] = rgb
        current_rgba[..., 3] = alpha * 255.0

        self._trail_rgba = self._trail_rgba * decay + current_rgba * (1.0 - decay)
        np.clip(self._trail_rgba, 0.0, 255.0, out=self._trail_rgba)

        # Composite onto fixed background if configured, else premultiply alpha
        # cleanly so Qt's SmoothPixmapTransform never creates dark fringe rims.
        if cfg.background_mode == "fixed":
            bg_rgb = np.array(_hex_to_rgb(cfg.background_color), dtype=np.float32)
            bg_a = max(0.0, min(1.0, cfg.background_opacity))
            fg_a = self._trail_rgba[..., 3:4] / 255.0
            out_a = np.clip(fg_a + bg_a * (1.0 - fg_a), 0.0, 1.0)
            out_rgb = self._trail_rgba[..., :3] * fg_a + bg_rgb * bg_a * (1.0 - fg_a)
            self._rgba_buf[..., :3] = np.clip(out_rgb, 0.0, 255.0).astype(np.uint8)
            self._rgba_buf[..., 3] = (out_a[..., 0] * 255.0).astype(np.uint8)
        else:
            fg_a = self._trail_rgba[..., 3:4] / 255.0
            premult_rgb = self._trail_rgba[..., :3] * fg_a
            self._rgba_buf[..., :3] = np.clip(premult_rgb, 0.0, 255.0).astype(np.uint8)
            self._rgba_buf[..., 3] = np.clip(self._trail_rgba[..., 3], 0.0, 255.0).astype(np.uint8)

        img = QtGui.QImage(
            self._rgba_buf.data,
            _FIELD_SIZE,
            _FIELD_SIZE,
            _FIELD_SIZE * 4,
            QtGui.QImage.Format.Format_RGBA8888_Premultiplied,
        ).copy()
        self._last_image = img
        return img

    def _tick(self) -> None:
        now = time.monotonic()
        dt = max(0.005, min(0.1, now - self._last_tick))
        self._last_tick = now
        self._advance_audio(dt)
        self._phase += dt * self._config.speed * (1.0 + self._tts_blend * 0.95)
        self.render_frame_image()
        self.update()

    def paintEvent(self, event) -> None:
        w, h = self.width(), self.height()
        if w <= 0 or h <= 0:
            return
        if self._last_image is None:
            self.render_frame_image()
        if self._last_image is None:
            return

        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QtGui.QPainter.RenderHint.SmoothPixmapTransform, True)

        clip_path = build_shape_path(self._config.shape, w, h, self._config.corner_radius)
        painter.save()
        painter.setClipPath(clip_path)
        painter.drawImage(QtCore.QRectF(0.0, 0.0, float(w), float(h)), self._last_image)
        painter.restore()

        border_w = max(0.0, float(getattr(self._config, "border_thickness", 0.0) or 0.0))
        if border_w > 0.01:
            pen = QtGui.QPen(QtGui.QColor(255, 255, 255, 190))
            pen.setWidthF(border_w)
            pen.setJoinStyle(QtCore.Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
            painter.drawPath(clip_path)

        painter.end()
