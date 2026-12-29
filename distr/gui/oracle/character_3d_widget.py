"""Character3DWidget — transparent QWebEngineView rendering a real rigged 3D GLB character.

Uses local vendored Three.js + GLTFLoader with true WebGL alpha transparency so
the 3D mesh floats directly over the desktop with zero background box, natural
skeletal idle motion, eye blinking, and live 20 ms TTS mouth lip-sync.
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Iterable, Sequence

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QColor
from PySide6.QtWebEngineCore import QWebEngineSettings
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import QWidget

from distr.core.paths import ASSETS_DIR

logger = logging.getLogger(__name__)


class Character3DWidget(QWidget):
    """Transparent desktop 3D character renderer mounted inside OracleWindow."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

        self._web = QWebEngineView(self)
        self._web.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._web.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self._web.page().setBackgroundColor(QColor(0, 0, 0, 0))

        settings = self._web.settings()
        settings.setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessFileUrls, True)
        settings.setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls, False)
        settings.setAttribute(QWebEngineSettings.WebAttribute.WebGLEnabled, True)
        settings.setAttribute(QWebEngineSettings.WebAttribute.Accelerated2dCanvasEnabled, True)

        self._ready = False
        self._model_path: str | None = None
        self._last_audio_push = 0.0
        self._web.loadFinished.connect(self._on_load_finished)

    def _viewer_base_url(self) -> QUrl:
        web_static = os.path.abspath(os.path.join(ASSETS_DIR, "..", "distr", "gui", "web", "static"))
        return QUrl.fromLocalFile(web_static + os.sep)

    def load_model(self, glb_path: str) -> None:
        if not glb_path or not os.path.isfile(glb_path):
            logger.warning("Character3DWidget: model not found at %s", glb_path)
            return
        abs_path = os.path.abspath(glb_path)
        if abs_path == self._model_path and self._ready:
            return
        self._model_path = abs_path
        self._ready = False
        model_url = QUrl.fromLocalFile(abs_path).toString()
        html = f"""<!doctype html>
<html><head><meta charset="utf-8"><style>
* {{ margin:0; padding:0; box-sizing:border-box; }}
html, body, #stage {{ width:100%; height:100%; overflow:hidden; background:transparent; }}
</style></head><body>
<div id="stage"></div>
<script type="module">
import {{ mountCharacter3D }} from './shared/js/character_3d_viewer.js';
window.__char3d = mountCharacter3D(document.getElementById('stage'), {{
    modelUrl: {json.dumps(model_url)},
    framing: 'bust',
    interactive: false
}});
</script></body></html>"""
        self._web.setHtml(html, self._viewer_base_url())

    def _on_load_finished(self, ok: bool) -> None:
        self._ready = bool(ok)

    def set_hook_state(self, hook: str) -> None:
        if not self._ready:
            return
        self._web.page().runJavaScript(
            f"window.__char3d && window.__char3d.setHookState({json.dumps(str(hook or 'idle'))});"
        )

    def push_tts_levels(
        self,
        levels: Sequence[float] | Iterable[float],
        bands: Sequence[Sequence[float]] | None = None,
        hop_ms: int = 20,
        play_at: float | None = None,
    ) -> None:
        if not self._ready or not levels:
            return
        now = time.monotonic()
        if (now - self._last_audio_push) < 0.028:
            return
        self._last_audio_push = now
        lvls = list(levels)
        rms = max(0.0, min(1.0, float(lvls[-1])))
        if bands:
            b = list(bands)[-1]
            bass = max(0.0, min(1.0, float(b[0]))) if len(b) > 0 else rms * 0.9
            mid = max(0.0, min(1.0, float(b[1]))) if len(b) > 1 else rms
            treble = max(0.0, min(1.0, float(b[2]))) if len(b) > 2 else rms * 0.75
        else:
            bass, mid, treble = rms * 0.9, rms, rms * 0.75
        self._web.page().runJavaScript(
            f"window.__char3d && window.__char3d.pushAudio({rms:.3f}, {bass:.3f}, {mid:.3f}, {treble:.3f});"
        )

    def reset_audio(self) -> None:
        if not self._ready:
            return
        self._web.page().runJavaScript("window.__char3d && window.__char3d.resetAudio();")

    def stop(self) -> None:
        self.reset_audio()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._web.setGeometry(0, 0, self.width(), self.height())
