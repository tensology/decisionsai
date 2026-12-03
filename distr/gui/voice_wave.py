"""Voice visualisations for the desktop player.

Voice note uses the palette and travelling lobes of ``assets/img/voice.gif``.
The output tap supplies measured RMS levels, and the display interpolates its
history between audio samples. Playback paths without the tap use a synthetic
envelope.
"""

from __future__ import annotations

import logging
import math
import random
from collections import deque
from dataclasses import dataclass

from PyQt6.QtCore import QPointF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QLinearGradient, QPainter, QPainterPath, QPen
from PyQt6.QtWidgets import QApplication, QWidget

from distr.core.agent.tts_level import BATCH_SEC, WINDOW_SEC

logger = logging.getLogger(__name__)

TICK_MS = 16

# History shared by the selectable visualisations.
COLUMNS = 120

# Space reserved for the player's stop button (32 px wide at x=260) plus padding.
# These are design pixels at the pill's base size; set_ui_scale() scales them
# with the avatar so the wave stays in proportion.
INSET_RIGHT = 58
INSET_LEFT = 10
BASE_RIGHT_INSET = INSET_RIGHT
BASE_LEFT_INSET = INSET_LEFT

_LEVEL_HOLD_SEC = 0.06
DEFAULT_STYLE_KEY = "voice_note"

# Carrier frequencies shared by every style in the morph cycle. Keeping them
# identical is what makes a morph calm: only thickness, colour and glow change,
# so no crest ever moves sideways.
MORPH_FREQUENCIES: tuple[float, ...] = (6.4, 7.6, 8.8)



@dataclass(frozen=True)
class WaveLayer:
    """One colour in the stack.

    ``fill`` drives the solid silhouette, ``stroke`` the crossing edge. Keep
    fills low and strokes high for the outer colours: the white cores in the
    reference gif come from thin ribbons crossing the crimson body, not from
    four solid fills stacking into grey.
    """

    color: str
    fill: float       # silhouette fill alpha
    stroke: float     # edge stroke alpha
    depth: float      # 0.0 = front plane, 1.0 = furthest back
    gain: float       # amplitude scale vs. the front layer
    lag: float        # columns of extra delay (fans the colours apart)
    attack: float     # per-hop smoothing toward a louder sample
    release: float    # per-hop smoothing toward a quieter sample


@dataclass(frozen=True)
class WaveStyle:
    """A complete look. Only one shape and its tuning change between styles."""

    key: str
    label: str
    layers: tuple[WaveLayer, ...]
    shape: str = "ribbon"     # ribbon | bars | sphere
    floor: float = 0.14       # levels below this collapse to the resting axis
    amp_gain: float = 1.9     # post-gate boost so ordinary speech reaches the top
    taper: float = 0.85       # edge taper power for ribbons
    tilt: float = 1.8         # degrees of recession per depth unit
    spread: float = 0.22      # horizontal shrink per depth unit
    lift: float = 5.0         # pixels upward per depth unit
    detail: float = 0.06      # along-ribbon wobble
    glow: float = 1.0         # stroke glow multiplier
    reflection: bool = False
    rest_line: bool = True    # draw the flat resting axis
    weave_k: tuple[float, ...] = ()   # spatial frequencies, one per wave
    weave_band: float = 0.16  # band thickness as a fraction of span
    shimmer: float = 0.55     # how strongly alpha varies along the length
    drift: float = 0.9        # phase speed, one per wave via index scaling
    harmonics: float = 0.0    # 2nd harmonic weight: 0 = pure sine, higher = wave-file asymmetry
    morph_seconds: float = 0.0        # dwell per style when mutating; 0 = static
    morph_cycle: tuple[str, ...] = () # style keys to mutate through, in order


# Order is front-to-back; painting walks it in reverse.
VOICE_NOTE_LAYERS: tuple[WaveLayer, ...] = (
    WaveLayer("#496BE6", fill=1.0, stroke=0.0, depth=0.0, gain=0.88, lag=4, attack=0.46, release=0.24),
    WaveLayer("#C8054A", fill=1.0, stroke=0.0, depth=0.0, gain=0.92, lag=1, attack=0.48, release=0.23),
    WaveLayer("#00EB9C", fill=1.0, stroke=0.0, depth=0.0, gain=1.00, lag=0, attack=0.54, release=0.29),
)

AURORA_LAYERS: tuple[WaveLayer, ...] = (
    WaveLayer("#C00040", fill=0.08, stroke=0.80, depth=0.00, gain=1.00, lag=0, attack=0.30, release=0.06),
    WaveLayer("#00E090", fill=0.00, stroke=0.95, depth=0.24, gain=0.90, lag=12, attack=0.26, release=0.05),
    WaveLayer("#40A0F0", fill=0.00, stroke=0.95, depth=0.52, gain=0.78, lag=26, attack=0.22, release=0.045),
    WaveLayer("#D060F0", fill=0.06, stroke=0.75, depth=0.78, gain=0.64, lag=40, attack=0.20, release=0.04),
)

BARS_LAYERS: tuple[WaveLayer, ...] = (
    WaveLayer("#C00040", fill=0.26, stroke=0.0, depth=0.00, gain=1.00, lag=0, attack=0.40, release=0.10),
    WaveLayer("#00E090", fill=0.22, stroke=0.0, depth=0.34, gain=0.92, lag=10, attack=0.34, release=0.08),
    WaveLayer("#40A0F0", fill=0.22, stroke=0.0, depth=0.62, gain=0.84, lag=20, attack=0.28, release=0.07),
    WaveLayer("#D060F0", fill=0.18, stroke=0.0, depth=0.86, gain=0.76, lag=30, attack=0.24, release=0.06),
)

BLOB_LAYERS: tuple[WaveLayer, ...] = (
    WaveLayer("#C00040", fill=0.92, stroke=0.55, depth=0.00, gain=1.00, lag=0, attack=0.26, release=0.05),
    WaveLayer("#D060F0", fill=0.30, stroke=0.30, depth=0.30, gain=0.88, lag=10, attack=0.22, release=0.045),
)

ORB_LAYERS: tuple[WaveLayer, ...] = (
    WaveLayer("#C00040", fill=0.0, stroke=0.85, depth=0.00, gain=1.00, lag=0, attack=0.32, release=0.07),
    WaveLayer("#00E090", fill=0.0, stroke=0.80, depth=0.33, gain=0.88, lag=8, attack=0.28, release=0.06),
    WaveLayer("#40A0F0", fill=0.0, stroke=0.80, depth=0.66, gain=0.76, lag=16, attack=0.24, release=0.05),
    WaveLayer("#D060F0", fill=0.0, stroke=0.70, depth=1.00, gain=0.64, lag=24, attack=0.20, release=0.045),
)

WEAVE_SILK_LAYERS: tuple[WaveLayer, ...] = (
    WaveLayer("#C00040", fill=0.44, stroke=0.0, depth=0.00, gain=1.00, lag=0, attack=0.30, release=0.06),
    WaveLayer("#00E090", fill=0.38, stroke=0.0, depth=0.20, gain=0.94, lag=10, attack=0.26, release=0.05),
    WaveLayer("#40A0F0", fill=0.36, stroke=0.0, depth=0.40, gain=0.88, lag=20, attack=0.24, release=0.05),
)

