"""On-device CPU speech-to-text catalog via onnx-asr + ONNX Runtime.

Adapted from Freefall's local_speech.py (MIT) for DecisionsAI:
- Supports `parakeet:v3` (670 MB, 25 languages), `canary:180m-flash` (580 MB,
  en/de/es/fr), `whisper:small` (249 MB, 99 languages), and `whisper:turbo`
  (1.08 GB, 99 languages).
- Reuses existing SHA-256-verified copies from local caches (Freefall, Handy,
  or HuggingFace cache) before downloading any bytes over the network.
- Writes downloads via `.part` temporary files in the target folder and
  atomically replaces only after exact byte count and SHA-256 match, so an
  interrupted or corrupted download never appears installed.
- Uses `onnxruntime` + `numpy` already shipped in DecisionsAI's core tier.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.metadata
import logging
import os
import shutil
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

import httpx

logger = logging.getLogger(__name__)

RATE = 16_000
THREADS = 4
CHUNK = 1 << 20


class LocalSpeechError(RuntimeError):
    """User-facing error when a local ONNX speech model cannot run or download.

    ``detail`` holds the full reason for logs when ``message`` is a short UI line.
    """

    def __init__(self, message: str, detail: str | None = None):
        super().__init__(message)
        self.detail = detail or message


@dataclass(frozen=True)
class LocalOnnxModelSpec:
    spec: str
    display_name: str
    folder: str
    repo: str
    revision: str
    files: dict[str, tuple[str, int, str]]  # local_name: (remote_rel_path, size_bytes, sha256)
    kind: str  # onnx_asr model type
    variant: str  # quantization suffix expected by onnx_asr
    languages: tuple[str, ...] = ()

    @property
    def total_bytes(self) -> int:
        return sum(size for _, size, _ in self.files.values())


MODELS: dict[str, LocalOnnxModelSpec] = {
    "parakeet:v3": LocalOnnxModelSpec(
        spec="parakeet:v3",
        display_name="Parakeet v3 (Local ONNX)",
        folder="parakeet-tdt-0.6b-v3-int8",
        repo="istupakov/parakeet-tdt-0.6b-v3-onnx",
        revision="36f28a2de19134f6ff12d6fe9da639041b92ae7f",
        files={
            "config.json": (
                "config.json",
                131,
                "7bca5613d27a6afbd685bc7fed04a216e75370c5e62db1d14dbd97bbdc8b29cd",
            ),
            "vocab.txt": (
                "vocab.txt",
                93939,
                "d58544679ea4bc6ac563d1f545eb7d474bd6cfa467f0a6e2c1dc1c7d37e3c35d",
            ),
            "decoder_joint-model.int8.onnx": (
                "decoder_joint-model.int8.onnx",
                18202004,
                "eea7483ee3d1a30375daedc8ed83e3960c91b098812127a0d99d1c8977667a70",
            ),
            "encoder-model.int8.onnx": (
                "encoder-model.int8.onnx",
                652183999,
                "6139d2fa7e1b086097b277c7149725edbab89cc7c7ae64b23c741be4055aff09",
            ),
        },
        kind="nemo-conformer-tdt",
        variant="int8",
    ),
    "canary:180m-flash": LocalOnnxModelSpec(
        spec="canary:180m-flash",
        display_name="Canary 180M Flash (Local ONNX)",
        folder="canary-180m-flash-mix",
        repo="istupakov/canary-180m-flash-onnx",
        revision="a9b578f6113a23995e1e75224ead44db1582e74b",
        files={
            "config.json": (
                "config.json",
                193,
                "9aaa81c1b2c812b338e9ad4fbe008ce5e8f0dea54adcf7730b5409af0e494734",
            ),
            "vocab.txt": (
                "vocab.txt",
                53555,
                "2dae6fc7815f9640645e0c765522b278ee0cef49b482d91f6913e334628d3e77",
            ),
            "decoder-model.mix.onnx": (
                "decoder-model.int8.onnx",
                85218444,
                "e606b2a5560c1d6f2438c81bca47788ba2a23fa084d2175bb3671d164dc80a2a",
            ),
            "encoder-model.mix.onnx": (
                "encoder-model.onnx",
                497039619,
                "412ba7a5e2c8c4b925ac3a3d7c2447e631c4d19c7908311a0709c3db36eb051f",
            ),
        },
        kind="nemo-conformer-aed",
        variant="mix",
        languages=("en", "de", "es", "fr"),
    ),
    "whisper:small": LocalOnnxModelSpec(
        spec="whisper:small",
        display_name="Whisper Small (Local ONNX)",
        folder="whisper-small-quantized",
        repo="onnx-community/whisper-small",
        revision="36050c46d777d46dc4b5f43f6d90574fc38f8732",
        files={
            "config.json": (
                "config.json",
                2227,
                "457854d452f17661e197d74aee12b8e74fb75ba30ebfaa7426d0d61ea1e08a18",
            ),
            "vocab.json": (
                "vocab.json",
                1036584,
                "50d6a919f0a0601d56a04eb583c780d18553aa388254ba3158eb6a00f13e2c1a",
            ),
            "added_tokens.json": (
                "added_tokens.json",
                34604,
                "9715fd2243b6f06a5858b5e32950d2853f73dd5bc201aafcf76f5082a2d8acd1",
            ),
            "encoder_model_quantized.onnx": (
                "onnx/encoder_model_quantized.onnx",
                92326160,
                "a43a83f3c5361cd591cfa7c36f14b43cf7cb22f47a415cc14a8d557be800fa92",
            ),
            "decoder_model_merged_quantized.onnx": (
                "onnx/decoder_model_merged_quantized.onnx",
                156750845,
                "ec07c3cbb64172c39791e26ee870a65ac22b458c36722bfe2776b3dbf741e0c9",
            ),
        },
        kind="whisper",
        variant="quantized",
    ),
    "whisper:turbo": LocalOnnxModelSpec(
        spec="whisper:turbo",
        display_name="Whisper Turbo (Local ONNX)",
        folder="whisper-large-v3-turbo-quantized",
        repo="onnx-community/whisper-large-v3-turbo",
        revision="360ebcde2559d60bb474678be3c1de9ef347d01a",
        files={
            "config.json": (
                "config.json",
                1332,
                "35cd83669f75bc2867f3b3a4461850392d5e308cd6ea951c3700539883c28df1",
            ),
            "vocab.json": (
                "vocab.json",
                1036558,
                "e2aa043ef015641d363d8288e7c241c85e36a5c761fb303598e0710233344387",
            ),
            "added_tokens.json": (
                "added_tokens.json",
                34648,
                "3c51f66c4c21f9e126970078f11ae77a78c74aee8df606ee9daba86e467108e0",
            ),
            "encoder_model_quantized.onnx": (
                "onnx/encoder_model_quantized.onnx",
                644822195,
                "d2f853dc3254fdc0079f55dd4433ea716ac98ec5574d3b475f288f2a77cebba9",
            ),
            "decoder_model_merged_quantized.onnx": (
                "onnx/decoder_model_merged_quantized.onnx",
                439936716,
                "61481bd3be3a445d5a4b9070e8f8b2c6cc4fbbbbdc9f0e7ed048a132b8b84e0d",
            ),
        },
        kind="whisper",
        variant="quantized",
    ),
}

DEFAULT_ONNX_SPEC = "parakeet:v3"

# Map DecisionsAI installer/packaged_stt keys <-> canonical specs
ENGINE_ALIAS_TO_SPEC: dict[str, str] = {
    "parakeet": "parakeet:v3",
    "parakeet:v3": "parakeet:v3",
    "canary": "canary:180m-flash",
    "canary:180m-flash": "canary:180m-flash",
    "whisper_onnx_small": "whisper:small",
    "whisper:small": "whisper:small",
    "whisper_onnx_turbo": "whisper:turbo",
    "whisper:turbo": "whisper:turbo",
}

SPEC_TO_DISPLAY_LABEL: dict[str, str] = {
    key: model.display_name for key, model in MODELS.items()
}


def normalize_onnx_spec(value: str | None) -> str | None:
    """Resolve an alias, spec, or display label to a canonical MODELS key."""
    if not value:
        return None
    cleaned = value.strip()
    lower = cleaned.lower()
    if lower in ENGINE_ALIAS_TO_SPEC:
        return ENGINE_ALIAS_TO_SPEC[lower]
    if lower.startswith("onnx:"):
        rest = lower.split(":", 1)[1].strip()
        if rest in ENGINE_ALIAS_TO_SPEC:
            return ENGINE_ALIAS_TO_SPEC[rest]
    for spec, model in MODELS.items():
        if model.display_name.lower() == lower or model.folder.lower() == lower:
            return spec
    if "parakeet" in lower:
        return "parakeet:v3"
    if "canary" in lower:
        return "canary:180m-flash"
    if "onnx" in lower and "turbo" in lower:
        return "whisper:turbo"
    if "onnx" in lower and "small" in lower:
        return "whisper:small"
    return None


def recommend_local_stt_spec(total_ram_gb: float | None = None) -> str:
    """Recommend `parakeet:v3` on >=8 GB RAM machines, `whisper:small` below 8 GB."""
    if total_ram_gb is None:
        try:
            import psutil

            total_ram_gb = psutil.virtual_memory().total / (1024**3)
        except Exception:
            total_ram_gb = 8.0
    return "parakeet:v3" if total_ram_gb >= 7.5 else "whisper:small"


def models_root() -> Path:
    override = (os.environ.get("DECISIONS_SPEECH_MODELS_DIR") or "").strip()
    if override:
        return Path(override).expanduser()
    from distr.core.paths import user_data_root

    return user_data_root() / "models" / "speech"


def model_dir(spec: str, root: Path | None = None) -> Path:
    canonical = normalize_onnx_spec(spec) or spec
    if canonical not in MODELS:
        raise KeyError(f"Unknown ONNX speech model spec: {spec!r}")
    base = root if root is not None else models_root()
    return base / MODELS[canonical].folder


def external_model_caches() -> list[Path]:
    """Local directories where Freefall or Handy may have already verified weights."""
    home = Path.home()
    candidates = [
        home / ".freefall" / "models",
    ]
    if sys.platform == "darwin":
        candidates.extend(
            [
                home / "Library" / "Application Support" / "Freefall" / "models",
                home / "Library" / "Application Support" / "com.pais.handy" / "models",
            ]
        )
    return [p for p in candidates if p.is_dir()]


def python_supported() -> bool:
    return (3, 11) <= sys.version_info[:2] < (3, 14)


def runtime_available() -> bool:
    """Verify complete pip/uv installation via INSTALLER metadata."""
    try:
        for dist_name in ("onnx-asr", "onnxruntime", "numpy"):
            dist = importlib.metadata.distribution(dist_name)
            if not (dist.read_text("INSTALLER") or "").strip():
                return False
        return True
    except importlib.metadata.PackageNotFoundError:
        return False


def is_installed(spec: str, root: Path | None = None) -> bool:
    """Check whether all expected files exist with their exact verified byte sizes."""
    canonical = normalize_onnx_spec(spec)
    if not canonical or canonical not in MODELS:
        return False
    folder = model_dir(canonical, root=root)
    return all(
        (folder / local_name).is_file() and (folder / local_name).stat().st_size == size
        for local_name, (_, size, _) in MODELS[canonical].files.items()
    )


def problem(spec: str, root: Path | None = None) -> str | None:
    """Return a plain-language reason if `spec` cannot run right now, else None."""
    canonical = normalize_onnx_spec(spec)
    if not canonical or canonical not in MODELS:
        return f"Unknown local ONNX speech model: {spec!r}"
    if not python_supported():
        return (
            f"Local ONNX speech requires Python 3.11-3.13 (running "
            f"{sys.version_info.major}.{sys.version_info.minor})."
        )
    if not runtime_available():
        return (
            "Local ONNX speech runtime (onnx-asr / onnxruntime / numpy) is not completely installed. "
            "Run: pip install onnx-asr==0.13.0"
        )
    if not is_installed(canonical, root=root):
        return (
            f"Speech model {canonical} is not downloaded yet. "
            "Download it in Speech engine settings or first-run setup."
        )
    return None


def downloaded(exclude: str = "", root: Path | None = None) -> str | None:
    """Return another installed, runnable local speech model spec as a fallback."""
    excluded = normalize_onnx_spec(exclude) if exclude else ""
    for spec in MODELS:
        if spec != excluded and problem(spec, root=root) is None:
            return spec
    return None


def _iter_file_chunks(path: Path) -> Iterable[bytes]:
    with path.open("rb") as handle:
        while chunk := handle.read(CHUNK):
            yield chunk


def install_model(
    spec: str,
    progress: Callable[[int, int], None] = lambda _done, _total: None,
    cancelled: threading.Event | None = None,
    *,
    root: Path | None = None,
    extra_caches: Iterable[Path] | None = None,
    http: httpx.Client | None = None,
) -> Path:
    """Reuse a verified local copy or download `spec` with `.part` + SHA-256 verification."""
    canonical = normalize_onnx_spec(spec)
    if not canonical or canonical not in MODELS:
        raise LocalSpeechError(f"Unknown ONNX speech model: {spec!r}")
    model = MODELS[canonical]
    folder = model_dir(canonical, root=root)
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise LocalSpeechError(f"Cannot create speech model folder {folder}: {exc}") from exc

    total = model.total_bytes
    done = 0
    cache_roots = list(external_model_caches() if extra_caches is None else extra_caches)
    client = http or httpx.Client(follow_redirects=True, timeout=httpx.Timeout(30.0))
    try:
        for local_name, (remote_rel, expected_size, expected_sha) in model.files.items():
            if cancelled is not None and cancelled.is_set():
                raise InterruptedError("Download cancelled; no model activated")
            target = folder / local_name

            def _atomic_verified_write(
                chunks: Iterable[bytes],
                *,
                target_path: Path = target,
                size_limit: int = expected_size,
                sha_hex: str = expected_sha,
                prior_done: int = done,
            ) -> bool:
                digest = hashlib.sha256()
                received = 0
                fd, tmp_name = tempfile.mkstemp(
                    prefix=f"{target_path.name}.",
                    suffix=".part",
                    dir=folder,
                )
                part = Path(tmp_name)
                try:
                    with os.fdopen(fd, "wb") as out:
                        for chunk in chunks:
                            if cancelled is not None and cancelled.is_set():
                                raise InterruptedError("Download cancelled; no model activated")
                            received += len(chunk)
                            if received > size_limit:
                                return False
                            out.write(chunk)
                            digest.update(chunk)
                            progress(min(total, prior_done + received), total)
                    if received != size_limit or digest.hexdigest() != sha_hex:
                        return False
                    os.replace(part, target_path)
                    return True
                finally:
                    part.unlink(missing_ok=True)

            # Check already-installed target and external local caches first (verified by full SHA-256)
            candidate_sources = [target]
            for cache_dir in cache_roots:
                candidate_sources.append(cache_dir / model.folder / local_name)
                candidate_sources.append(cache_dir / model.folder / remote_rel)

            reused = False
            for candidate in candidate_sources:
                if candidate.is_file() and candidate.stat().st_size == expected_size:
                    if candidate == target:
                        # Verify existing target hash once during install/repair
                        digest = hashlib.sha256()
                        for chunk in _iter_file_chunks(target):
                            digest.update(chunk)
                        if digest.hexdigest() == expected_sha:
                            progress(min(total, done + expected_size), total)
                            reused = True
                            break
                    elif _atomic_verified_write(_iter_file_chunks(candidate)):
                        logger.info("Reused verified local ONNX speech file from %s", candidate)
                        reused = True
                        break

            if not reused:
                url = f"https://huggingface.co/{model.repo}/resolve/{model.revision}/{remote_rel}"
                try:
                    with client.stream("GET", url) as resp:
                        resp.raise_for_status()
                        ok = _atomic_verified_write(resp.iter_bytes(CHUNK))
                except httpx.HTTPError as exc:
                    raise LocalSpeechError(
                        f"Failed downloading {local_name} ({type(exc).__name__}). Check connection and retry."
                    ) from exc
                if not ok:
                    raise LocalSpeechError(
                        f"Model checksum or size mismatch for {local_name}; no model activated."
                    )
            done += expected_size
    finally:
        if http is None:
            client.close()
    return folder


def remove_model(spec: str, root: Path | None = None) -> None:
    canonical = normalize_onnx_spec(spec)
    if not canonical:
        return
    folder = model_dir(canonical, root=root)
    shutil.rmtree(folder, ignore_errors=True)


def preferred_language(supported: tuple[str, ...]) -> str:
    """Resolve user's preferred ISO 639-1 language for models that require one (Canary)."""
    wanted = [os.environ.get("DECISIONS_STT_LANGUAGE", "")]
    if sys.platform == "darwin":
        try:
            from Foundation import NSLocale

            wanted.extend(list(NSLocale.preferredLanguages()))
        except Exception:
            pass
    wanted.append(os.environ.get("LANG", ""))
    for tag in wanted:
        code = tag.replace("_", "-").split("-")[0].lower()
        if code in supported:
            return code
    return supported[0]


