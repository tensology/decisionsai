"""Wave 1 verification: tiered capability packs, ONNX local STT catalog, cache reuse, and bundle hygiene."""

from __future__ import annotations

import hashlib
import plistlib
import stat
import threading
from pathlib import Path

import httpx
import pytest

from distr.core import packaged_stt
from distr.core.agent.config_loader import resolve_stt_config
from distr.core.audio import onnx_local_speech as ols
from distr.core.install_profile import InstallProfile
from distr.core.install_requirements import (
    CAPABILITY_PACKS,
    is_distribution_complete,
    pack_requirements,
    selected_requirements,
)
from installer import bundle_hygiene

REQUIREMENTS = Path(__file__).resolve().parents[2] / "requirements.txt"


def test_tier0_defers_heavy_capability_packs_and_selects_onnx_asr():
    core = selected_requirements(REQUIREMENTS, stt="parakeet:v3", tts="kokoro")
    assert any(line.startswith("onnx-asr==") for line in core)
    assert any(line.startswith("kokoro-onnx") for line in core)
    # All Tier 1 heavy packs stay out of Tier 0 download
    for deferred_pkg in (
        "pandas",
        "opencv-python",
        "pytesseract",
        "reportlab",
        "psycopg",
        "aiortc",
        "livekit",
        "torch",
        "pytest",
        "setuptools-rust",
    ):
        assert not any(line.lower().startswith(deferred_pkg) for line in core), deferred_pkg

    # Requesting a specific pack pulls only that pack's requirements in
    with_docs = selected_requirements(REQUIREMENTS, stt="openai", tts="openai", packs=("docs",))
    assert any(line.startswith("pandas>=") for line in with_docs)
    assert any(line.startswith("reportlab>=") for line in with_docs)
    assert not any(line.startswith("opencv-python") for line in with_docs)

    docs_only = pack_requirements(REQUIREMENTS, "docs")
    assert len(docs_only) == len(CAPABILITY_PACKS["docs"])
    assert is_distribution_complete("onnx-asr") is True
    assert is_distribution_complete("definitely-not-installed-pkg-xyz") is False


@pytest.mark.parametrize(
    ("label", "expected_spec"),
    [
        ("Parakeet v3 (Local ONNX)", "parakeet:v3"),
        ("parakeet:v3", "parakeet:v3"),
        ("onnx:parakeet", "parakeet:v3"),
        ("Canary 180M Flash (Local ONNX)", "canary:180m-flash"),
        ("Whisper Small (Local ONNX)", "whisper:small"),
        ("Whisper Turbo (Local ONNX)", "whisper:turbo"),
    ],
)
def test_resolve_stt_config_maps_onnx_local_models(label: str, expected_spec: str):
    resolved = resolve_stt_config(label)
    assert resolved == {"engine": "onnx_local", "model": expected_spec}


def test_install_profile_supports_all_onnx_stt_tiers():
    p = InstallProfile("ollama", "ornith:9b", "parakeet:v3", "", "kokoro", "", "af_heart")
    s = p.settings({})
    assert s["transcription_model"] == "Parakeet v3 (Local ONNX)"
    assert s["input_speech"] == "Parakeet v3 (Local ONNX)"
    assert ols.recommend_local_stt_spec(16.0) == "parakeet:v3"
    assert ols.recommend_local_stt_spec(4.0) == "whisper:small"