WEAVE_SERPENT_LAYERS: tuple[WaveLayer, ...] = (
    WaveLayer("#C00040", fill=0.78, stroke=0.0, depth=0.00, gain=1.00, lag=0, attack=0.38, release=0.09),
    WaveLayer("#00E090", fill=0.68, stroke=0.0, depth=0.18, gain=0.95, lag=6, attack=0.34, release=0.08),
    WaveLayer("#D060F0", fill=0.60, stroke=0.0, depth=0.36, gain=0.90, lag=14, attack=0.30, release=0.07),
)

WEAVE_SMOKE_LAYERS: tuple[WaveLayer, ...] = (
    WaveLayer("#C00040", fill=0.30, stroke=0.0, depth=0.00, gain=1.00, lag=0, attack=0.20, release=0.04),
    WaveLayer("#40A0F0", fill=0.24, stroke=0.0, depth=0.22, gain=0.92, lag=12, attack=0.18, release=0.035),
    WaveLayer("#D060F0", fill=0.20, stroke=0.0, depth=0.44, gain=0.84, lag=24, attack=0.16, release=0.03),
)

STYLES: tuple[WaveStyle, ...] = (
    WaveStyle(
        key="silk",
        label="Silk threads",
        layers=WEAVE_SILK_LAYERS,
        shape="weave",
        floor=0.12,
        amp_gain=1.7,
        glow=0.5,
        weave_k=MORPH_FREQUENCIES,
        weave_band=0.20,
        shimmer=0.85,
        drift=0.85,
        rest_line=False,
    ),
    WaveStyle(
        key="serpent",
        label="Serpents",
        layers=WEAVE_SERPENT_LAYERS,
        shape="weave",
        floor=0.14,
        amp_gain=1.85,
        glow=0.8,
        weave_k=MORPH_FREQUENCIES,
        weave_band=0.10,
        shimmer=0.85,
        drift=1.35,
        rest_line=False,
    ),
    WaveStyle(
        key="smoke",
        label="Smoke ribbon",
        layers=WEAVE_SMOKE_LAYERS,
        shape="weave",
        floor=0.08,
        amp_gain=1.6,
        glow=1.1,
        weave_k=MORPH_FREQUENCIES,
        weave_band=0.26,
        shimmer=0.70,
        drift=0.55,
        harmonics=0.55,
        rest_line=False,
    ),
    WaveStyle(
        key="mutating",
        label="Mutating weaves",
        layers=WEAVE_SILK_LAYERS,
        shape="weave",
        floor=0.12,
        amp_gain=1.7,
        glow=0.65,
        weave_k=MORPH_FREQUENCIES,
        weave_band=0.20,
        shimmer=0.85,
        drift=0.85,
        rest_line=False,
        morph_seconds=7.5,
        morph_cycle=(DEFAULT_STYLE_KEY, "silk", "serpent", "smoke", "flip"),
    ),
    WaveStyle(
        key="flip",
        label="Flip wave",
        layers=WEAVE_SERPENT_LAYERS,
        shape="weave",
        floor=0.16,
        amp_gain=1.9,
        glow=0.35,
        weave_k=MORPH_FREQUENCIES,
        weave_band=0.038,
        shimmer=0.40,
        drift=2.6,
        harmonics=0.30,
        rest_line=False,
    ),
    WaveStyle(
        key=DEFAULT_STYLE_KEY,
        label="Voice note",
        layers=VOICE_NOTE_LAYERS,
        shape="voice_note",
        floor=0.035,
        amp_gain=1.35,
    ),
    WaveStyle(
        key="aurora",
        label="Aurora light",
        layers=AURORA_LAYERS,
        shape="ribbon",
        floor=0.16,
        amp_gain=1.55,
        taper=0.95,
        tilt=4.0,
        spread=0.34,
        lift=8.0,
        glow=1.25,
    ),
    WaveStyle(
        key="equalizer",
        label="Equaliser bars",
        layers=BARS_LAYERS,
        shape="bars",
        floor=0.12,
        amp_gain=1.75,
        tilt=2.6,
        lift=5.0,
        spread=0.10,
    ),
    WaveStyle(
        key="blob",
        label="Fluid body",
        layers=BLOB_LAYERS,
        shape="ribbon",
        floor=0.06,
        amp_gain=2.0,
        taper=1.35,
        tilt=1.0,
        spread=0.12,
        lift=2.0,
        detail=0.02,
        reflection=True,
    ),
    WaveStyle(
        key="orb",
        label="Wireframe orb",
        layers=ORB_LAYERS,
        shape="sphere",
        floor=0.10,
        amp_gain=1.7,
        glow=1.3,
        rest_line=False,
    ),
)

DEFAULT_STYLE = next(i for i, style in enumerate(STYLES) if style.key == DEFAULT_STYLE_KEY)

PICKER_KEYS: tuple[str, ...] = (DEFAULT_STYLE_KEY, "silk", "serpent", "smoke", "mutating", "flip")
# Double click returns to the rotating look.
ROTATION_KEY = "mutating"
# A click blends into the next look over this long, so the change is felt rather
# than seen as a jump.
CLICK_MORPH_SECONDS = 1.15


STYLES_BY_KEY = {style.key: style for style in STYLES}


def _lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def _lerp_colour(a: str, b: str, t: float) -> str:
    """Mix in HSV, not RGB: mixing RGB turns two saturated colours into mud."""
    first, second = QColor(a), QColor(b)
    h1, s1, v1 = first.hsvHueF(), first.hsvSaturationF(), first.valueF()
    h2, s2, v2 = second.hsvHueF(), second.hsvSaturationF(), second.valueF()
    if h1 < 0 or h2 < 0:  # greyscale guard
        return QColor(
            int(_lerp(first.red(), second.red(), t)),
            int(_lerp(first.green(), second.green(), t)),
            int(_lerp(first.blue(), second.blue(), t)),
        ).name()
    delta = h2 - h1
    if delta > 0.5:
        delta -= 1.0
    elif delta < -0.5:
        delta += 1.0
    hue = (h1 + delta * t) % 1.0
    colour = QColor.fromHsvF(hue, _lerp(s1, s2, t), _lerp(v1, v2, t))
    return colour.name()


