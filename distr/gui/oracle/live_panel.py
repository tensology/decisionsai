"""Skydive-style floating panel for Decisions Live sessions.

Opened from the Oracle right-click context menu. Always uses all currently
attached screens plus Decisions' existing Audio settings (Preferences > General
& Audio) and configured provider keys (Preferences > Third Party Vendors) as
the single source of truth, without duplicating web UI settings. Discloses
every shared display, audio source, and control scope before Start, shows
active-source indicators while live, never silently captures newly plugged-in
displays mid-session, and stops fail-closed if any shared display disconnects.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import platform
from typing import Any, Callable, Optional, Sequence

from PyQt6 import QtCore, QtGui, QtWidgets

from distr.core.agent.services.s2s import (
    LiveS2SModelOption,
    list_live_s2s_models,
    resolve_live_s2s_selection,
)

logger = logging.getLogger(__name__)

# Keep on-screen model replies bounded so the panel height stays bounded.
_MODEL_TRANSCRIPT_MAX_CHARS = 280


@dataclass(frozen=True)
class LiveDisplayOption:
    """Explicit display selectable for multi-display live screen sharing."""

    display_id: str
    name: str
    width: int
    height: int
    x: int = 0
    y: int = 0
    is_primary: bool = False
    scale_factor: Optional[float] = 1.0

    @property
    def label(self) -> str:
        scale_str = f" @ {self.scale_factor:g}x" if self.scale_factor is not None else ""
        suffix = " (Primary)" if self.is_primary else ""
        return f"{self.name} ({self.width}x{self.height}{scale_str}){suffix}"


@dataclass(frozen=True)
class LiveMicOption:
    """Microphone device reference sourced from Decisions Audio settings."""

    device_id: str
    name: str


@dataclass(frozen=True)
class LiveSessionSelection:
    """Immutable snapshot of the user's disclosed live session configuration."""

    provider: str
    model: str
    model_label: str
    model_implemented: bool
    displays: tuple[LiveDisplayOption, ...]
    microphone: Optional[LiveMicOption]
    system_audio: bool
    desktop_control: bool = False
    output_device: str = "System Default"
    initial_goal: str = ""

    @property
    def display(self) -> Optional[LiveDisplayOption]:
        """Single opted-in display if exactly one is selected, else first opted-in (or None)."""
        return self.displays[0] if self.displays else None

    @property
    def display_ids(self) -> tuple[str, ...]:
        return tuple(d.display_id for d in self.displays)

    def has_any_source(self) -> bool:
        return bool(self.displays or self.microphone is not None or self.system_audio)

    def disclosure_text(self) -> str:
        """Human-readable pre-Start disclosure naming every opted-in display, audio source, and control scope."""
        parts: list[str] = []
        if len(self.displays) == 1:
            d = self.displays[0]
            parts.append(f'Display "{d.label}" [id {d.display_id}]')
        elif len(self.displays) > 1:
            names = ", ".join(f'"{d.name}" [id {d.display_id}]' for d in self.displays)
            parts.append(f"{len(self.displays)} displays ({names})")
        if self.microphone is not None:
            parts.append(f'Mic "{self.microphone.name}" (Audio settings)')
        if self.system_audio:
            parts.append("Mac system audio")
        if not parts:
            return "No sources selected. Enable at least one display, microphone, or Mac system audio."
        if self.desktop_control:
            if len(self.displays) == 1:
                mode = (
                    f"Desktop control ON: pointer pinned to display {self.displays[0].display_id}; "
                    "background input, permission required for each foreground action"
                )
            elif len(self.displays) > 1:
                ids = ", ".join(d.display_id for d in self.displays)
                mode = (
                    f"Desktop control ON: pointer confined to shared displays [{ids}]; "
                    "background input, permission required for each foreground action"
                )
            else:
                mode = (
                    "Desktop control ON: no displays shared (pointer actions blocked); "
                    "background input, permission required for each foreground action"
                )
        else:
            mode = "Read-only"
        return "Will share: " + " | ".join(parts) + f" ({mode})"

    def active_source_badges(self) -> list[str]:
        """Short active-source indicator labels shown while the session is live."""
        badges: list[str] = []
        if len(self.displays) == 1:
            badges.append(f"Display: {self.displays[0].name} [id {self.displays[0].display_id}]")
        elif len(self.displays) > 1:
            names = ", ".join(f"{d.name} [{d.display_id}]" for d in self.displays)
            badges.append(f"Displays ({len(self.displays)}): {names}")
        if self.microphone is not None:
            badges.append(f"Mic: {self.microphone.name}")
        if self.system_audio:
            badges.append("Mac system audio")
        if self.desktop_control:
            badges.append("Control: Desktop actions enabled")
        return badges


_KNOWN_CHORD_EFFECTS: dict[frozenset[str], str] = {
    frozenset({"cmd", "w"}): "Likely effect: close the active window or tab (exact item depends on focus).",
    frozenset({"command", "w"}): "Likely effect: close the active window or tab (exact item depends on focus).",
    frozenset({"ctrl", "w"}): "Likely effect: close the active window or tab (exact item depends on focus).",
    frozenset({"cmd", "q"}): "Likely effect: quit the active application (exact app depends on focus).",
    frozenset({"command", "q"}): "Likely effect: quit the active application (exact app depends on focus).",
    frozenset({"alt", "f4"}): "Likely effect: close the active window or application.",
    frozenset({"cmd", "shift", "w"}): "Likely effect: close the active window or all tabs in the focused app.",
    frozenset({"command", "shift", "w"}): "Likely effect: close the active window or all tabs in the focused app.",
}


