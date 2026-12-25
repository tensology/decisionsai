"""Explicit, cancellable post-install speech models; no checkout or silent fetch."""
from __future__ import annotations

import hashlib
import json
import os
import queue
import shutil
import tempfile
import threading
import urllib.request
import zipfile
from pathlib import Path
from urllib.parse import urlparse

from distr.core.audio.onnx_local_speech import (
    MODELS as ONNX_MODELS,
    install_model as install_onnx_model,
    is_installed as is_onnx_installed,
    model_dir as onnx_model_dir,
    normalize_onnx_spec,
    recommend_local_stt_spec,
)

MANIFEST = "https://decisions.tensology.com/downloads/models/manifest.json"
WHISPER_FILE = "ggml-base.en.bin"
VOSK_DIR = "vosk-model-small-en-us-0.15"
LEGACY_ENGINES = ("whisper", "vosk")
ONNX_ENGINES = tuple(ONNX_MODELS.keys())
ALL_STT_ENGINES = LEGACY_ENGINES + ONNX_ENGINES


def _root():
    from distr.core.paths import user_data_root
    return user_data_root() / "models" / "speech"


def _canonical_engine(engine: str | None) -> str | None:
    if not engine:
        return None
    if engine in ("whisper", "vosk", "kokoro", "optional_media"):
        return engine
    return normalize_onnx_spec(engine)


def selected_model():
    try:
        root = _root()
        data = json.loads((root / "selection.json").read_text())
        raw_engine = data["engine"]
        canonical = _canonical_engine(raw_engine)
        path = (root / data["relative_path"]).resolve()
        if not path.is_relative_to(root.resolve()) or canonical not in ALL_STT_ENGINES or not path.exists():
            return None
        if canonical in ONNX_ENGINES and not is_onnx_installed(canonical, root=root):
            return None
        return {"engine": canonical, "path": str(path)}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def cached_model_path(engine):
    canonical = _canonical_engine(engine)
    root = _root()
    if canonical == "whisper":
        model = root / WHISPER_FILE
        if model.is_file():
            return str(model)
    elif canonical == "vosk":
        model = root / VOSK_DIR
        if (model / "am" / "final.mdl").is_file():
            return str(model)
    elif canonical in ONNX_ENGINES:
        if is_onnx_installed(canonical, root=root):
            return str(onnx_model_dir(canonical, root=root))
    return None


def _write_selection(root: Path, engine: str, relative_path: str) -> None:
    selection = {"engine": engine, "relative_path": relative_path}
    pending = root / "selection.pending"
    pending.write_text(json.dumps(selection), encoding="utf-8")
    os.replace(pending, root / "selection.json")


def download_model(engine, progress, cancelled):
    """Download from allowlisted mirror (legacy/voice/media) or SHA-256-pinned ONNX catalog."""
    root = _root()
    root.mkdir(parents=True, exist_ok=True)

    onnx_spec = normalize_onnx_spec(engine)
    if onnx_spec is not None and engine not in ("whisper", "vosk", "kokoro", "optional_media"):
        folder = install_onnx_model(onnx_spec, progress=progress, cancelled=cancelled, root=root)
        _write_selection(root, onnx_spec, folder.name)
        return str(folder)

    with urllib.request.urlopen(MANIFEST, timeout=15) as response:
        meta = json.loads(response.read(65536))[engine]
    url = urlparse(meta["url"])
    if url.scheme != "https" or url.netloc != "decisions.tensology.com":
        raise ValueError("Untrusted model mirror URL")
    total = int(meta["bytes"])
    if total <= 0 or total > 2_000_000_000:
        raise ValueError("Invalid model download size")
    with tempfile.TemporaryDirectory(prefix="download-", dir=root) as temporary:
        archive = Path(temporary) / "payload"
        sha = hashlib.sha256()
        received = 0
        with urllib.request.urlopen(meta["url"], timeout=30) as response, archive.open("wb") as output:
            while True:
                if cancelled.is_set():
                    raise InterruptedError("Download cancelled; no model activated")
                block = response.read(256 * 1024)
                if not block:
                    break
                received += len(block)
                if received > total:
                    raise ValueError("Download exceeds declared size")
                output.write(block)
                sha.update(block)
                progress(received, total)
        if received != total or sha.hexdigest() != meta["sha256"]:
            raise ValueError("Model checksum or size mismatch; no model activated")
        if cancelled.is_set():
            raise InterruptedError("Download cancelled; no model activated")
        if engine in ("vosk", "optional_media", "kokoro"):
            extracted = Path(temporary) / "extracted"
            with zipfile.ZipFile(archive) as stream:
                members = stream.infolist()
                if sum(m.file_size for m in members) > 1_000_000_000:
                    raise ValueError("Model archive expands beyond limit")
                for member in members:
                    dest = (extracted / member.filename).resolve()
                    if not dest.is_relative_to(extracted.resolve()):
                        raise ValueError("Unsafe model archive")
                stream.extractall(extracted)
            if engine == "kokoro":
                from distr.core.paths import user_data_root
                if not (extracted / "kokoro-v1.0.onnx").is_file() or not (extracted / "voices-v1.0.bin").is_file():
                    raise ValueError("Incomplete local voice payload")
                shutil.copytree(extracted, user_data_root() / "models", dirs_exist_ok=True)
                return str(user_data_root() / "models")
            if engine == "optional_media":
                from distr.core.paths import user_data_root
                shutil.copytree(extracted, user_data_root() / "assets", dirs_exist_ok=True)
                return str(user_data_root() / "assets")
            source = extracted / VOSK_DIR
            if not (source / "am" / "final.mdl").is_file():
                raise ValueError("Incomplete Vosk model archive")
            target = root / VOSK_DIR
            if not target.exists():
                shutil.move(str(source), str(target))
        else:
            target = root / WHISPER_FILE
            os.replace(archive, target)
        _write_selection(root, engine, target.name)
        return str(target)