def _lerp_body(first: WaveStyle, second: WaveStyle, t: float) -> WaveStyle:
    """Morph the body only: colours, fills, thickness, shimmer, glow, drift.

    Carrier frequencies, phases and shape are deliberately NOT interpolated.
    Lerping a spatial frequency moves every crest sideways each frame, which is
    what made the cross-fade crawl and shake.
    """
    layers = tuple(
        WaveLayer(
            color=_lerp_colour(a.color, b.color, t),
            fill=_lerp(a.fill, b.fill, t),
            stroke=_lerp(a.stroke, b.stroke, t),
            depth=_lerp(a.depth, b.depth, t),
            gain=_lerp(a.gain, b.gain, t),
            lag=_lerp(a.lag, b.lag, t),
            attack=a.attack,
            release=a.release,
        )
        for a, b in zip(first.layers, second.layers)
    )
    return WaveStyle(
        key=first.key,
        label=first.label,
        layers=layers,
        shape=first.shape,
        floor=_lerp(first.floor, second.floor, t),
        amp_gain=_lerp(first.amp_gain, second.amp_gain, t),
        taper=first.taper,
        tilt=first.tilt,
        spread=first.spread,
        lift=first.lift,
        detail=first.detail,
        glow=_lerp(first.glow, second.glow, t),
        reflection=first.reflection,
        rest_line=first.rest_line,
        weave_k=first.weave_k or second.weave_k,
        weave_band=_lerp(first.weave_band, second.weave_band, t),
        shimmer=_lerp(first.shimmer, second.shimmer, t),
        drift=_lerp(first.drift, second.drift, t),
        harmonics=_lerp(first.harmonics, second.harmonics, t),
        morph_seconds=first.morph_seconds,
        morph_cycle=first.morph_cycle,
    )


class _SynthVoice:
    """Speech-shaped energy envelope.

    Syllables arrive at irregular intervals inside phrases, each with its own
    peak and decay, and phrases are separated by breaths of varying length. A
    regular oscillator reads as a metronome, which is exactly what the eye
    picks up on.
    """

    def __init__(self, seed: float | None = None) -> None:
        self._rng = random.Random(seed)
        self.t = 0.0
        self._env = 0.0
        self._peak = 0.0
        self._decay = 0.08
        self._next_at = 0.0
        self._phrase_left = 0.0
        self._clause_left = self._rng.uniform(0.9, 2.2)
        self._phrasing = True
        self._gain = 0.9

    def _gap(self) -> float:
        """Seconds until the next syllable onset."""
        if self._phrase_left <= 0.0:
            # Breath between phrases: short most of the time, occasionally long.
            return self._rng.uniform(0.45, 0.9) if self._rng.random() > 0.65 else self._rng.uniform(0.16, 0.34)
        base = self._rng.uniform(0.055, 0.135)
        if self._rng.random() > 0.88:      # emphatic word, held longer
            base += self._rng.uniform(0.05, 0.12)
        return base

    def step(self, dt: float) -> float:
        self.t += dt
        self._env *= math.exp(-dt / self._decay)

        if self._phrasing:
            self._phrase_left -= dt
        self._clause_left -= dt
        if self._clause_left <= 0.0:
            self._clause_left = self._rng.uniform(0.7, 2.4)
            self._gain = self._rng.uniform(0.55, 1.0)
        if self._phrase_left <= 0.0:
            self._phrasing = False

        if self.t >= self._next_at:
            self._next_at = self.t + self._gap()
            if not self._phrasing:
                self._phrasing = True
                self._phrase_left = self._rng.uniform(0.7, 2.6)
                self._next_at = self.t + self._rng.uniform(0.10, 0.30)
            self._peak = self._rng.uniform(0.40, 1.0) * self._gain
            self._decay = self._rng.uniform(0.045, 0.11)
            self._env = max(self._env, self._peak)

        energy = self._env + self._rng.uniform(-0.015, 0.015)
        return max(0.0, min(1.0, energy))