def format_confirmation_prompt(
    tool_name: str,
    args: Optional[dict[str, Any]],
    reason: str,
) -> str:
    """Format a plain-language confirmation prompt preserving exact action/target and explicit unknowns."""
    tool = str(tool_name or "action").strip()
    a = args if isinstance(args, dict) else {}

    detail = ""
    if "keys" in a and str(a["keys"]).strip():
        detail = f" ({str(a['keys']).strip()})"
    elif "text" in a and str(a["text"]).strip():
        snippet = str(a["text"]).strip()
        if len(snippet) > 40:
            snippet = snippet[:37] + "..."
        detail = f' ("{snippet}")'
    elif "executable" in a and str(a["executable"]).strip():
        detail = f' ("{str(a["executable"]).strip()}")'
    elif "x" in a and "y" in a:
        detail = f" at ({a['x']}, {a['y']})"

    target_parts: list[str] = []
    if a.get("display_id"):
        target_parts.append(f"display {a['display_id']}")
    target_suffix = f" on {', '.join(target_parts)}" if target_parts else ""

    provenance_note = ""
    raw_target = str(a.get("target") or a.get("process_name") or "").strip()
    verified_target = str(a.get("verified_target") or "").strip()
    if verified_target:
        provenance_note = f' (verified target: "{verified_target}")'
    elif raw_target:
        if a.get("target_verified") is True:
            provenance_note = f' (verified target: "{raw_target}")'
        else:
            provenance_note = f' (model-described target: "{raw_target}", unverified)'

    header = f"Allow {tool}{detail}{target_suffix}{provenance_note}?"

    effect = ""
    if tool.lower() == "press_keys" and "keys" in a:
        chord = frozenset(
            k.strip().lower()
            for k in str(a["keys"]).replace("+", ",").split(",")
            if k.strip()
        )
        effect = _KNOWN_CHORD_EFFECTS.get(chord, "")

    if not effect:
        norm_reason = str(reason or "").strip().lower()
        if norm_reason == "close_combo_requires_confirm":
            effect = "Likely effect: close a window, tab, or app (exact target depends on focus)."
        else:
            effect = "Effect cannot be determined automatically; confirm before allowing."

    if reason == "foreground_once":
        if tool == "select_browser_tab":
            return f"Switch your current Brave tab to {a.get('name')}?\nLive will leave your pointer where it is."
        action = tool.replace("_", " ")
        if tool == "click" and a.get("action") in ("double_click", "right_click"):
            action = a["action"].replace("_", "-")
        if tool == "drag":
            detail = f" from ({a.get('from_x')}, {a.get('from_y')}) to ({a.get('to_x')}, {a.get('to_y')})"
        elif tool == "scroll":
            detail = f" {a.get('direction', 'down')}{detail}"
        elif tool == "type_text":
            detail = f" ({len(str(a.get('text') or ''))} characters)"
        elif tool == "focus_window":
            action = "bring a window forward"
        warning = "This can move your pointer or change the active window."
        if tool in {"press_keys", "type_text"}:
            warning = "This uses your active window and may replace your clipboard."
        owner = a.get("_live_owner")
        if owner:
            provenance_note = f" in {owner}"
        return f"Allow Live to {action}{detail}{target_suffix}{provenance_note} once?\n{warning}"
    return f"{header}\n{effect}"


def discover_displays() -> list[LiveDisplayOption]:
    """List currently attached displays using Qt screen metadata (no capture)."""
    app = QtWidgets.QApplication.instance()
    if app is None:
        return []
    primary = app.primaryScreen()
    displays: list[LiveDisplayOption] = []
    for idx, screen in enumerate(app.screens()):
        geo = screen.geometry()
        name = (screen.name() or "").strip() or f"Display {idx + 1}"
        display_id = f"screen-{idx + 1}"
        if platform.system() == "Darwin":
            try:
                import Quartz

                err, ids, count = Quartz.CGGetActiveDisplayList(16, None, None)
                for did in (ids or [])[: count or 0]:
                    b = Quartz.CGDisplayBounds(did)
                    if (
                        int(b.origin.x) == geo.x()
                        and int(b.origin.y) == geo.y()
                        and int(b.size.width) == geo.width()
                        and int(b.size.height) == geo.height()
                    ):
                        display_id = str(int(did))
                        break
            except Exception:
                pass
        displays.append(
            LiveDisplayOption(
                display_id=display_id,
                name=name,
                width=int(geo.width()),
                height=int(geo.height()),
                x=int(geo.x()),
                y=int(geo.y()),
                is_primary=(screen == primary),
                scale_factor=float(screen.devicePixelRatio() or 1.0),
            )
        )
    return displays


def load_saved_live_selection() -> Optional[tuple[str, str]]:
    """Saved Live provider/model from LLMs > Computer Use / Live, or None when unset."""
    try:
        from distr.core.settings import load_settings_from_db

        settings = load_settings_from_db() or {}
    except Exception:
        return None
    provider = str(settings.get("live_provider") or "").strip().lower()
    model = str(settings.get("live_model") or "").strip()
    return (provider, model) if provider and model else None


def load_decisions_audio_settings() -> dict[str, str]:
    """Read input_device and output_device from Decisions settings (single source of truth)."""
    try:
        from distr.core.utils import load_settings_from_db

        settings = load_settings_from_db() or {}
        return {
            "input_device": str(settings.get("input_device") or "System Default").strip() or "System Default",
            "output_device": str(settings.get("output_device") or "System Default").strip() or "System Default",
        }
    except Exception:
        return {"input_device": "System Default", "output_device": "System Default"}


def is_mac_system_audio_available() -> bool:
    """Return True when macOS ScreenCaptureKit system-audio helper is present."""
    if platform.system() != "Darwin":
        return False
    try:
        from distr.core.integrations.telegram.webrtc_screen import system_audio_available

        return bool(system_audio_available())
    except Exception:
        return False