def test_onnx_install_reuses_verified_external_cache_without_network(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    payload_cfg = b'{"model":"parakeet"}'
    payload_vocab = b"hello\nworld\n"
    fake_spec = ols.LocalOnnxModelSpec(
        spec="parakeet:v3",
        display_name="Parakeet v3 (Local ONNX)",
        folder="parakeet-tdt-0.6b-v3-int8",
        repo="istupakov/parakeet-tdt-0.6b-v3-onnx",
        revision="deadbeef",
        files={
            "config.json": ("config.json", len(payload_cfg), hashlib.sha256(payload_cfg).hexdigest()),
            "vocab.txt": ("vocab.txt", len(payload_vocab), hashlib.sha256(payload_vocab).hexdigest()),
        },
        kind="nemo-conformer-tdt",
        variant="int8",
    )
    monkeypatch.setitem(ols.MODELS, "parakeet:v3", fake_spec)

    ext_cache = tmp_path / "FreefallCache"
    ext_folder = ext_cache / fake_spec.folder
    ext_folder.mkdir(parents=True)
    (ext_folder / "config.json").write_bytes(payload_cfg)
    (ext_folder / "vocab.txt").write_bytes(payload_vocab)

    def _forbid_network(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("Should not hit network when verified local cache exists")

    client = httpx.Client(transport=httpx.MockTransport(_forbid_network))
    target_root = tmp_path / "decisions_speech"
    progress_calls: list[tuple[int, int]] = []
    installed_dir = ols.install_model(
        "parakeet:v3",
        progress=lambda d, t: progress_calls.append((d, t)),
        root=target_root,
        extra_caches=[ext_cache],
        http=client,
    )
    client.close()

    assert installed_dir == target_root / fake_spec.folder
    assert ols.is_installed("parakeet:v3", root=target_root)
    assert progress_calls[-1] == (fake_spec.total_bytes, fake_spec.total_bytes)
    assert not list(installed_dir.glob("*.part"))


def test_onnx_install_rejects_corrupted_sha256_and_leaves_no_partial_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    good = b"good-bytes"
    bad = b"corrupted!"
    fake_spec = ols.LocalOnnxModelSpec(
        spec="whisper:small",
        display_name="Whisper Small (Local ONNX)",
        folder="whisper-small-quantized",
        repo="onnx-community/whisper-small",
        revision="deadbeef",
        files={
            "config.json": ("config.json", len(good), hashlib.sha256(good).hexdigest()),
        },
        kind="whisper",
        variant="quantized",
    )
    monkeypatch.setitem(ols.MODELS, "whisper:small", fake_spec)

    client = httpx.Client(transport=httpx.MockTransport(lambda _req: httpx.Response(200, content=bad)))
    target_root = tmp_path / "decisions_speech"
    with pytest.raises(ols.LocalSpeechError, match="checksum"):
        ols.install_model(
            "whisper:small",
            root=target_root,
            extra_caches=[],
            http=client,
        )
    client.close()

    assert not ols.is_installed("whisper:small", root=target_root)
    folder = target_root / fake_spec.folder
    assert not (folder / "config.json").exists()
    assert not list(folder.glob("*.part"))


def test_packaged_stt_activates_and_reads_onnx_selection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    payload = b"verified-onnx"
    fake_spec = ols.LocalOnnxModelSpec(
        spec="parakeet:v3",
        display_name="Parakeet v3 (Local ONNX)",
        folder="parakeet-tdt-0.6b-v3-int8",
        repo="istupakov/parakeet-tdt-0.6b-v3-int8",
        revision="abc",
        files={"config.json": ("config.json", len(payload), hashlib.sha256(payload).hexdigest())},
        kind="nemo-conformer-tdt",
        variant="int8",
    )
    monkeypatch.setitem(ols.MODELS, "parakeet:v3", fake_spec)
    speech_root = tmp_path / "speech"
    monkeypatch.setattr(packaged_stt, "_root", lambda: speech_root)

    def _fake_install(spec, progress, cancelled, root):
        folder = root / fake_spec.folder
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "config.json").write_bytes(payload)
        progress(len(payload), len(payload))
        return folder

    monkeypatch.setattr(packaged_stt, "install_onnx_model", _fake_install)
    out = packaged_stt.download_model("parakeet:v3", lambda *_: None, threading.Event())
    assert out == str(speech_root / fake_spec.folder)
    assert packaged_stt.selected_model() == {"engine": "parakeet:v3", "path": out}
    assert packaged_stt.cached_model_path("parakeet:v3") == out


def test_bundle_hygiene_prunes_bloat_catches_leaks_and_orders_inside_out(tmp_path: Path):
    app = tmp_path / "DecisionsAI.app"
    macos = app / "Contents" / "MacOS"
    frameworks = app / "Contents" / "Frameworks" / "Sub.framework"
    resources = app / "Contents" / "Resources" / "distr"
    macos.mkdir(parents=True)
    frameworks.mkdir(parents=True)
    resources.mkdir(parents=True)

    main_bin = macos / "DecisionsAI"
    main_bin.write_bytes(b"\xcf\xfa\xed\xfe" + b"\x00" * 32)
    main_bin.chmod(main_bin.stat().st_mode | stat.S_IXUSR)
    leaf_dylib = frameworks / "libleaf.dylib"
    leaf_dylib.write_bytes(b"\xcf\xfa\xed\xfe" + b"\x00" * 16)

    with (app / "Contents" / "Info.plist").open("wb") as fp:
        plistlib.dump({"CFBundleIdentifier": "com.tensology.decisionsai"}, fp)

    # Plant prunable bloat + preserved distr code
    bloat_pip = app / "Contents" / "Frameworks" / "pip"
    bloat_pip.mkdir(parents=True)
    (bloat_pip / "huge.py").write_bytes(b"x" * 8192)
    bloat_tk = app / "Contents" / "Frameworks" / "tkinter"
    bloat_tk.mkdir(parents=True)
    (bloat_tk / "tk.py").write_bytes(b"y" * 4096)
    (resources / "keep.py").write_text("VALUE = 1\n", encoding="utf-8")

    reclaimed = bundle_hygiene.prune_app_bundle(app)
    assert reclaimed >= 12288
    assert not bloat_pip.exists()
    assert not bloat_tk.exists()
    assert (resources / "keep.py").is_file()

    # Leak check clean first, then catches forbidden build path
    assert bundle_hygiene.find_bundle_leaks(app, ["/private/build/secret-root"]) == []
    (resources / "leaked.txt").write_text("built at /private/build/secret-root/out", encoding="utf-8")
    leaks = bundle_hygiene.find_bundle_leaks(app, ["/private/build/secret-root"])
    assert len(leaks) == 1
    assert "leaked.txt" in leaks[0]

    # Inside-out signing order: leaf dylib -> Sub.framework -> main binary -> outer .app
    targets = bundle_hygiene.collect_signing_targets(app)
    assert targets.index(leaf_dylib) < targets.index(frameworks)
    assert targets.index(frameworks) < targets.index(main_bin)
    assert targets[-1] == app