class VoiceWaveDisplay(QWidget):
    """Animated voice visualiser. Drop-in replacement for the voice gif label.

    Click the wave to cycle the look; the stop button keeps its own clicks.
    """

    style_changed = pyqtSignal(str)

    def __init__(self, parent: QWidget | None = None, style_index: int = DEFAULT_STYLE) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, False)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

        self._style = STYLES[style_index]
        self._voice_history = [deque(maxlen=COLUMNS) for _ in VOICE_NOTE_LAYERS]
        self._weave_history = [deque(maxlen=COLUMNS) for _ in WEAVE_SILK_LAYERS]
        self._history = self._history_for(self._style)
        self._synth = _SynthVoice()
        self._running = False
        self._last_tick = 0.0
        self._hop_accum = 0.0
        self._real_level: float | None = None
        self._real_level_age = 0.0
        self._last_sample = 0.0
        self._sample_gap = 0.0
        self._pending_real: deque[tuple[float, tuple[float, ...] | None]] = deque()
        self._last_bands: tuple[float, ...] | None = None
        self._phase_a = 0.0
        self._spin = 0.0
        self._weave_phase = [0.0, 2.2, 4.4]
        self._carrier_phase = [0.0, 0.0, 0.0]
        self._wave_time = 0.0
        self._pinned = False
        self._cycle_index = 0
        self._cycle_time = 0.0
        self._morph_t = 0.0
        self._frame_ms = TICK_MS

        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.timeout.connect(self._on_tick)
        # (from_style, to_style, progress) while a click blends to a new look.
        self._click_morph: tuple[WaveStyle, WaveStyle, float] | None = None
        self._click_timer = QTimer(self)
        self._click_timer.setSingleShot(True)
        self._click_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._click_timer.timeout.connect(self.cycle_style)

        self._ui_scale = 1.0
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.reset()

    # -- interaction -------------------------------------------------------
    def mousePressEvent(self, event) -> None:  # noqa: N802 (Qt casing)
        inside = event.position().x() < (self.width() - self.right_inset)
        if event.button() == Qt.MouseButton.LeftButton and inside:
            # The first press of a double-click must leave the current effect
            # in place so it can blend into the rotation.
            self._click_timer.start(QApplication.doubleClickInterval())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802 (Qt casing)
        inside = event.position().x() < (self.width() - self.right_inset)
        if event.button() == Qt.MouseButton.LeftButton and inside:
            self._click_timer.stop()
            self.restore_rotation()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def cycle_style(self, step: int = 1) -> str:
        """Blend into the next pickable style and settle there."""
        # While a blend is in flight, advance from its destination so repeated
        # clicks step through the list one at a time.
        pending = self._click_morph[1].key if self._click_morph is not None else self._style.key
        position = PICKER_KEYS.index(pending) if pending in PICKER_KEYS else -1
        target = PICKER_KEYS[(position + step) % len(PICKER_KEYS)]
        return self._start_click_morph(target)

    def _start_click_morph(self, target_key: str) -> str:
        """Blend the painted look from what is on screen into *target_key*.

        The base style switches immediately, so ``style_key``, pinning and the
        remembered choice all behave as before; only the drawing eases across, so
        a click is felt as a morph instead of a jump.
        """
        target = STYLES_BY_KEY.get(target_key)
        order = [style.key for style in STYLES]
        if target is None or target.key not in order:
            return self._style.key
        painted = self.active_style()
        self.set_style(order.index(target.key), reset_history=False)
        self._pinned = True
        self._click_morph = (painted, target, 0.0) if painted.key != target.key else None
        if self._running:
            self._timer.start(self._frame_ms)
        # Report the destination immediately: the blend is cosmetic, and this is
        # what gets remembered for the next utterance.
        self.style_changed.emit(target.key)
        return target.key

    def restore_rotation(self) -> str:
        """Blend from the current effect into the rotation."""
        if self._style.key == ROTATION_KEY and not self._pinned:
            return ROTATION_KEY
        current = self._style.key
        if self._style.shape == "weave" and self._history is not self._weave_history:
            for destination, source in zip(self._weave_history, self._history):
                destination.clear()
                destination.extend(source)
        order = [style.key for style in STYLES]
        self.set_style(order.index(ROTATION_KEY))
        self._pinned = False
        cycle = self._style.morph_cycle
        self._cycle_index = cycle.index(current) if current in cycle else cycle.index("silk")
        self._cycle_time = self._morph_t = 0.0
        if self._running:
            self._timer.start(self._frame_ms)
        self.style_changed.emit(self._style.key)
        return self._style.key

    def set_style_by_key(self, key: str, rotating: bool | None = None) -> bool:
        """Apply a stored style key.

        ``rotating`` restores the mode that was saved with it: True runs the
        rotation, False holds the look. Omitted, the key decides (only the
        rotation style keeps rotating).
        """
        order = [style.key for style in STYLES]
        if key not in order:
            return False
        self.set_style(order.index(key))
        self._pinned = (key != ROTATION_KEY) if rotating is None else (not rotating)
        return True

    @property
    def is_rotating(self) -> bool:
        """True while the rotation owns the look (a click blend is transient)."""
        return bool(self._style.morph_cycle) and not self._pinned

    # -- configuration -----------------------------------------------------
    @property
    def style_key(self) -> str:
        return self._style.key

    @property
    def style_label(self) -> str:
        return self._style.label

    def set_style(self, style_index: int, reset_history: bool = True) -> None:
        """Swap the look in place, keeping the widget usable in a gallery.

        ``reset_history=False`` keeps the level history, so finishing a click
        morph does not blank the ribbon for a frame.
        """
        style = STYLES[style_index % len(STYLES)]
        if style.key == self._style.key:
            return
        same_shape = len(style.layers) == len(self._style.layers)
        self._style = style
        if reset_history or not same_shape:
            self._history = self._history_for(style)
        # Clear morph state: a click landing mid-crossfade must not leave the
        # new style half-way into the previous one.
        self._cycle_index = 0
        self._cycle_time = 0.0
        self._morph_t = 0.0
        self.update()

    def _history_for(self, style: WaveStyle) -> list[deque[float]]:
        if style.key == DEFAULT_STYLE_KEY:
            return self._voice_history
        if style.key == ROTATION_KEY:
            return self._weave_history
        return [deque([0.0] * COLUMNS, maxlen=COLUMNS) for _ in style.layers]

    def set_ui_scale(self, scale: float) -> None:
        """Scale the layout to the pill's size so it stays proportional to the
        avatar: insets and line weights grow with the widget."""
        self._ui_scale = max(0.5, min(3.0, float(scale)))
        self.update()

    @property
    def left_inset(self) -> float:
        return BASE_LEFT_INSET * self._ui_scale

    @property
    def right_inset(self) -> float:
        return BASE_RIGHT_INSET * self._ui_scale

    def set_frame_interval(self, ms: int) -> None:
        self._frame_ms = max(16, int(ms))
        if self._running:
            self._timer.start(self._frame_ms)

    @staticmethod
    def style_count() -> int:
        return len(STYLES)

    @staticmethod
    def style_names() -> list[str]:
        return [style.label for style in STYLES]

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        """Begin animating (called from the player's show path)."""
        if not self._running:
            self._running = True
            self._last_tick = 0.0
            self._timer.start(self._frame_ms)
        self.update()

    def stop(self) -> None:
        self._running = False
        self._timer.stop()
        self._click_timer.stop()
        self.reset()

    def pause(self) -> None:
        """Freeze in place: keeps the current wave, stops advancing it."""
        self._running = False
        self._timer.stop()

    def reset(self) -> None:
        """Collapse to the flat resting state, the gif's frame 0."""
        self._clear_history()
        self._synth = _SynthVoice()
        self._real_level = None
        self._real_level_age = 0.0
        self._last_sample = 0.0
        self._last_bands = None
        self._sample_gap = 0.0
        self._hop_accum = 0.0
        self._pending_real.clear()
        self._cycle_index = 0
        self._cycle_time = self._morph_t = 0.0
        self.update()

    def _clear_history(self) -> None:
        for hist in (*self._history, *self._voice_history, *self._weave_history):
            hist.clear()
            hist.extend([0.0] * COLUMNS)

    # -- level input -------------------------------------------------------
    def push_level(self, level: float) -> None:
        """Feed a single measured 0..1 level."""
        self.push_levels([level])

    def push_levels(self, levels, bands=None) -> None:
        """Feed a batch of measured levels from the TTS output tap.

        The agent batches 20 ms RMS windows. Paint frames interpolate between
        these samples and keep scrolling during delivery gaps.
        """
        if not levels:
            return
        for index, value in enumerate(levels):
            try:
                sample = float(value)
            except (TypeError, ValueError):
                continue
            if math.isfinite(sample):
                self._real_level = max(0.0, min(1.0, sample))
                band_levels = None
                if bands and index < len(bands):
                    try:
                        low, mid, high = map(float, bands[index])
                        if all(math.isfinite(level) for level in (low, mid, high)):
                            band_levels = tuple(max(0.0, min(1.0, level)) for level in (low, mid, high))
                    except (TypeError, ValueError):
                        pass
                self._pending_real.append((self._real_level, band_levels))

    def advance(self, dt: float) -> None:
        """Advance the simulation manually (previews and tests)."""
        self._advance(dt)
        self.update()

    # -- internals ---------------------------------------------------------
    def _on_tick(self) -> None:
        from time import monotonic

        now = monotonic()
        # Cap the catch-up: after a stalled frame, replaying the whole gap in
        # one paint reads as a jump. Slightly slow is smoother than a jolt.
        dt = self._frame_ms / 1000.0 if not self._last_tick else min(0.05, now - self._last_tick)
        self._last_tick = now
        self._advance(dt)
        self.update()

    def _advance(self, dt: float) -> None:
        self._real_level_age += dt
        self._phase_a += dt * 2.1
        self._wave_time += dt
        self._spin += dt * 0.55
        drift = self._style.drift
        for index in range(len(self._weave_phase)):
            self._weave_phase[index] += dt * drift * (1.0 + 0.22 * index)
            # Accumulated carrier phase: changing the speed later changes the
            # rate only, never the position, so a morph cannot jolt the trace.
            self._carrier_phase[index] += dt * drift * 1.5 * (1.0 + 0.18 * index)

        if self._click_morph is not None:
            first, second, progress = self._click_morph
            progress = min(1.0, progress + dt / CLICK_MORPH_SECONDS)
            self._click_morph = None if progress >= 1.0 else (first, second, progress)

        if self._style.morph_cycle and not self._pinned:
            self._cycle_time += dt
            steps, self._cycle_time = divmod(self._cycle_time, self._style.morph_seconds)
            self._cycle_index = (self._cycle_index + int(steps)) % len(self._style.morph_cycle)
            span = max(0.1, self._style.morph_seconds * 0.22)
            self._morph_t = min(1.0, self._cycle_time / span)
        self._hop_accum += dt
        hop = WINDOW_SEC
        while self._hop_accum + 1e-9 >= hop:
            self._hop_accum = max(0.0, self._hop_accum - hop)
            if self._pending_real:
                self._last_sample, self._last_bands = self._pending_real.popleft()
                self._sample_gap = 0.0
            elif self._real_level is not None:
                self._sample_gap += hop
                if self._sample_gap > _LEVEL_HOLD_SEC:
                    self._last_sample = 0.0
                    self._last_bands = None
            elif self._real_level_age > 2 * BATCH_SEC:
                self._last_sample = self._synth.step(hop)
            self._push_hop(self._last_sample, self._last_bands)

    def _push_hop(self, energy: float, bands: tuple[float, ...] | None = None) -> None:
        voice_targets = (bands[2], bands[0], bands[1]) if bands else (energy,) * 3
        self._feed_history(self._voice_history, VOICE_NOTE_LAYERS, voice_targets)
        self._feed_history(self._weave_history, WEAVE_SILK_LAYERS, (energy,) * 3)
        if self._history is not self._voice_history and self._history is not self._weave_history:
            self._feed_history(self._history, self._style.layers, (energy,) * len(self._history))

    @staticmethod
    def _feed_history(history, layers, targets) -> None:
        for layer, hist, target in zip(layers, history, targets):
            previous = hist[-1] if hist else 0.0
            coeff = layer.attack if target > previous else layer.release
            hist.append(previous + (target - previous) * coeff)

    def active_style(self) -> WaveStyle:
        """The style to paint: body-morphed into the next one when mutating."""
        if self._click_morph is not None:
            first, second, progress = self._click_morph
            if first.key == second.key:
                return second
            if first.shape != second.shape:
                # A different painter (voice_note vs the weave family): there is
                # nothing to interpolate, so switch straight away rather than
                # holding one look for half the blend.
                return second
            eased = progress * progress * (3.0 - 2.0 * progress)
            return _lerp_body(first, second, eased)
        if self._pinned or not self._style.morph_cycle:
            return self._style
        first, second = self._rotation_pair()
        if self._morph_t >= 1.0:
            return second
        if first.weave_k != second.weave_k:
            return first if self._morph_t < 0.5 else second
        eased = self._morph_t * self._morph_t * (3.0 - 2.0 * self._morph_t)
        return _lerp_body(first, second, eased)

    def _rotation_pair(self) -> tuple[WaveStyle, WaveStyle]:
        cycle = self._style.morph_cycle
        return STYLES_BY_KEY[cycle[self._cycle_index]], STYLES_BY_KEY[cycle[(self._cycle_index + 1) % len(cycle)]]

    def _gate(self, value: float, style: WaveStyle | None = None) -> float:
        style = style or self._style
        return min(1.0, max(0.0, (value - style.floor) / (1.0 - style.floor)) * style.amp_gain)

    def _column_values(self, hist: deque[float], lag: float) -> list[float]:
        """Left-to-right amplitude: the newest sample sits on the centre axis and
        older samples ripple outward, so the wave reads as emanating from the
        voice rather than a spike entering from one edge."""
        values = list(hist)
        count = len(values)
        centre = (count - 1) / 2.0
        out: list[float] = []
        for i in range(count):
            distance = abs(i - centre)
            out.append(self._sample_history(values, lag + distance))
        return self._smooth(out)

    def _sample_history(self, values: list[float], age: float) -> float:
        index = min(len(values) - 1, len(values) - 2 - age + self._hop_accum / WINDOW_SEC)
        if index < 0:
            return 0.0
        before = int(index)
        return _lerp(values[before], values[min(before + 1, len(values) - 1)], index - before)

    @staticmethod
    def _smooth(values: list[float]) -> list[float]:
        """Twice-blurred envelope: hop-level steps would otherwise silhouette as
        a pixel staircase instead of smooth lobes."""
        current = values
        for _ in range(2):
            blurred = current[:]
            for i in range(1, len(current) - 1):
                blurred[i] = 0.25 * current[i - 1] + 0.5 * current[i] + 0.25 * current[i + 1]
            current = blurred
        return current

    # -- painting ----------------------------------------------------------
    def paintEvent(self, event) -> None:  # noqa: N802 (Qt casing)
        try:
            self._paint(event)
        except Exception:
            # An exception escaping a Qt paint event aborts the process (this
            # crashed the whole app once). Skip the frame and keep running.
            logger.exception("[VoiceWave] paint failed; skipping frame")

    def _paint(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(
            QPainter.RenderHint.Antialiasing,
            self._style.shape == "voice_note" or self.devicePixelRatioF() < 1.5,
        )
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Plus)

        width = self.width()
        height = self.height()
        if width <= 0 or height <= 0:
            painter.end()
            return

        left = self.left_inset
        right = max(left + 8.0, float(width) - self.right_inset)
        if self._style.shape == "voice_note":
            # Balance the reserved stop-button space on the other side so the
            # restored voice graphic is centred on the whole pill.
            left = max(left, width - right)
        content = right - left
        cx = left + content / 2.0
        cy = height / 2.0
        span = min(height * 0.5 - 5.0, content * 0.155)

        crossfading = False
        morph = self._click_morph
        if morph is not None and morph[0].shape != morph[1].shape:
            # Different painters (voice_note against a weave): dissolve the two
            # looks so a click flows into the first visualisation too.
            first, second, progress = morph
            crossfading = True
            self._paint_crossfade(
                painter, first, second,
                progress * progress * (3.0 - 2.0 * progress),
                width, right, content, height, cx, cy, span,
            )
        elif self._style.morph_cycle and not self._pinned:
            first, second = self._rotation_pair()
            if first.weave_k == second.weave_k:
                self._paint_weave(painter, content, height, cx, cy, span, self.active_style())
            else:
                mix = self._morph_t * self._morph_t * (3.0 - 2.0 * self._morph_t)
                crossfading = True
                self._paint_crossfade(
                    painter, first, second, mix,
                    width, right, content, height, cx, cy, span,
                )
        elif self._style.shape == "voice_note":
            self._paint_voice_note(painter, content, cx, cy, span)
        elif self._style.shape == "weave":
            self._paint_weave(painter, content, height, cx, cy, span)
        elif self._style.shape == "bars":
            self._paint_bars(painter, content, height, cx, cy, span)
        elif self._style.shape == "sphere":
            self._paint_sphere(painter, content, height, cx, cy, span)
        else:
            # Back to front so the additive stack burns out toward the viewer.
            for index in range(len(self._style.layers) - 1, -1, -1):
                self._paint_ribbon(painter, index, content, cx, cy, span)
            if self._style.reflection:
                self._paint_reflection(painter, content, height, cx, cy, span)

        if self._style.rest_line and not crossfading:
            # Mid-blend each look draws its own axis inside the crossfade, at that
            # look's opacity. Drawing it again here at full strength made the
            # incoming visualisation appear instantly instead of fading in.
            self._paint_rest_line(painter, left, right, cy)
        painter.end()

    def _paint_crossfade(
        self,
        painter: QPainter,
        first: WaveStyle,
        second: WaveStyle,
        mix: float,
        width: float,
        right: float,
        content: float,
        height: float,
        cx: float,
        cy: float,
        span: float,
    ) -> None:
        """Dissolve one look into another when they use different painters."""
        for style, opacity in ((first, 1.0 - mix), (second, mix)):
            if opacity <= 0.001:
                continue
            painter.save()
            painter.setOpacity(opacity)
            if style.shape == "voice_note":
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                voice_left = width - right
                voice_width = right - voice_left
                voice_span = min(height * 0.5 - 5.0, voice_width * 0.155)
                self._paint_voice_note(painter, voice_width, width / 2, cy, voice_span)
                self._paint_rest_line(painter, voice_left, right, cy)
            else:
                self._paint_weave(painter, content, height, cx, cy, span, style)
            painter.restore()

    def _paint_voice_note(self, painter: QPainter, content: float, cx: float, cy: float, span: float) -> None:
        """Paint the GIF's flat axis, asymmetric lobes and bright intersections."""
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
        painter.translate(cx + 10.0 * self._ui_scale, cy)
        painter.scale(1.30, 1.0)
        painter.translate(-content / 2, 0.0)
        painter.setPen(Qt.PenStyle.NoPen)
        count = 73
        positions = [i / (count - 1) for i in range(count)]
        bands = []

        def draw_band(top: list[float], bottom: list[float], color: str) -> None:
            if max(lower - upper for upper, lower in zip(top, bottom)) < 0.3 * self._ui_scale:
                return
            step = content / (count - 1)
            path = QPainterPath(QPointF(0.0, 0.0))
            for i in range(1, count - 1):
                path.quadTo(i * step, top[i], (i + 0.5) * step, (top[i] + top[i + 1]) / 2)
            path.lineTo(content, 0.0)
            for i in range(count - 2, 0, -1):
                path.quadTo(i * step, bottom[i], (i - 0.5) * step, (bottom[i] + bottom[i - 1]) / 2)
            path.closeSubpath()
            painter.fillPath(path, QColor(color))

        style = STYLES_BY_KEY[DEFAULT_STYLE_KEY]
        for index, (layer, history) in enumerate(zip(style.layers, self._voice_history)):
            values = self._smooth(list(history))
            top, bottom = [], []
            # Speech enters around the leading lobe and leaves a short trail.
            leading_edge = (0.595, 0.655, 0.62)[index]
            frequency = (16.0, 13.5, 15.0)[index]
            for u in positions:
                age = max(0.0, (leading_edge - u) * 38) + layer.lag
                taper = min(1.0, max(0.0, (0.76 - u) / 0.15), u / 0.22)
                taper = taper * taper * (3.0 - 2.0 * taper)
                phase = frequency * u + 1.4 * self._wave_time + 1.8 * index
                crest = math.cos(phase)
                energy = self._gate(self._sample_history(values, age), style)
                height = span * 0.61 * layer.gain * energy * taper
                # A broad bend carries the crest through the axis. Vary the
                # ribbon's thickness gently to keep it from pinching at peaks.
                offset = height * 0.43 * crest
                half_thickness = height * (0.26 + 0.17 * crest * crest)
                top.append(offset - half_thickness)
                bottom.append(offset + half_thickness)
            bands.append((top, bottom))
            draw_band(top, bottom, layer.color)

        # Use the reference GIF's overlap colours on the actual shared geometry.
        for indices, color in (((0, 1), "#B963F5"), ((0, 2), "#01FEF7"),
                               ((1, 2), "#C9FEE7"), ((0, 1, 2), "#E0FEFE")):
            top, bottom = [], []
            for point in range(count):
                upper = max(bands[i][0][point] for i in indices)
                lower = min(bands[i][1][point] for i in indices)
                if lower < upper:
                    upper = lower = (upper + lower) / 2
                top.append(upper)
                bottom.append(lower)
            draw_band(top, bottom, color)
        painter.restore()

    def _paint_ribbon(
        self,
        painter: QPainter,
        index: int,
        content: float,
        cx: float,
        cy: float,
        span: float,
    ) -> None:
        style = self._style
        layer = style.layers[index]
        env = self._column_values(self._history[index], layer.lag)
        if not any(env):
            return

        depth = layer.depth
        scale_y = 1.0 - 0.08 * depth
        scale_x = 1.0 - style.spread * depth
        dy = -style.lift * depth
        dx = 1.6 * depth
        tilt = -style.tilt * depth

        half_w = (content * 0.5) * scale_x

        top: list[QPointF] = []
        bottom: list[QPointF] = []
        for i, value in enumerate(env):
            u = i / (len(env) - 1)
            taper = math.sin(math.pi * u) ** style.taper
            detail = 1.0 - style.detail + style.detail * math.sin(u * 9.0 + self._phase_a)
            amp = self._gate(value) * layer.gain * span * scale_y * taper * detail
            x = -half_w + 2.0 * half_w * u
            top.append(QPointF(x, -amp))
            bottom.append(QPointF(x, amp))

        path = QPainterPath(top[0])
        for point in top[1:]:
            path.lineTo(point)
        for point in reversed(bottom):
            path.lineTo(point)
        path.closeSubpath()

        painter.save()
        painter.translate(cx + dx, cy + dy)
        painter.rotate(tilt)

        colour = QColor(layer.color)
        if layer.fill > 0.0:
            peak = max((abs(p.y()) for p in top), default=1.0) or 1.0
            gradient = QLinearGradient(0.0, -peak, 0.0, peak)
            for stop, scale in ((0.0, 1.0), (0.18, 0.94), (0.5, 0.62), (0.82, 0.94), (1.0, 1.0)):
                band = QColor(colour)
                band.setAlphaF(layer.fill * scale)
                gradient.setColorAt(stop, band)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(gradient)
            painter.drawPath(path)

        # Cheap glow: widening passes instead of a blur filter, stroked on both
        # edges so the ribbon reads as a lit ridge and not a dark mass.
        upper = QPainterPath(top[0])
        for point in top[1:]:
            upper.lineTo(point)
        lower = QPainterPath(bottom[0])
        for point in bottom[1:]:
            lower.lineTo(point)

        glow = style.glow
        for pen_width, alpha in ((0.8, layer.stroke), (2.4, layer.stroke * 0.34), (5.0, layer.stroke * 0.11)):
            stroke = QColor(colour)
            stroke.setAlphaF(min(1.0, alpha * (1.0 - 0.22 * depth)))
            pen = QPen(stroke, pen_width * glow * (1.0 - 0.25 * depth))
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(upper)
            painter.drawPath(lower)

        painter.restore()

    def _paint_weave(
        self,
        painter: QPainter,
        content: float,
        height: float,
        cx: float,
        cy: float,
        span: float,
        style: WaveStyle | None = None,
        alpha_scale: float = 1.0,
    ) -> None:
        """Three ribbons carrying a signal, not a sliding sine.

        Each ribbon is a waveform trace: three incommensurate carriers beat
        against each other so the line is irregular the way real audio is, its
        amplitude follows the level envelope, and the phases advance so the
        trace scrolls. The band is a variable-width tube swept along a
        Catmull-Rom-smoothed centreline, so edges stay soft instead of
        stair-stepping through a polygon per sample.
        """
        style = style or self.active_style()
        columns = self._column_values(self._history[0], 0)
        count = len(columns)
        if count < 4 or not any(columns):
            return

        left = cx - content * 0.5
        passes = ((1.0, 1.0),)

        frequencies = style.weave_k or MORPH_FREQUENCIES
        for wave, layer in enumerate(style.layers):
            frequency = frequencies[wave % len(frequencies)]
            phase = self._weave_phase[wave % len(self._weave_phase)]
            values = self._column_values(self._history[wave], layer.lag)
            colour = QColor(layer.color)
            baseline = (wave - (len(style.layers) - 1) / 2.0) * span * 0.06
            travel = self._carrier_phase[wave % len(self._carrier_phase)]

            raw: list[tuple[float, float, float]] = []
            for i in range(count):
                u = i / (count - 1)
                gated = self._gate(values[i], style)
                # Accumulated travel, not speed * wall-clock: a change of speed
                # alters the rate only, so the trace never jumps sideways.
                shape = (
                    0.62 * math.sin(math.tau * (frequency * u - travel))
                    + 0.28 * math.sin(math.tau * (frequency * 1.73 * u - travel * 1.6) + 1.1 + phase * 0.15)
                    + 0.18 * math.sin(math.tau * (frequency * 2.71 * u - travel * 2.3) + 2.3 + phase * 0.25)
                )
                shape /= 1.08
                shape *= 1.0 + 0.10 * math.sin(self._wave_time * 0.9 + wave * 2.1)
                if style.harmonics:
                    drive = 1.0 + 1.6 * style.harmonics
                    shape = math.tanh(shape * drive) / math.tanh(drive)
                edge = math.sin(math.pi * max(0.0, min(1.0, u))) ** 0.7
                y = baseline * edge + shape * span * 0.86 * gated * edge
                thickness = (
                    span
                    * style.weave_band
                    * (0.55 + 0.45 * gated)
                    * (0.70 + 1.10 * abs(shape))
                    * edge
                )
                raw.append((left + content * u, cy + y, thickness))

            # Fit inside the pill by scaling, so a loud crest is never sliced.
            peak = max(abs(y - cy) + thick * passes[-1][0] for _, y, thick in raw) or 1.0
            allowed = height * 0.5 - 2.5
            if peak > allowed:
                fit = allowed / peak
                raw = [(x, cy + (y - cy) * fit, thick * fit) for x, y, thick in raw]

            centre_line = self._catmull(raw, 1)

            # Sweep a tube along the smoothed centreline using its normals.
            tube: list[QPointF] = []
            for index, (x, y, thick) in enumerate(centre_line):
                ahead = centre_line[min(len(centre_line) - 1, index + 1)]
                behind = centre_line[max(0, index - 1)]
                dx = ahead[0] - behind[0]
                dy = ahead[1] - behind[1]
                length = math.hypot(dx, dy) or 1.0
                nx, ny = -dy / length, dx / length
                tube.append(QPointF(x + nx * thick, y + ny * thick))
            lower: list[QPointF] = []
            for index, (x, y, thick) in enumerate(centre_line):
                ahead = centre_line[min(len(centre_line) - 1, index + 1)]
                behind = centre_line[max(0, index - 1)]
                dx = ahead[0] - behind[0]
                dy = ahead[1] - behind[1]
                length = math.hypot(dx, dy) or 1.0
                nx, ny = -dy / length, dx / length
                lower.append(QPointF(x - nx * thick, y - ny * thick))

            neighbour = QColor(style.layers[(wave + 1) % len(style.layers)].color)
            gradient = QLinearGradient(left, 0.0, left + content, 0.0)
            stops = 10
            for step in range(stops + 1):
                u = step / stops
                shimmer = 0.5 + 0.25 * math.sin((u * 9.0 + wave * 1.7) * math.tau * 0.17)
                shimmer += 0.25 * math.sin((u * 31.0 + wave * 3.1) * math.tau * 0.11)
                alpha = layer.fill * (1.0 - style.shimmer + style.shimmer * shimmer)
                alpha *= math.sin(math.pi * max(0.0, min(1.0, u))) ** 0.6
                band = QColor(colour)
                if shimmer > 0.5:
                    mix = (shimmer - 0.5) * 0.6
                    band = QColor(
                        int(colour.red() + (neighbour.red() - colour.red()) * mix),
                        int(colour.green() + (neighbour.green() - colour.green()) * mix),
                        int(colour.blue() + (neighbour.blue() - colour.blue()) * mix),
                    )
                band.setAlphaF(max(0.0, min(1.0, alpha * 0.62 * alpha_scale)))
                gradient.setColorAt(min(1.0, u), band)

            core = QPainterPath(QPointF(centre_line[0][0], centre_line[0][1]))
            for x, y, _thick in centre_line[1:]:
                core.lineTo(QPointF(x, y))

            # Three draws per ribbon, not six: a filled body, one soft edge
            # stroke and the bright core. The polygon passes this replaced cost
            # ~10 ms a frame, which made the paint timer miss and judder.
            # One merged shape: from the axis, out along the top edge, back
            # along the bottom edge. That is the filled lobe plus the tube in a
            # single draw; two overlapping fills cost nearly twice as much.
            body = QPainterPath(QPointF(centre_line[0][0], cy))
            for point in tube:
                body.lineTo(point)
            for point in reversed(lower):
                body.lineTo(point)
            body.closeSubpath()

            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(gradient)
            painter.drawPath(body)

            if style.glow > 0.0:
                # Hairline core only. A wide round-joined pen costs ~3.5 ms a
                # frame at retina scale, which is what made the timer miss.
                foreground = QColor(colour)
                foreground.setAlphaF(min(1.0, 0.60 * style.glow * alpha_scale))
                pen = QPen(foreground, max(1.0, min(2.4, self._ui_scale)))
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                pen.setJoinStyle(Qt.PenJoinStyle.BevelJoin)
                painter.setPen(pen)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawPath(core)

    @staticmethod
    def _catmull(points: list[tuple[float, float, float]], samples: int) -> list[tuple[float, float, float]]:
        """Catmull-Rom upsample of (x, y, thickness): smooth curves instead of a
        polygon with a corner at every sample."""
        if len(points) < 3:
            return list(points)

        def spline(p0: float, p1: float, p2: float, p3: float, t: float) -> float:
            t2 = t * t
            t3 = t2 * t
            return 0.5 * (
                (2.0 * p1)
                + (-p0 + p2) * t
                + (2.0 * p0 - 5.0 * p1 + 4.0 * p2 - p3) * t2
                + (-p0 + 3.0 * p1 - 3.0 * p2 + p3) * t3
            )

        out: list[tuple[float, float, float]] = []
        for i in range(len(points) - 1):
            p0 = points[max(0, i - 1)]
            p1 = points[i]
            p2 = points[i + 1]
            p3 = points[min(len(points) - 1, i + 2)]
            for step in range(samples):
                t = step / samples
                out.append(
                    (
                        spline(p0[0], p1[0], p2[0], p3[0], t),
                        spline(p0[1], p1[1], p2[1], p3[1], t),
                        spline(p0[2], p1[2], p2[2], p3[2], t),
                    )
                )
        out.append(points[-1])
        return out

    def _paint_bars(
        self,
        painter: QPainter,
        content: float,
        height: float,
        cx: float,
        cy: float,
        span: float,
    ) -> None:
        """Mirrored equaliser bars, one offset stack per colour for depth."""
        style = self.active_style()
        front = self._column_values(self._history[0], 0)
        if not any(front):
            return

        bar_pitch = content / len(front)
        bar_width = max(1.4, bar_pitch * 0.42)

        for index in range(len(style.layers) - 1, -1, -1):
            layer = style.layers[index]
            env = self._column_values(self._history[index], layer.lag)
            depth = layer.depth
            scale = 1.0 - 0.16 * depth
            dy = -style.lift * depth
            colour = QColor(layer.color)

            for i, value in enumerate(env):
                amp = self._gate(value) * layer.gain * span * scale
                if amp < 0.6:
                    continue
                u = i / (len(env) - 1)
                edge = math.sin(math.pi * u) ** 0.6
                amp *= edge
                x = cx - content * 0.5 + bar_pitch * (i + 0.5)
                alpha = layer.fill * (0.45 + 0.55 * edge) * (1.0 - 0.20 * depth)
                stroke = QColor(colour)
                stroke.setAlphaF(alpha)
                pen = QPen(stroke, bar_width)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                painter.setPen(pen)
                painter.drawLine(QPointF(x, cy + dy - amp), QPointF(x, cy + dy + amp))

    def _paint_sphere(
        self,
        painter: QPainter,
        content: float,
        height: float,
        cx: float,
        cy: float,
        span: float,
    ) -> None:
        """Rotating wireframe orb. Latitude rings and meridians are displaced by
        the level history, which reads as a 3D object breathing with the voice."""
        style = self._style
        env = self._column_values(self._history[0], 0)
        radius = min(span * 1.55, height * 0.42, content * 0.22)
        if radius <= 2.0:
            return

        painter.save()
        painter.setClipRect(
            int(cx - radius - 2.0),
            int(cy - radius - 2.0),
            int(2.0 * radius + 4.0),
            int(2.0 * radius + 4.0),
        )

        energy = sum(env) / max(1, len(env))
        wobble = 1.0 + 0.22 * self._gate(energy)

        ring_count = len(style.layers)
        for ring in range(ring_count):
            layer = style.layers[ring]
            t = (ring + 1) / (ring_count + 1)
            ring_radius = radius * math.sin(math.pi * t) * wobble
            if ring_radius <= 0.5:
                continue
            dip = -style.lift * layer.depth * 0.8
            colour = QColor(layer.color)
            # Latitude ellipse: vertical squash suggests a tilted camera.
            squash = 0.30 + 0.22 * math.sin(math.pi * t)
            alpha = min(1.0, layer.stroke * (0.35 + 0.65 * math.sin(math.pi * t)))
            for pen_width, scale_alpha in ((0.7, 0.55), (2.2, 0.16), (4.6, 0.05)):
                stroke = QColor(colour)
                stroke.setAlphaF(min(1.0, alpha * scale_alpha * style.glow))
                pen = QPen(stroke, pen_width * style.glow)
                painter.setPen(pen)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawEllipse(
                    QPointF(cx, cy + dip),
                    ring_radius,
                    max(1.0, ring_radius * squash),
                )

        # Meridians: vertical arcs, phase-shifted so the orb spins.
        meridians = 10
        history = list(self._history[0])
        points_per_meridian = 22
        for m in range(meridians):
            phase = (m / meridians) * math.tau + self._spin
            depth_cos = math.cos(phase)
            layer = style.layers[m % len(style.layers)]
            colour = QColor(layer.color)
            stroke = QColor(colour)
            stroke.setAlphaF(min(1.0, 0.55 * style.glow * (0.30 + 0.50 * abs(depth_cos))))
            pen = QPen(stroke, 0.9 * style.glow)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)

            path = QPainterPath()
            first = True
            for k in range(points_per_meridian):
                v = k / (points_per_meridian - 1)
                y = -math.cos(math.pi * v) * radius * 0.94
                sample = history[int(abs(y / max(1.0, radius)) * (len(history) - 1))] if history else 0.0
                swell = 1.0 + 0.22 * self._gate(sample)
                x = math.sin(math.pi * v) * radius * depth_cos * swell
                point = QPointF(cx + x, cy + y)
                if first:
                    path.moveTo(point)
                    first = False
                else:
                    path.lineTo(point)
            painter.drawPath(path)

        painter.restore()

    def _paint_reflection(
        self,
        painter: QPainter,
        content: float,
        height: float,
        cx: float,
        cy: float,
        span: float,
    ) -> None:
        """A thin glossy echo under the axis sells the depth harder than geometry."""
        style = self._style
        layer = style.layers[0]
        env = self._column_values(self._history[0], layer.lag)
        if not any(env):
            return

        edge = QPainterPath()
        for i, value in enumerate(env):
            u = i / (len(env) - 1)
            taper = math.sin(math.pi * u) ** style.taper
            amp = self._gate(value) * layer.gain * span * taper
            point = QPointF(-content * 0.5 + content * u, -amp)
            if i == 0:
                edge.moveTo(point)
            else:
                edge.lineTo(point)

        painter.save()
        painter.setClipRect(0, int(cy), int(cx + content * 0.5), int(height - cy))
        painter.translate(cx, cy)
        painter.scale(1.0, -0.34)

        colour = QColor(layer.color)
        colour.setAlphaF(0.22)
        pen = QPen(colour, 1.6)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(edge)
        painter.restore()

    def _paint_rest_line(self, painter: QPainter, left: float, right: float, cy: float) -> None:
        """The razor-flat resting axis, ending before the stop button."""
        gradient = QLinearGradient(left, 0.0, right, 0.0)
        for stop, alpha in ((0.02, 0.0), (0.28, 0.30), (0.5, 0.62), (0.72, 0.30), (0.99, 0.0)):
            colour = QColor(255, 255, 255)
            colour.setAlphaF(alpha)
            gradient.setColorAt(stop, colour)
        pen = QPen(gradient, 1.0)
        painter.setPen(pen)
        painter.drawLine(QPointF(left, cy), QPointF(right, cy))