_DIALOG_STUDIO_STYLE = """
    QDialog { background-color: #0d1642; color: #ececf1; }
    QLabel { color: #ececf1; font-size: 13px; }
    QComboBox {
        background-color: #1b2140; color: #ececf1;
        border: 1px solid rgba(255, 255, 255, 0.20);
        border-radius: 8px; padding: 7px 28px 7px 10px;
    }
    QComboBox::drop-down {
        border: none; background: transparent; width: 26px;
    }
    QComboBox QAbstractItemView {
        background-color: #1b2140; color: #ececf1;
        selection-background-color: #28315e;
        border: 1px solid rgba(255, 255, 255, 0.16);
    }
    QProgressBar {
        background-color: #1b2140; color: #ececf1;
        border: 1px solid rgba(255, 255, 255, 0.12);
        border-radius: 6px; text-align: center; height: 18px;
    }
    QProgressBar::chunk { background-color: #f97316; border-radius: 5px; }
    QPushButton {
        background-color: #28315e; color: #ececf1;
        border: 1px solid rgba(255, 255, 255, 0.20);
        border-radius: 8px; padding: 8px 14px; font-weight: 600;
    }
    QPushButton:hover { background-color: #323d73; }
    QPushButton#primaryBtn {
        background-color: #f97316; color: #0d1642; border-color: #f97316;
    }
    QPushButton#primaryBtn:hover { background-color: #fb923c; }
"""


