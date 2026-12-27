"""Select application dependencies from the shared requirements list by tier and capability pack."""

from __future__ import annotations

import importlib.metadata
from pathlib import Path
import re
from typing import Iterable


# Speech/voice extensions installed only when selected in the user's profile.
_EXTENSIONS: dict[str, frozenset[str]] = {
    "whisper": frozenset({"pywhispercpp"}),
    "vosk": frozenset({"vosk"}),
    "parakeet": frozenset({"onnx-asr"}),
    "parakeet:v3": frozenset({"onnx-asr"}),
    "canary": frozenset({"onnx-asr"}),
    "canary:180m-flash": frozenset({"onnx-asr"}),
    "whisper_onnx_small": frozenset({"onnx-asr"}),
    "whisper:small": frozenset({"onnx-asr"}),
    "whisper_onnx_turbo": frozenset({"onnx-asr"}),
    "whisper:turbo": frozenset({"onnx-asr"}),
    "assemblyai": frozenset({"assemblyai"}),
    "elevenlabs": frozenset({"elevenlabs"}),
    "fishaudio": frozenset(),
    "kokoro": frozenset({"kokoro-onnx"}),
    "supertonic": frozenset({"supertonic"}),
}

# Lazy on-demand capability packs (Tier 1) excluded from Tier 0 initial download.
CAPABILITY_PACKS: dict[str, frozenset[str]] = {
    "docs": frozenset(
        {
            "pandas",
            "openpyxl",
            "reportlab",
            "pdfplumber",
            "pypdf2",
            "python-docx",
            "rarfile",
        }
    ),
    "vision-ocr": frozenset(
        {
            "opencv-python",
            "pytesseract",
        }
    ),
    "db-introspect": frozenset(
        {
            "psycopg",
            "pymysql",
        }
    ),
    "remote-rtc": frozenset(
        {
            "aiortc",
            "livekit",
            "pywebrtc-audio",
        }
    ),
    "rag-heavy": frozenset(
        {
            "torch",
            "torchaudio",
            "transformers",
            "sentence-transformers",
            "llama-index",
            "llama-index-embeddings-ollama",
            "llama-index-embeddings-openai",
            "llama-index-llms-ollama",
            "llama-index-llms-openai",
        }
    ),
    "browser-heavy": frozenset(
        {
            "browser-use",
            "playwright",
            "pyqt6-webengine",
            "pyqt6-qscintilla",
        }
    ),
    "voice-cloning-heavy": frozenset(
        {
            "coqui-tts",
            "kanade-tokenizer",
        }
    ),
    "dev": frozenset(
        {
            "pytest",
            "pytest-playwright",
            "hypothesis",
            "setuptools-rust",
        }
    ),
    "audio-dsp-heavy": frozenset(
        {
            "scipy",
            "scikit-learn",
            "resampy",
            "pyaudiodsptools",
        }
    ),
    "google-workspace": frozenset(
        {
            "google-api-core",
            "googleapis-common-protos",
            "grpcio-status",
        }
    ),
    "calendar-sync": frozenset(
        {
            "caldav",
            "icalendar",
        }
    ),
    "code-graph": frozenset(
        {
            "tree-sitter",
            "tree-sitter-typescript",
            "tree-sitter-javascript",
        }
    ),
    "langchain-legacy": frozenset(
        {
            "langchain-community",
        }
    ),
}

_DEFERRED: frozenset[str] = (
    frozenset(
        {
            "headroom-ai",
            "yt-dlp",
        }
    )
    .union(*_EXTENSIONS.values())
    .union(*CAPABILITY_PACKS.values())
)


def normalize_package_name(raw_name: str) -> str:
    return re.sub(r"[-_.]+", "-", raw_name).lower()


def is_distribution_complete(package_name: str) -> bool:
    """Check that pip/uv finished writing `INSTALLER` metadata (guards against half-interrupted installs)."""
    try:
        dist = importlib.metadata.distribution(package_name)
        installer_marker = dist.read_text("INSTALLER")
        if installer_marker is not None:
            return bool(installer_marker.strip())
        return bool(dist.version)
    except importlib.metadata.PackageNotFoundError:
        return False


def selected_requirements(
    path: Path,
    *,
    stt: str,
    tts: str,
    packs: Iterable[str] = (),
) -> list[str]:
    """Keep tested pins for Tier 0 core packages, selected speech engines, and requested capability packs."""
    selected: set[str] = set(_EXTENSIONS.get(stt, frozenset())) | set(_EXTENSIONS.get(tts, frozenset()))
    for pack in packs:
        if pack not in CAPABILITY_PACKS:
            raise KeyError(f"Unknown capability pack: {pack!r}")
        selected |= CAPABILITY_PACKS[pack]

    requirements: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        requirement = line.partition(" #")[0].strip()
        if not requirement or requirement.startswith("#"):
            continue
        name = re.match(r"[A-Za-z0-9_.-]+", requirement)
        if name is None:
            raise ValueError(f"Unsupported requirement syntax in {path.name}")
        package = normalize_package_name(name[0])
        if package not in _DEFERRED or package in selected:
            if package == "pywhispercpp":
                # Official CPython 3.12 wheels avoid native toolchain installs.
                requirements.extend(("--only-binary=pywhispercpp", "pywhispercpp==1.5.1"))
            elif package == "pyside6":
                # PySide6 metapackage pulls pyside6-webengine (239 MiB) + addons (86 MiB) + pdf.
                # Core Oracle/desktop UI only requires PySide6-Essentials (QtCore/QtGui/QtWidgets).
                requirements.append("PySide6-Essentials")
            else:
                requirements.append(requirement)
    return requirements


def pack_requirements(path: Path, pack: str) -> list[str]:
    """Return only the requirement lines belonging to one named Tier 1 capability pack."""
    if pack not in CAPABILITY_PACKS:
        raise KeyError(f"Unknown capability pack: {pack!r}")
    wanted = CAPABILITY_PACKS[pack]
    out: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        requirement = line.partition(" #")[0].strip()
        if not requirement or requirement.startswith("#"):
            continue
        name = re.match(r"[A-Za-z0-9_.-]+", requirement)
        if name is None:
            continue
        if normalize_package_name(name[0]) in wanted:
            out.append(requirement)
    return out