_PANEL_STYLESHEET = """
QWidget#LiveDesktopPanel {
    background-color: #1b2140;
    border: 1px solid rgba(255, 255, 255, 42);
    border-radius: 12px;
    color: #ececf1;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    font-size: 13px;
}
QLabel#LiveTitle {
    color: #ececf1;
    font-size: 14px;
    font-weight: 600;
}
QLabel#LiveFieldLabel {
    color: #a5acc5;
    font-size: 12px;
    font-weight: 500;
}
QLabel#LiveStatusBadge {
    border-radius: 9px;
    padding: 2px 8px;
    font-size: 11px;
    font-weight: 600;
}
QFrame#LiveDisplaysBox {
    background-color: #0d1642;
    border: 1px solid rgba(255, 255, 255, 32);
    border-radius: 8px;
}
QLabel#LiveDisclosure {
    background-color: #0d1642;
    border: 1px solid rgba(255, 255, 255, 32);
    border-radius: 8px;
    padding: 8px 10px;
    color: #a5acc5;
    font-size: 12px;
}
QLabel#LiveNotice {
    background-color: rgba(245, 158, 11, 38);
    border: 1px solid rgba(245, 158, 11, 96);
    border-radius: 8px;
    padding: 6px 10px;
    color: #fbbf24;
    font-size: 12px;
}
QLabel#LiveError {
    background-color: rgba(239, 68, 68, 42);
    border: 1px solid rgba(239, 68, 68, 110);
    border-radius: 8px;
    padding: 6px 10px;
    color: #fca5a5;
    font-size: 12px;
}
QLabel#LiveModelDisplay {
    color: #ececf1;
    font-size: 12px;
    padding: 5px 2px;
}
QComboBox {
    background-color: #0d1642;
    color: #ececf1;
    border: 1px solid rgba(255, 255, 255, 52);
    border-radius: 6px;
    padding: 5px 8px;
    min-height: 22px;
}
QComboBox:disabled {
    color: #727b9a;
    border-color: rgba(255, 255, 255, 22);
}
QComboBox QAbstractItemView {
    background-color: #0d1642;
    color: #ececf1;
    selection-background-color: #28315e;
    border: 1px solid rgba(255, 255, 255, 52);
}
QCheckBox {
    color: #ececf1;
    spacing: 6px;
}
QCheckBox:disabled {
    color: #727b9a;
}
QPushButton#LiveCloseBtn {
    background: transparent;
    color: #a5acc5;
    border: none;
    border-radius: 6px;
    font-size: 15px;
    font-weight: 600;
    min-width: 24px;
    min-height: 24px;
}
QPushButton#LiveCloseBtn:hover {
    background-color: rgba(255, 255, 255, 26);
    color: #ececf1;
}
QPushButton#LiveLinkBtn {
    background: transparent;
    color: #fb923c;
    border: none;
    padding: 2px 4px;
    font-size: 12px;
    font-weight: 500;
}
QPushButton#LiveLinkBtn:hover {
    color: #fdba74;
    text-decoration: underline;
}
QPushButton#LiveIconBtn {
    background-color: #1e2756;
    border: 1px solid #34407e;
    border-radius: 7px;
    padding: 0px;
}
QPushButton#LiveIconBtn:hover {
    background-color: #28336b;
    border: 1px solid #fb923c;
}
QPushButton#LiveIconBtn:disabled {
    background-color: #18204a;
    border: 1px solid #28315e;
}
QLabel#LiveControlStatus {
    color: #fb923c;
    font-size: 12px;
    font-weight: 600;
}
QPushButton#LiveStartBtn {
    background-color: #f97316;
    color: #0d1642;
    border: none;
    border-radius: 8px;
    padding: 8px 14px;
    font-size: 13px;
    font-weight: 600;
    min-height: 34px;
}
QPushButton#LiveStartBtn:hover {
    background-color: #fb923c;
}
QPushButton#LiveStartBtn:disabled {
    background-color: #28315e;
    color: #727b9a;
}
QPushButton#LiveStartBtn[active="true"] {
    background-color: rgba(239, 68, 68, 56);
    color: #fca5a5;
    border: 1px solid rgba(239, 68, 68, 128);
}
QPushButton#LiveStartBtn[active="true"]:hover {
    background-color: rgba(239, 68, 68, 82);
}
QPushButton#LiveInterruptBtn {
    background-color: #28315e;
    color: #ececf1;
    border: 1px solid rgba(255, 255, 255, 52);
    border-radius: 8px;
    padding: 8px 12px;
    font-size: 13px;
    font-weight: 600;
    min-height: 34px;
}
QPushButton#LiveInterruptBtn:hover {
    background-color: #323d73;
}
QLabel#LiveActivity {
    background-color: #0d1642;
    border: 1px solid rgba(255, 255, 255, 32);
    border-radius: 8px;
    padding: 6px 10px;
    color: #ececf1;
    font-size: 12px;
}
QFrame#LiveConfirmBox {
    background-color: rgba(245, 158, 11, 34);
    border: 1px solid rgba(245, 158, 11, 115);
    border-radius: 8px;
}
QLabel#LiveConfirmText {
    color: #fbbf24;
    font-size: 12px;
    font-weight: 500;
}
QPushButton#LiveConfirmDenyBtn {
    background-color: #28315e;
    color: #ececf1;
    border: 1px solid rgba(255, 255, 255, 52);
    border-radius: 6px;
    padding: 5px 10px;
    font-size: 12px;
    font-weight: 600;
}
QPushButton#LiveConfirmAllowBtn {
    background-color: #f97316;
    color: #0d1642;
    border: none;
    border-radius: 6px;
    padding: 5px 10px;
    font-size: 12px;
    font-weight: 600;
}
QLineEdit#LiveJankNote {
    background-color: #0d1642;
    color: #ececf1;
    border: 1px solid rgba(255, 255, 255, 44);
    border-radius: 6px;
    padding: 4px 8px;
    font-size: 11px;
    min-height: 24px;
}
QLineEdit#LiveJankNote:focus {
    border: 1px solid #fb923c;
}
QPushButton#LiveJankBtn {
    background-color: #28315e;
    color: #ececf1;
    border: 1px solid rgba(255, 255, 255, 52);
    border-radius: 6px;
    padding: 4px 8px;
    font-size: 11px;
    font-weight: 600;
    min-height: 24px;
}
QPushButton#LiveJankBtn:hover,
QPushButton#LiveJankBtn:focus {
    background-color: #323d73;
    border: 1px solid #fb923c;
}
"""