def choose_stt(*, force=False, media_only=False, voice_only=False):
    """First-run dialog and later menu action. Downloads begin only on a click."""
    if selected_model() and not force and not media_only and not voice_only:
        return
    from PySide6.QtCore import QPointF, QTimer, Qt
    from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen
    from PySide6.QtWidgets import QComboBox, QDialog, QHBoxLayout, QLabel, QProgressBar, QPushButton, QVBoxLayout

    class _SpeechComboBox(QComboBox):
        def paintEvent(self, event) -> None:
            super().paintEvent(event)
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            pen = QPen(QColor("#a5acc5"), 1.75)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            cx = float(self.width() - 15)
            cy = float(self.height()) / 2.0
            path = QPainterPath()
            path.moveTo(QPointF(cx - 4.5, cy - 2.0))
            path.lineTo(QPointF(cx, cy + 2.5))
            path.lineTo(QPointF(cx + 4.5, cy - 2.0))
            painter.drawPath(path)
            painter.end()

    recommended = recommend_local_stt_spec()
    dialog = QDialog()
    dialog.setWindowTitle("DecisionsAI - Speech Recognition")
    dialog.setStyleSheet(_DIALOG_STUDIO_STYLE)
    dialog.resize(540, 224)
    layout = QVBoxLayout(dialog)
    layout.setContentsMargins(20, 18, 20, 18)
    layout.setSpacing(12)

    label = QLabel(
        "No speech models are bundled in the app. Choose an on-device engine and click Download. "
        "Existing verified local copies on this Mac are reused automatically."
    )
    label.setWordWrap(True)
    layout.addWidget(label)

    engine = _SpeechComboBox()
    engine.addItem("Parakeet v3 ONNX - fastest & most accurate CPU model, 25 languages (670 MB)", "parakeet:v3")
    engine.addItem("Whisper Small ONNX - compact 99-language quantized model (249 MB)", "whisper:small")
    engine.addItem("Canary 180M Flash ONNX - EN / DE / ES / FR fast model (580 MB)", "canary:180m-flash")
    engine.addItem("Whisper Turbo ONNX - maximum 99-language accuracy (1.08 GB)", "whisper:turbo")
    engine.addItem("Whisper base.en - legacy whisper.cpp English model (148 MB)", "whisper")
    engine.addItem("Vosk - ultra-low-RAM English fallback (41 MB)", "vosk")
    idx = engine.findData(recommended)
    if idx >= 0:
        engine.setCurrentIndex(idx)

    if media_only:
        engine.clear()
        engine.addItem("Optional avatars, intro and sounds (~119 MB)", "optional_media")
        label.setText(
            "Optional visual media and sounds are not bundled. Click Download to install them into Application Support."
        )
        dialog.setWindowTitle("DecisionsAI - Optional Media")
    if voice_only:
        engine.clear()
        engine.addItem("Kokoro local voice (~327 MB voice pack)", "kokoro")
        label.setText(
            "Local voice output uses Kokoro ONNX weights. Click Download to install them in Application Support, "
            "or configure a cloud voice in Settings."
        )
        dialog.setWindowTitle("DecisionsAI - Local Voice")

    layout.addWidget(engine)
    bar = QProgressBar()
    layout.addWidget(bar)
    layout.addStretch()

    btn_row = QHBoxLayout()
    later = QPushButton("Skip for now")
    start = QPushButton("Download selected engine")
    start.setObjectName("primaryBtn")
    btn_row.addWidget(later)
    btn_row.addStretch()
    btn_row.addWidget(start)
    layout.addLayout(btn_row)

    events = queue.Queue()
    cancel = threading.Event()
    dialog.rejected.connect(cancel.set)
    later.clicked.connect(dialog.reject)
    timer = QTimer(dialog)

    def consume():
        while not events.empty():
            kind, value = events.get_nowait()
            if kind == "progress":
                done, total = value
                bar.setValue(int(done * 100 / max(1, total)))
                label.setText(f"Downloading: {done / 1e6:.1f} / {total / 1e6:.1f} MB. Cancel leaves voice unchanged.")
            elif kind == "done":
                timer.stop()
                dialog.accept()
            elif kind == "error":
                timer.stop()
                label.setText("Download failed: " + value + "\nYou can retry or skip for now.")
                start.setEnabled(True)
                engine.setEnabled(True)

    timer.timeout.connect(consume)

    def begin():
        cancel.clear()
        choice = engine.currentData()
        start.setEnabled(False)
        engine.setEnabled(False)
        label.setText("Checking local caches and connecting...")

        def worker():
            try:
                download_model(choice, lambda done, total: events.put(("progress", (done, total))), cancel)
                events.put(("done", None))
            except Exception as exc:
                events.put(("error", str(exc)))

        threading.Thread(target=worker, daemon=True, name="speech-model-download").start()
        timer.start(100)

    start.clicked.connect(begin)
    if os.environ.get("DECISIONSAI_SMOKE_TEST") == "1" and os.environ.get("DECISIONS_DATA_DIR"):
        QTimer.singleShot(100, dialog.reject)
    dialog.exec()
    cancel.set()


def install_speech_menu(app):
    from PySide6.QtGui import QAction
    from PySide6.QtWidgets import QMenuBar

    menu = QMenuBar(None)
    speech = menu.addMenu("Speech engine")
    action = QAction("Choose / download speech recognition (Parakeet / Whisper / Vosk)...", menu)

    def configure():
        choose_stt(force=True)
        if selected_model():
            app.start_agent_session(skip_welcome=True)

    action.triggered.connect(configure)
    speech.addAction(action)
    media = QAction("Download optional avatars and sounds...", menu)
    media.triggered.connect(lambda: choose_stt(force=True, media_only=True))
    speech.addAction(media)
    voice = QAction("Download optional Kokoro local voice...", menu)
    voice.triggered.connect(lambda: choose_stt(force=True, voice_only=True))
    speech.addAction(voice)
    app._speech_menu = menu