class OnnxSpeechEngine:
    """Loaded ONNX ASR model wrapper with pure-NumPy 16 kHz resampling."""

    def __init__(self, spec: str, root: Path | None = None):
        import numpy as np
        import onnx_asr
        import onnxruntime as ort

        canonical = normalize_onnx_spec(spec) or spec
        err = problem(canonical, root=root)
        if err:
            raise RuntimeError(err)
        meta = MODELS[canonical]
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = min(THREADS, os.cpu_count() or 1)
        opts.log_severity_level = 3
        self._np = np
        self.spec = canonical
        self.folder = model_dir(canonical, root=root)
        self._default_options = (
            {"language": preferred_language(meta.languages)} if meta.languages else {}
        )
        self._asr = onnx_asr.load_model(
            meta.kind,
            str(self.folder),
            quantization=meta.variant,
            sess_options=opts,
            providers=["CPUExecutionProvider"],
        )

    def transcribe_pcm(self, pcm: bytes, rate: int = RATE, language_hint: str = "") -> str:
        np = self._np
        usable = pcm[: (len(pcm) // 2) * 2]
        if not usable:
            return ""
        wave = np.frombuffer(usable, dtype=np.int16).astype(np.float32) / 32768.0
        return self.transcribe_float32(wave, rate=rate, language_hint=language_hint)

    def transcribe_float32(self, wave, rate: int = RATE, language_hint: str = "") -> str:
        np = self._np
        arr = np.asarray(wave, dtype=np.float32)
        if arr.ndim > 1:
            arr = np.mean(arr, axis=1).astype(np.float32)
        if rate != RATE and len(arr) > 0:
            target_len = int(len(arr) * RATE / rate)
            if target_len <= 0:
                return ""
            at = np.arange(target_len, dtype=np.float32) * (rate / RATE)
            arr = np.interp(at, np.arange(len(arr), dtype=np.float32), arr).astype(np.float32)
        if len(arr) < RATE // 10:
            return ""
        langs = MODELS[self.spec].languages
        opts = {"language": language_hint} if (langs and language_hint in langs) else self._default_options
        return str(self._asr.recognize(arr, sample_rate=RATE, **opts)).strip()


_shared_engine: OnnxSpeechEngine | None = None
_shared_root: Path | None = None
_engine_lock = threading.Lock()


def transcribe_sync(
    spec: str,
    pcm: bytes | None,
    *,
    rate: int = RATE,
    language_hint: str = "",
    root: Path | None = None,
) -> str:
    """Thread-safe singleton load + PCM transcription (pcm=None warms the model only)."""
    global _shared_engine, _shared_root
    canonical = normalize_onnx_spec(spec) or spec
    resolved_root = (root or models_root()).resolve()
    with _engine_lock:
        if (
            _shared_engine is None
            or _shared_engine.spec != canonical
            or _shared_root != resolved_root
        ):
            if err := problem(canonical, root=root):
                raise LocalSpeechError(err)
            _shared_engine = None
            _shared_engine = OnnxSpeechEngine(canonical, root=root)
            _shared_root = resolved_root
        if pcm is None:
            return ""
        return _shared_engine.transcribe_pcm(pcm, rate=rate, language_hint=language_hint)


def preload_async(spec: str, *, root: Path | None = None) -> bool:
    """Preload `spec` on a daemon thread so the first PTT press never stalls."""
    canonical = normalize_onnx_spec(spec)
    if not canonical or problem(canonical, root=root) is not None:
        return False
    threading.Thread(
        target=transcribe_sync,
        args=(canonical, None),
        kwargs={"root": root},
        name=f"onnx-stt-preload-{canonical}",
        daemon=True,
    ).start()
    return True


async def transcribe_async(
    spec: str,
    pcm: bytes,
    *,
    rate: int = RATE,
    language_hint: str = "",
    root: Path | None = None,
) -> str:
    return await asyncio.to_thread(
        transcribe_sync,
        spec,
        pcm,
        rate=rate,
        language_hint=language_hint,
        root=root,
    )