def _live_icon(kind: str, size: int = 18) -> QtGui.QIcon:
    """Crisp line icon ("gear" for Providers, "audio" for Audio settings), drawn at 3x for Retina."""
    scale = 3
    pm = QtGui.QPixmap(size * scale, size * scale)
    pm.fill(QtCore.Qt.GlobalColor.transparent)
    pt = QtGui.QPainter(pm)
    pt.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
    pt.scale(scale, scale)
    color = QtGui.QColor("#e2e8f0")
    pen = QtGui.QPen(color, 1.6)
    pen.setCapStyle(QtCore.Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(QtCore.Qt.PenJoinStyle.RoundJoin)
    c = size / 2.0
    if kind == "gear":
        pt.setPen(pen)
        pt.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        teeth = QtGui.QPainterPath()
        import math as _m
        outer, inner = 8.0, 6.0
        steps = 8
        pts = []
        for i in range(steps):
            base = 2 * _m.pi * i / steps
            for frac, r in ((-0.22, inner), (-0.12, outer), (0.12, outer), (0.22, inner)):
                a = base + frac * (2 * _m.pi / steps)
                pts.append(QtCore.QPointF(c + r * _m.cos(a), c + r * _m.sin(a)))
        teeth.moveTo(pts[0])
        for q in pts[1:]:
            teeth.lineTo(q)
        teeth.closeSubpath()
        pt.drawPath(teeth)
        pt.drawEllipse(QtCore.QPointF(c, c), 2.6, 2.6)
    else:
        # Speaker with two sound waves.
        pt.setPen(QtCore.Qt.PenStyle.NoPen)
        pt.setBrush(QtGui.QBrush(color))
        spk = QtGui.QPolygonF([
            QtCore.QPointF(2.5, 6.8), QtCore.QPointF(5.2, 6.8), QtCore.QPointF(8.6, 3.6),
            QtCore.QPointF(8.6, 14.4), QtCore.QPointF(5.2, 11.2), QtCore.QPointF(2.5, 11.2),
        ])
        pt.drawPolygon(spk)
        pt.setPen(pen)
        pt.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        pt.drawArc(QtCore.QRectF(7.6, 5.6, 5.2, 6.8), -60 * 16, 120 * 16)
        pt.drawArc(QtCore.QRectF(7.2, 3.2, 9.2, 11.6), -60 * 16, 120 * 16)
    pt.end()
    pm.setDevicePixelRatio(scale)
    return QtGui.QIcon(pm)


class LiveDesktopPanel(QtWidgets.QWidget):
    """Floating control panel for Decisions Live multi-display sessions."""

    session_started = QtCore.pyqtSignal(object)  # LiveSessionSelection
    session_stopped = QtCore.pyqtSignal(str)     # stop reason
    session_interrupted = QtCore.pyqtSignal()
    confirmation_resolved = QtCore.pyqtSignal(str, bool)  # request_id, approved
    jank_tagged = QtCore.pyqtSignal(str, str)  # severity, expected_instead note

    def __init__(
        self,
        parent: Optional[QtWidgets.QWidget] = None,
        *,
        models: Optional[Sequence[LiveS2SModelOption]] = None,
        list_models_fn: Optional[Callable[[], Sequence[LiveS2SModelOption]]] = None,
        list_displays: Optional[Callable[[], Sequence[LiveDisplayOption]]] = None,
        load_audio_settings_fn: Optional[Callable[[], dict[str, str]]] = None,
        system_audio_available_fn: Optional[Callable[[], bool]] = None,
        on_start: Optional[Callable[[LiveSessionSelection], Any]] = None,
        on_stop: Optional[Callable[[str], Any]] = None,
        on_interrupt: Optional[Callable[[], Any]] = None,
        on_open_audio_settings: Optional[Callable[[], Any]] = None,
        on_open_provider_settings: Optional[Callable[[], Any]] = None,
        load_live_selection_fn: Optional[Callable[[], Optional[tuple[str, str]]]] = None,
        on_tag_jank: Optional[Callable[[str, str], Any]] = None,
        diagnostic_root_dir: Optional[Any] = None,
    ) -> None:
        flags = (
            QtCore.Qt.WindowType.Tool
            | QtCore.Qt.WindowType.FramelessWindowHint
            | QtCore.Qt.WindowType.WindowStaysOnTopHint
        )
        super().__init__(parent, flags)
        self.setObjectName("LiveDesktopPanel")
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setFixedWidth(388)
        self.setStyleSheet(_PANEL_STYLESHEET)

        self._static_models: Optional[list[LiveS2SModelOption]] = list(models) if models is not None else None
        self._list_models_fn: Callable[[], Sequence[LiveS2SModelOption]] = (
            list_models_fn or (lambda: list_live_s2s_models(configured_only=True))
        )
        self._models: list[LiveS2SModelOption] = (
            list(self._static_models) if self._static_models is not None else list(self._list_models_fn() or [])
        )
        self._list_displays = list_displays or discover_displays
        self._load_audio_settings_fn = load_audio_settings_fn or load_decisions_audio_settings
        self._system_audio_available_fn = system_audio_available_fn or is_mac_system_audio_available
        self._on_start = on_start
        self._on_stop = on_stop
        self._on_interrupt = on_interrupt
        self._on_open_audio_settings = on_open_audio_settings
        self._on_open_provider_settings = on_open_provider_settings
        self._on_tag_jank = on_tag_jank
        self._diagnostic_root_dir = diagnostic_root_dir
        # Saved Live provider/model from LLMs > Computer Use / Live (provider, model) or None.
        self._load_live_selection_fn = load_live_selection_fn or load_saved_live_selection
        self._active_model: Optional[LiveS2SModelOption] = None

        self._displays: list[LiveDisplayOption] = []
        self._configured_input_device: str = "System Default"
        self._configured_output_device: str = "System Default"
        self._system_audio_supported: bool = False
        self._active: bool = False
        self._active_selection: Optional[LiveSessionSelection] = None
        self._drag_offset: Optional[QtCore.QPoint] = None
        self._active_pills: list[QtWidgets.QLabel] = []
        self._pending_confirm_id: Optional[str] = None
        self._model_transcript: str = ""

        self._build_ui()
        self.refresh_sources()
        self._settle_layout_before_first_show()

    def _settle_layout_before_first_show(self) -> None:
        """Lay out child widgets once before the panel is ever shown on screen.

        Qt only lays out the children of a top-level window when it is shown, so
        on the first show the panel appeared at the pre-layout height and then
        resized a moment later. Showing it once with WA_DontShowOnScreen runs
        that first layout without putting anything on screen, so the first real
        show already has its final size and position.
        """
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        try:
            self.show()
            self.hide()
        finally:
            self.setAttribute(QtCore.Qt.WidgetAttribute.WA_DontShowOnScreen, False)

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 16)
        root.setSpacing(10)

        # Header row: Title + Status Badge + Close X
        header = QtWidgets.QHBoxLayout()
        header.setSpacing(8)
        self.title_label = QtWidgets.QLabel("Decisions Live")
        self.title_label.setObjectName("LiveTitle")
        header.addWidget(self.title_label)

        self.status_badge = QtWidgets.QLabel("Idle")
        self.status_badge.setObjectName("LiveStatusBadge")
        header.addWidget(self.status_badge)
        header.addStretch(1)

        self.close_button = QtWidgets.QPushButton("×")
        self.close_button.setObjectName("LiveCloseBtn")
        self.close_button.setAccessibleName("Close Decisions Live panel")
        self.close_button.setToolTip("Close panel")
        self.close_button.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        self.close_button.clicked.connect(self.hide)
        header.addWidget(self.close_button)
        root.addLayout(header)

        # Model / Provider selector (only providers configured in Decisions)
        model_row = QtWidgets.QHBoxLayout()
        model_row.setSpacing(6)
        model_lbl = QtWidgets.QLabel("Model")
        model_lbl.setObjectName("LiveFieldLabel")
        model_lbl.setFixedWidth(48)
        # Read-only: the Live model is set in the web UI under LLMs > Computer Use / Live.
        self.model_display = QtWidgets.QLabel("")
        self.model_display.setObjectName("LiveModelDisplay")
        self.model_display.setAccessibleName("Live model")
        self.model_combo = self.model_display  # kept for geometry checks
        # Compact icon buttons side by side: Providers (gear) and Audio settings (speaker).
        self.provider_settings_button = QtWidgets.QPushButton()
        self.provider_settings_button.setObjectName("LiveIconBtn")
        self.provider_settings_button.setIcon(_live_icon("gear"))
        self.provider_settings_button.setIconSize(QtCore.QSize(18, 18))
        self.provider_settings_button.setFixedSize(30, 28)
        self.provider_settings_button.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        self.provider_settings_button.setToolTip("Computer Use / Live settings")
        self.provider_settings_button.setAccessibleName("Computer Use / Live settings")
        self.provider_settings_button.clicked.connect(self._open_provider_settings)
        self.audio_settings_button = QtWidgets.QPushButton()
        self.audio_settings_button.setObjectName("LiveIconBtn")
        self.audio_settings_button.setIcon(_live_icon("audio"))
        self.audio_settings_button.setIconSize(QtCore.QSize(18, 18))
        self.audio_settings_button.setFixedSize(30, 28)
        self.audio_settings_button.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        self.audio_settings_button.setToolTip("Audio settings")
        self.audio_settings_button.setAccessibleName("Audio settings")
        self.audio_settings_button.clicked.connect(self._open_audio_settings)
        model_row.addWidget(model_lbl)
        model_row.addWidget(self.model_display, 1)
        model_row.addWidget(self.provider_settings_button)
        model_row.addWidget(self.audio_settings_button)
        root.addLayout(model_row)

        # Live activity / visual-response line
        self.activity_label = QtWidgets.QLabel("")
        self.activity_label.setObjectName("LiveActivity")
        self.activity_label.setWordWrap(True)
        self.activity_label.setVisible(False)
        root.addWidget(self.activity_label)

        # Inline interruptible CONFIRM prompt (defaults to deny on cancel/Interrupt/Stop)
        self.confirm_box = QtWidgets.QFrame()
        self.confirm_box.setObjectName("LiveConfirmBox")
        confirm_layout = QtWidgets.QVBoxLayout(self.confirm_box)
        confirm_layout.setContentsMargins(10, 8, 10, 8)
        confirm_layout.setSpacing(8)
        self.confirm_label = QtWidgets.QLabel("")
        self.confirm_label.setObjectName("LiveConfirmText")
        self.confirm_label.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.confirm_label.setWordWrap(True)
        confirm_layout.addWidget(self.confirm_label)
        confirm_btns = QtWidgets.QHBoxLayout()
        confirm_btns.setSpacing(8)
        self.confirm_deny_button = QtWidgets.QPushButton("Deny")
        self.confirm_deny_button.setObjectName("LiveConfirmDenyBtn")
        self.confirm_deny_button.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        self.confirm_deny_button.clicked.connect(lambda: self.resolve_confirmation_prompt(False))
        self.confirm_allow_button = QtWidgets.QPushButton("Allow once")
        self.confirm_allow_button.setObjectName("LiveConfirmAllowBtn")
        self.confirm_allow_button.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        self.confirm_allow_button.clicked.connect(lambda: self.resolve_confirmation_prompt(True))
        confirm_btns.addWidget(self.confirm_deny_button, 1)
        confirm_btns.addWidget(self.confirm_allow_button, 1)
        confirm_layout.addLayout(confirm_btns)
        self.confirm_box.setVisible(False)
        root.addWidget(self.confirm_box)

        # Notice / warning banner (e.g. unimplemented provider or hotplug info)
        self.notice_label = QtWidgets.QLabel("")
        self.notice_label.setObjectName("LiveNotice")
        self.notice_label.setWordWrap(True)
        self.notice_label.setVisible(False)
        root.addWidget(self.notice_label)

        # Error banner (e.g. opted-in display disconnected)
        self.error_label = QtWidgets.QLabel("")
        self.error_label.setObjectName("LiveError")
        self.error_label.setWordWrap(True)
        self.error_label.setVisible(False)
        root.addWidget(self.error_label)

        # Compact single-row live jank tagger (visible only while Live is active)
        self.jank_box = QtWidgets.QWidget()
        self.jank_box.setObjectName("LiveJankBox")
        jank_row = QtWidgets.QHBoxLayout(self.jank_box)
        jank_row.setContentsMargins(0, 0, 0, 0)
        jank_row.setSpacing(6)
        self.jank_note_input = QtWidgets.QLineEdit()
        self.jank_note_input.setObjectName("LiveJankNote")
        self.jank_note_input.setPlaceholderText("Expected instead")
        self.jank_note_input.setAccessibleName("Expected behavior note")
        self.jank_note_input.returnPressed.connect(lambda: self.tag_current_step("wrong"))
        jank_row.addWidget(self.jank_note_input, 1)

        self.jank_sloppy_button = QtWidgets.QPushButton("Sloppy")
        self.jank_sloppy_button.setObjectName("LiveJankBtn")
        self.jank_sloppy_button.setAccessibleName("Tag step as sloppy")
        self.jank_sloppy_button.setToolTip("Tag current or last step as sloppy (Ctrl+Option+3)")
        self.jank_sloppy_button.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        self.jank_sloppy_button.clicked.connect(lambda: self.tag_current_step("sloppy"))
        jank_row.addWidget(self.jank_sloppy_button)

        self.jank_wrong_button = QtWidgets.QPushButton("Wrong")
        self.jank_wrong_button.setObjectName("LiveJankBtn")
        self.jank_wrong_button.setAccessibleName("Tag step as wrong")
        self.jank_wrong_button.setToolTip("Tag current or last step as wrong (Ctrl+Option+2)")
        self.jank_wrong_button.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        self.jank_wrong_button.clicked.connect(lambda: self.tag_current_step("wrong"))
        jank_row.addWidget(self.jank_wrong_button)

        self.jank_blocked_button = QtWidgets.QPushButton("Blocked")
        self.jank_blocked_button.setObjectName("LiveJankBtn")
        self.jank_blocked_button.setAccessibleName("Tag step as blocked")
        self.jank_blocked_button.setToolTip("Tag current or last step as blocked (Ctrl+Option+1)")
        self.jank_blocked_button.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        self.jank_blocked_button.clicked.connect(lambda: self.tag_current_step("blocked"))
        jank_row.addWidget(self.jank_blocked_button)
        self.jank_box.setVisible(False)
        root.addWidget(self.jank_box)

        # Action row: Interrupt (while active) + Start / Stop button
        action_row = QtWidgets.QHBoxLayout()
        action_row.setSpacing(8)
        self.interrupt_button = QtWidgets.QPushButton("Interrupt")
        self.interrupt_button.setObjectName("LiveInterruptBtn")
        self.interrupt_button.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        self.interrupt_button.setVisible(False)
        self.interrupt_button.clicked.connect(self.interrupt_session)
        action_row.addWidget(self.interrupt_button)

        self.start_stop_button = QtWidgets.QPushButton("Start Live")
        self.start_stop_button.setObjectName("LiveStartBtn")
        self.start_stop_button.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        self.start_stop_button.clicked.connect(self.toggle_session)
        action_row.addWidget(self.start_stop_button, 1)
        root.addLayout(action_row)

        self._apply_status_badge("Idle", "#28315e", "#a5acc5")

    # ------------------------------------------------------------------
    # Source discovery and state
    # ------------------------------------------------------------------

    def _open_audio_settings(self) -> None:
        if self._on_open_audio_settings is not None:
            try:
                self._on_open_audio_settings()
            except Exception as exc:
                logger.warning("Could not open Audio settings: %s", exc)

    def _open_provider_settings(self) -> None:
        if self._on_open_provider_settings is not None:
            try:
                self._on_open_provider_settings()
            except Exception as exc:
                logger.warning("Could not open Provider settings: %s", exc)

    def _resolve_active_model(self) -> None:
        """Pick the model configured in LLMs > Computer Use / Live (or the default)."""
        if not self._models:
            self._active_model = None
            self.model_display.setText("No live provider configured")
            return
        saved = None
        try:
            saved = self._load_live_selection_fn()
        except Exception as exc:
            logger.warning("Could not read saved Live model: %s", exc)
        chosen: Optional[LiveS2SModelOption] = None
        if saved and saved[0] and saved[1]:
            for opt in self._models:
                if opt.provider.strip().lower() == saved[0] and opt.model.strip() == saved[1]:
                    chosen = opt
                    break
        if chosen is None:
            chosen = resolve_live_s2s_selection({"live_provider": "", "live_model": ""}, models=self._models)
        self._active_model = chosen
        self.model_display.setText(chosen.label if chosen is not None else "No live provider configured")

    def refresh_sources(self) -> None:
        """Refresh configured models, all attached displays, and Decisions Audio settings."""
        if self._static_models is None:
            self._models = list(self._list_models_fn() or [])
        else:
            self._models = list(self._static_models)
        self._resolve_active_model()

        self._displays = list(self._list_displays() or [])
        audio_cfg = self._load_audio_settings_fn() or {}
        self._configured_input_device = str(audio_cfg.get("input_device") or "System Default").strip() or "System Default"
        self._configured_output_device = str(audio_cfg.get("output_device") or "System Default").strip() or "System Default"

        self._system_audio_supported = bool(self._system_audio_available_fn())

        self._sync_ui_state()

    def selected_model(self) -> Optional[LiveS2SModelOption]:
        if self._active_model is not None and self._active_model in self._models:
            return self._active_model
        return self._models[0] if self._models else None

    def selected_displays(self) -> tuple[LiveDisplayOption, ...]:
        return tuple(self._displays)

    def selected_microphone(self) -> Optional[LiveMicOption]:
        return LiveMicOption(
            device_id=self._configured_input_device,
            name=self._configured_input_device,
        )

    def current_selection(self) -> LiveSessionSelection:
        model_opt = self.selected_model()
        if model_opt is None:
            return LiveSessionSelection(
                provider="",
                model="",
                model_label="No live provider configured",
                model_implemented=False,
                displays=self.selected_displays(),
                microphone=self.selected_microphone(),
                system_audio=False,
                desktop_control=True,
                output_device=self._configured_output_device,
            )
        return LiveSessionSelection(
            provider=model_opt.provider,
            model=model_opt.model,
            model_label=model_opt.label,
            model_implemented=model_opt.implemented,
            displays=self.selected_displays(),
            microphone=self.selected_microphone(),
            system_audio=False,
            desktop_control=True,
            output_device=self._configured_output_device,
        )

    @property
    def is_active(self) -> bool:
        return self._active

    @property
    def active_selection(self) -> Optional[LiveSessionSelection]:
        return self._active_selection

    # ------------------------------------------------------------------
    # Start / Stop & Multi-Display Hotplug / Disconnect Guard
    # ------------------------------------------------------------------

    def toggle_session(self) -> None:
        if self._active:
            self.stop_session("user_stopped")
        else:
            self.start_session()

    def start_session(self) -> bool:
        """Validate selection, confirm all opted-in displays are connected, and start."""
        self.error_label.setVisible(False)
        self.error_label.setText("")

        sel = self.current_selection()
        if not sel.provider or not sel.model:
            self._show_error(
                "No live provider key configured. Add an OpenRouter, OpenAI, or Gemini key in Preferences > Third Party Vendors."
            )
            return False
        if not sel.model_implemented:
            self._show_error(f"{sel.model_label} is not implemented yet.")
            return False
        if not sel.has_any_source():
            self._show_error("Select at least one source before starting.")
            return False

        # Re-verify every opted-in display is currently connected right before Start.
        if sel.displays:
            current_ids = {d.display_id for d in (self._list_displays() or [])}
            missing = [d for d in sel.displays if d.display_id not in current_ids]
            if missing:
                names = ", ".join(f'"{d.name}" [id {d.display_id}]' for d in missing)
                self._show_error(
                    f"Opted-in display(s) no longer connected: {names}. No fallback display was selected."
                )
                self.refresh_sources()
                return False

        if self._on_start is not None:
            try:
                self._on_start(sel)
            except Exception as exc:
                self._show_error(str(exc))
                return False

        self._active = True
        self._active_selection = sel
        self._model_transcript = ""
        self._apply_status_badge("Live", "rgba(34, 197, 94, 51)", "#4ade80")
        self._render_active_indicators(sel)
        self._sync_ui_state()
        self.session_started.emit(sel)
        return True

    def stop_session(self, reason: str = "user_stopped", *, error_message: str = "") -> None:
        """Stop the live session, clear active-source indicators, and unlock controls."""
        was_active = self._active
        self._active = False
        self._active_selection = None
        if was_active and self._on_stop is not None:
            try:
                self._on_stop(reason)
            except Exception as exc:
                logger.warning("LiveDesktopPanel on_stop callback failed: %s", exc)

        self._clear_active_indicators()
        self.clear_confirmation_prompt(emit_deny=True)
        self.activity_label.setVisible(False)
        self.activity_label.setText("")
        if error_message:
            self._apply_status_badge("Stopped", "rgba(239, 68, 68, 51)", "#fca5a5")
            self._show_error(error_message)
        else:
            self._apply_status_badge("Idle", "#28315e", "#a5acc5")
            self.error_label.setVisible(False)
            self.error_label.setText("")

        self._sync_ui_state()
        if was_active:
            self.session_stopped.emit(reason)

    def interrupt_session(self) -> None:
        """Interrupt any in-flight desktop action or model speech while keeping session open."""
        if not self._active:
            return
        self.clear_confirmation_prompt(emit_deny=True)
        if self._on_interrupt is not None:
            try:
                self._on_interrupt()
            except Exception as exc:
                logger.warning("LiveDesktopPanel on_interrupt callback failed: %s", exc)
        self.activity_label.setText("Interrupted: yielded control.")
        self.activity_label.setVisible(True)
        self._fit_height()
        self.session_interrupted.emit()

    def tag_current_step(self, severity: str = "wrong", note: Optional[str] = None) -> Optional[dict[str, Any]]:
        """Tag the active or most recent step as jank without stopping or interrupting the run."""
        sev = (severity or "wrong").strip().lower()
        text = (self.jank_note_input.text() if note is None else str(note)).strip()
        res: Optional[dict[str, Any]] = None
        if self._on_tag_jank is not None:
            try:
                out = self._on_tag_jank(sev, text)
                if isinstance(out, dict):
                    res = out
            except Exception as exc:
                logger.warning("LiveDesktopPanel on_tag_jank failed: %s", exc)
        else:
            try:
                from distr.core.agent.services.live.diagnostic_log import (
                    resolve_latest_run_dir,
                    tag_external_run_jank,
                )

                rdir = resolve_latest_run_dir(self._diagnostic_root_dir)
                res = tag_external_run_jank(rdir, severity=sev, expected_instead=text)
            except FileNotFoundError:
                self.activity_label.setText("No active Live run to tag.")
                self.activity_label.setVisible(True)
                self._fit_height()
                return None
            except Exception as exc:
                logger.warning("LiveDesktopPanel fallback jank tag failed: %s", exc)
        self.jank_note_input.clear()
        step_idx = res.get("step_index") if isinstance(res, dict) else None
        step_str = f"step #{step_idx}" if step_idx is not None else "latest step"
        self.activity_label.setText(f"Tagged {step_str} ({sev})")
        self.activity_label.setVisible(True)
        self._fit_height()
        self.jank_tagged.emit(sev, text)
        return res

    def show_confirmation_prompt(self, request_id: str, tool_name: str, args: dict, reason: str) -> None:
        """Show an explicit inline confirmation prompt (Deny is the safe default)."""
        self._pending_confirm_id = str(request_id)
        self.confirm_label.setText(format_confirmation_prompt(tool_name, args, reason))
        self.confirm_box.setVisible(True)
        self.confirm_deny_button.setFocus()
        self._fit_height()

    def resolve_confirmation_prompt(self, approved: bool) -> None:
        req_id = self._pending_confirm_id
        self._pending_confirm_id = None
        self.confirm_box.setVisible(False)
        self.confirm_label.setText("")
        self._fit_height()
        if req_id:
            self.confirmation_resolved.emit(req_id, bool(approved))

    def clear_confirmation_prompt(self, *, emit_deny: bool = False) -> None:
        req_id = self._pending_confirm_id
        self._pending_confirm_id = None
        self.confirm_box.setVisible(False)
        self.confirm_label.setText("")
        if emit_deny and req_id:
            self.confirmation_resolved.emit(req_id, False)
        self._fit_height()

    def handle_live_event(self, event: Any) -> None:
        """Surface visual-response, action, interruption, and stop events in the panel."""
        kind = str(getattr(event, "kind", "") or "")
        data = getattr(event, "data", {}) or {}
        if kind == "action_executed":
            name = str(data.get("name") or "action")
            prefix = "Visual" if name in ("annotate_screen", "clear_annotations") else "Action"
            self.activity_label.setText(f"{prefix}: {name}")
            self.activity_label.setVisible(True)
            self._fit_height()
        elif kind == "action_blocked":
            name = str(data.get("name") or "action")
            reason = str(data.get("reason") or "blocked")
            self.activity_label.setText(f"Blocked {name}: {reason}")
            self.activity_label.setVisible(True)
            self._fit_height()
        elif kind == "transcript_model":
            if not self._active:
                return
            text = str(data.get("text") or "")
            if not text.strip() and not self._model_transcript:
                return
            if data.get("final") and not data.get("interim") and text.strip():
                self._model_transcript = text
            else:
                # Never strip a delta chunk: its leading/trailing spaces separate words.
                self._model_transcript = self._model_transcript + text
            shown = " ".join(self._model_transcript.split())
            if len(shown) > _MODEL_TRANSCRIPT_MAX_CHARS:
                shown = "…" + shown[-(_MODEL_TRANSCRIPT_MAX_CHARS - 1):]
            if shown:
                self.activity_label.setText(shown)
                self.activity_label.setVisible(True)
                self._fit_height()
        elif kind in ("action_interrupted", "barge_in"):
            self.activity_label.setText("Interrupted: yielded control.")
            self.activity_label.setVisible(True)
            self._fit_height()
        elif kind == "stop_command":
            self.stop_session("voice_stop")
        elif kind == "emergency_stop":
            # Double-Escape: the runtime has already stopped; update the panel with a clear notice.
            self.stop_session(
                "double_escape",
                error_message="Live stopped: Esc pressed twice. Press Start Live to begin a new session.",
            )
        elif kind == "display_lost":
            msg = str(data.get("message") or "An opted-in display disconnected. No fallback display was captured.")
            self.stop_session("display_lost", error_message=f"Stopped: {msg}")
        elif kind == "budget_exceeded":
            msg = str(data.get("reason") or "Stopped automatically: per-run budget limit reached.")
            self.stop_session("budget_exceeded", error_message=msg)
        elif kind == "error":
            msg = str(data.get("message") or "Live session error.")
            self.stop_session("error", error_message=msg)
        elif kind in ("closed", "disconnected", "reconnect", "reconnecting", "session_ended"):
            if not self._active:
                return
            if kind in ("reconnect", "reconnecting"):
                msg = "Live session ended: the server asked to reconnect. Press Start Live to begin a new session."
            else:
                msg = "Live session ended: the connection closed. Press Start Live to begin a new session."
            self.stop_session(kind, error_message=msg)

    def check_opted_in_displays(self) -> bool:
        """Verify all opted-in displays remain connected; never silently add newly hotplugged displays."""
        if not self._active or self._active_selection is None or not self._active_selection.displays:
            return True
        current = list(self._list_displays() or [])
        current_ids = {d.display_id for d in current}
        opted_ids = {d.display_id for d in self._active_selection.displays}

        missing = [d for d in self._active_selection.displays if d.display_id not in current_ids]
        if missing:
            names = ", ".join(f'"{d.name}" [id {d.display_id}]' for d in missing)
            self.stop_session(
                "display_lost",
                error_message=(
                    f"Stopped: opted-in display {names} disconnected. "
                    "No fallback display was captured."
                ),
            )
            return False

        # Hotplugged display detected -> surface non-fatal notice; NEVER silently add to capture
        newly_added = [d for d in current if d.display_id not in opted_ids]
        if newly_added:
            new_names = ", ".join(f'"{d.name}"' for d in newly_added)
            self.notice_label.setText(
                f"New display detected ({new_names}) - not shared. Stop and restart Live to include."
            )
            self.notice_label.setVisible(True)
            self._fit_height()
        return True

    # Backwards-compatible alias
    check_pinned_display = check_opted_in_displays

    # ------------------------------------------------------------------
    # Internal UI Helpers
    # ------------------------------------------------------------------

    def _apply_status_badge(self, text: str, bg: str, fg: str) -> None:
        self.status_badge.setText(text)
        self.status_badge.setStyleSheet(
            f"background-color: {bg}; color: {fg}; "
            "border-radius: 9px; padding: 2px 8px; font-size: 11px; font-weight: 600;"
        )

    def _show_error(self, message: str) -> None:
        self.error_label.setText(message)
        self.error_label.setVisible(bool(message))
        self._fit_height()

    def _render_active_indicators(self, sel: LiveSessionSelection) -> None:
        """Raw display/mic pills were removed from the panel."""
        self._active_pills.clear()

    def _clear_active_indicators(self) -> None:
        self._active_pills.clear()

    def _sync_ui_state(self) -> None:
        locked = self._active
        has_models = bool(self._models)
        self.provider_settings_button.setEnabled(not locked)
        self.audio_settings_button.setEnabled(not locked)
        self.interrupt_button.setVisible(locked)
        self.jank_box.setVisible(locked)

        sel = self._active_selection if self._active and self._active_selection else self.current_selection()

        model_opt = self.selected_model()
        if model_opt is None:
            self.notice_label.setText(
                "No live provider key configured. Add an OpenRouter, OpenAI, or Gemini key in Preferences > Third Party Vendors."
            )
            self.notice_label.setVisible(True)
        elif not model_opt.implemented:
            self.notice_label.setText(model_opt.note or f"{model_opt.label} is not implemented yet.")
            self.notice_label.setVisible(True)
        elif not self._active:
            self.notice_label.setVisible(False)
            self.notice_label.setText("")

        can_start = model_opt is not None and model_opt.implemented and sel.has_any_source()
        if self._active:
            self.start_stop_button.setText("Stop Live")
            self.start_stop_button.setProperty("active", "true")
            self.start_stop_button.setEnabled(True)
        else:
            self.start_stop_button.setText("Start Live")
            self.start_stop_button.setProperty("active", "false")
            self.start_stop_button.setEnabled(can_start)
        self.start_stop_button.style().unpolish(self.start_stop_button)
        self.start_stop_button.style().polish(self.start_stop_button)
        self._fit_height()

    def _fit_height(self) -> None:
        """Size the panel to its content without compounding label minimum heights.

        Each wrapped label's height is computed purely from its text and font
        metrics at the panel's fixed inner width, after resetting its minimum
        height to 0, so repeated calls never grow the panel. The result is
        capped to the available screen height.
        """
        inner_w = max(120, self.width() - 68)
        for lbl in (
            self.activity_label,
            self.confirm_label,
            self.notice_label,
            self.error_label,
        ):
            lbl.setMinimumHeight(0)
            lbl.setMaximumHeight(16777215)
            shown = not lbl.isHidden()
            parent = lbl.parentWidget()
            while shown and parent is not None and parent is not self:
                shown = not parent.isHidden()
                parent = parent.parentWidget()
            if shown and lbl.text():
                fm = lbl.fontMetrics()
                text_rect = fm.boundingRect(
                    QtCore.QRect(0, 0, inner_w, 10_000),
                    int(QtCore.Qt.TextFlag.TextWordWrap),
                    lbl.text(),
                )
                extra = 16
                lbl.setMinimumHeight(text_rect.height() + extra)
        layout = self.layout()
        if layout is not None:
            layout.invalidate()
            layout.activate()
        hint = self.sizeHint()
        target = hint.height()
        if layout is not None and layout.hasHeightForWidth():
            hfw = layout.totalHeightForWidth(self.width())
            if hfw > 0:
                target = max(target, hfw)
        screen = self.screen() if self.isVisible() else None
        if screen is None:
            screen = QtWidgets.QApplication.primaryScreen()
        if screen is not None:
            avail_h = int(screen.availableGeometry().height()) - 16
            if avail_h > 0:
                target = min(target, avail_h)
        if target > 0:
            self.setFixedHeight(target)
            self.resize(self.width(), target)
            if self.isVisible() and screen is not None:
                avail = screen.availableGeometry()
                cur_y = self.y()
                clamped_y = max(avail.top() + 8, min(cur_y, avail.bottom() - target - 8))
                if clamped_y != cur_y:
                    self.move(self.x(), clamped_y)

    # ------------------------------------------------------------------
    # Keyboard & Dragging
    # ------------------------------------------------------------------

    def showEvent(self, event: QtGui.QShowEvent) -> None:
        super().showEvent(event)
        self._fit_height()

    def keyPressEvent(self, event: QtGui.QKeyEvent) -> None:
        if event.key() == QtCore.Qt.Key.Key_Escape:
            if self._pending_confirm_id is not None:
                self.resolve_confirmation_prompt(False)
                event.accept()
                return
            self.hide()
            event.accept()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event: QtGui.QMouseEvent) -> None:
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QtGui.QMouseEvent) -> None:
        if self._drag_offset is not None and event.buttons() & QtCore.Qt.MouseButton.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QtGui.QMouseEvent) -> None:
        self._drag_offset = None
        super().mouseReleaseEvent(event)

    def position_near(self, anchor: Optional[QtWidgets.QWidget]) -> None:
        """Position the floating panel beside the Oracle window, clamped to its screen."""
        self._fit_height()
        screen = anchor.screen() if anchor is not None else QtWidgets.QApplication.primaryScreen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        if anchor is not None:
            rect = anchor.frameGeometry()
            x = rect.right() + 12
            if x + self.width() > avail.right():
                x = rect.left() - self.width() - 12
            y = rect.top()
        else:
            x = avail.right() - self.width() - 24
            y = avail.top() + 48
        x = max(avail.left() + 8, min(x, avail.right() - self.width() - 8))
        y = max(avail.top() + 8, min(y, avail.bottom() - self.height() - 8))
        self.move(x, y)
