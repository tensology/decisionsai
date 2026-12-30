"""Offline tests for scripts/check_image_edit_live.py with a stubbed provider boundary."""

from __future__ import annotations

import base64
import importlib.util
import io
import json
import sys
from pathlib import Path

import pytest
from PIL import Image

from distr.core.agent.tools.vision.image_generator import image_to_base64


def _load_script():
    path = Path(__file__).resolve().parents[2] / "scripts" / "check_image_edit_live.py"
    spec = importlib.util.spec_from_file_location("check_image_edit_live", path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


mod = _load_script()


@pytest.fixture
def photo(tmp_path):
    path = tmp_path / "yard.png"
    Image.new("RGB", (64, 48), (40, 120, 60)).save(path)
    return str(path)


@pytest.fixture
def other_photo(tmp_path):
    path = tmp_path / "other.png"
    Image.new("RGB", (64, 48), (200, 30, 30)).save(path)
    return str(path)


def _png_bytes(color=(10, 20, 30)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 24), color).save(buf, format="PNG")
    return buf.getvalue()


def _payload(photo, model="google/gemini-nano-banana-3", image_b64=None, text="Edit the yard"):
    b64 = image_b64 if image_b64 is not None else image_to_base64(photo)
    content = [
        {"type": "text", "text": text},
        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
    ]
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": content}],
        "modalities": ["image", "text"],
    }
    if "gemini" in model:
        payload["image_config"] = {"aspect_ratio": "1:1", "image_size": "1K"}
    return payload


def _success_result(tmp_path, photo, *, provider="openrouter", model="google/gemini-nano-banana-3", payload=None):
    output = tmp_path / "edited.png"
    output.write_bytes(_png_bytes())
    pay = payload if payload is not None else _payload(photo, model=model)
    return mod.ProviderBoundaryResult(
        provider=provider,
        model=model,
        payload=pay,
        payload_size=len(json.dumps(pay)),
        status_code=200,
        image_base64=base64.b64encode(output.read_bytes()).decode("ascii"),
        output_path=str(output),
        duration_s=1.25,
        cost=0.0123,
    )


def _run(tmp_path, photo, result, **kwargs):
    calls = []

    def boundary(**kw):
        calls.append(kw)
        return result

    report_path = tmp_path / "report.json"
    report = mod.run_check(
        photo=photo,
        prompt="Add shade cloth. Do not change anything else",
        live=True,
        provider_call=boundary,
        report_path=str(report_path),
        **kwargs,
    )
    assert json.loads(report_path.read_text()) == report
    return report, calls


def test_correct_request_passes_and_report_has_required_fields(tmp_path, photo):
    result = _success_result(tmp_path, photo)
    report, calls = _run(tmp_path, photo, result)

    assert report["status"] == "PASS"
    assert len(calls) == 1
    assert report["provider"] == "openrouter"
    assert report["model"] == "google/gemini-nano-banana-3"
    assert report["photo_hash"]
    assert report["payload_size"] == result.payload_size
    assert report["output_path"].endswith("edited.png")
    assert report["duration_s"] == 1.25
    assert report["cost"] == 0.0123
    for key in ("provider", "model", "photo_hash", "payload_size", "output_path", "duration_s", "cost", "status"):
        assert key in report


def test_wrong_model_fails(tmp_path, photo):
    result = _success_result(
        tmp_path, photo, model="google/gemini-3.1-flash-image"
    )
    report, _ = _run(tmp_path, photo, result)
    assert report["status"] == "FAIL"
    assert "wrong_model" in report["reasons"]


def test_missing_source_photo_fails_without_calling_provider(tmp_path, photo):
    calls = []

    report = mod.run_check(
        photo=str(tmp_path / "missing.png"),
        prompt="Edit. Do not change anything else",
        live=True,
        provider_call=lambda **kw: calls.append(kw),
    )
    assert report["status"] == "FAIL"
    assert "missing_photo" in report["reasons"]
    assert calls == []


def test_different_photo_in_payload_fails(tmp_path, photo, other_photo):
    payload = _payload(photo, image_b64=image_to_base64(other_photo))
    result = _success_result(tmp_path, photo, payload=payload)
    report, _ = _run(tmp_path, photo, result)
    assert report["status"] == "FAIL"
    assert "photo_mismatch" in report["reasons"]


def test_text_to_image_fallback_without_image_url_fails(tmp_path, photo):
    payload = {
        "model": "google/gemini-nano-banana-3",
        "messages": [{"role": "user", "content": "Edit the yard"}],
        "modalities": ["image", "text"],
    }
    result = _success_result(tmp_path, photo, payload=payload)
    report, _ = _run(tmp_path, photo, result)
    assert report["status"] == "FAIL"
    assert "text_to_image_fallback" in report["reasons"]


def test_402_fails(tmp_path, photo):
    result = mod.ProviderBoundaryResult(
        provider="openrouter",
        model="google/gemini-nano-banana-3",
        status_code=402,
        error="OpenRouter balance below $1 for image output",
    )
    report, _ = _run(tmp_path, photo, result)
    assert report["status"] == "FAIL"
    assert "http_402" in report["reasons"]


def test_corrupt_output_fails(tmp_path, photo):
    result = _success_result(tmp_path, photo)
    result.image_base64 = base64.b64encode(b"not an image").decode("ascii")
    Path(result.output_path).write_bytes(b"not an image")
    report, _ = _run(tmp_path, photo, result)
    assert report["status"] == "FAIL"
    assert "corrupt_image" in report["reasons"]


def test_timeout_fails(tmp_path, photo):
    result = mod.ProviderBoundaryResult(
        provider="openrouter",
        model="google/gemini-nano-banana-3",
        timed_out=True,
        error="Request timeout after 120 seconds",
    )
    report, _ = _run(tmp_path, photo, result)
    assert report["status"] == "FAIL"
    assert "timeout" in report["reasons"]


def test_missing_returned_image_fails_as_text_only(tmp_path, photo):
    result = _success_result(tmp_path, photo)
    result.image_base64 = None
    result.output_path = None
    result.response_text = "I edited the photo for you"
    report, _ = _run(tmp_path, photo, result)
    assert report["status"] == "FAIL"
    assert "text_only_response" in report["reasons"]


def test_expected_failure_passes_on_clear_error_and_no_image(tmp_path, photo):
    result = mod.ProviderBoundaryResult(
        provider="openrouter",
        model="google/gemini-nano-banana-3",
        status_code=402,
        error="Error: OpenRouter balance below $1 for image output",
    )
    report, _ = _run(tmp_path, photo, result, expect_failure=True)
    assert report["status"] == "PASS"


def test_expected_failure_fails_if_substitute_image_produced(tmp_path, photo):
    result = _success_result(tmp_path, photo)
    report, _ = _run(tmp_path, photo, result, expect_failure=True)
    assert report["status"] == "FAIL"
    assert "substitute_image_produced" in report["reasons"]


def test_dry_run_makes_no_network_call(tmp_path, photo):
    calls = []

    def forbidden(**kwargs):
        calls.append(kwargs)
        raise AssertionError("dry run must not call provider boundary")

    report_path = tmp_path / "dry.json"
    report = mod.run_check(
        photo=photo,
        prompt="Add shade cloth. Do not change anything else",
        live=False,
        provider_call=forbidden,
        report_path=str(report_path),
    )
    assert report["status"] == "PASS"
    assert report["dry_run"] is True
    assert report["live_call_made"] is False
    assert report["checks"]["network_calls"] == 0
    assert calls == []
    assert json.loads(report_path.read_text())["mode"] == "dry_run"


def test_cli_dry_run_default_does_not_call_live_boundary(tmp_path, photo, monkeypatch, capsys):
    def forbidden(**kwargs):
        raise AssertionError("--live was not passed")

    monkeypatch.setattr(mod, "live_decisions_provider_call", forbidden)
    report_path = tmp_path / "cli.json"
    rc = mod.main(
        ["--photo", photo, "--prompt", "Add shade cloth. Do not change anything else", "--report", str(report_path)]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert json.loads(report_path.read_text())["status"] == "PASS"


def test_cli_subprocess_dry_run_from_repo_root(tmp_path, photo):
    import subprocess

    repo_root = Path(__file__).resolve().parents[2]
    report_path = tmp_path / "cli_sub.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(repo_root / "scripts" / "check_image_edit_live.py"),
            "--photo",
            photo,
            "--prompt",
            "Add shade cloth. Do not change anything else",
            "--report",
            str(report_path),
        ],
        capture_output=True,
        text=True,
        cwd=str(repo_root),
    )
    assert proc.returncode == 0, proc.stderr
    report = json.loads(report_path.read_text())
    assert report["status"] == "PASS"
    assert report["dry_run"] is True
    assert report["live_call_made"] is False


def test_report_redacts_api_keys_and_base64(tmp_path, photo):
    result = _success_result(tmp_path, photo)
    long_b64 = base64.b64encode(_png_bytes()).decode("ascii") * 5
    result.error = f"Authorization: Bearer sk-supersecretkey12345 data:image/png;base64,{long_b64}"
    report, _ = _run(tmp_path, photo, result)
    serialized = json.dumps(report)
    assert "sk-supersecretkey12345" not in serialized
    assert long_b64 not in serialized
    assert "provider" in report and "model" in report


def test_oversized_photo_uses_prepared_image_for_comparison(tmp_path):
    path = tmp_path / "large.png"
    Image.new("RGB", (1600, 900), (90, 140, 30)).save(path)
    prepared = image_to_base64(str(path))
    assert prepared is not None
    result = _success_result(tmp_path, str(path), payload=_payload(str(path)))
    report, _ = _run(tmp_path, str(path), result)
    assert report["status"] == "PASS"
    assert report["prepared_photo_hash"]


def test_wrong_provider_fails(tmp_path, photo):
    result = _success_result(tmp_path, photo, provider="kie")
    report, _ = _run(tmp_path, photo, result)
    assert report["status"] == "FAIL"
    assert "wrong_provider" in report["reasons"]


def test_missing_provider_is_not_assumed(tmp_path, photo):
    result = _success_result(tmp_path, photo, provider=None)
    report, _ = _run(tmp_path, photo, result)
    assert report["status"] == "FAIL"
    assert "missing_actual_route" in report["reasons"]


def test_live_observed_fingerprint_passes_without_reconstructed_payload(tmp_path, photo):
    output = tmp_path / "edited.png"
    output.write_bytes(_png_bytes())
    prepared_hash = mod._sha256_bytes(image_to_base64(photo).encode("utf-8"))
    result = mod.ProviderBoundaryResult(
        provider="openrouter",
        model="google/gemini-nano-banana-3",
        payload=None,
        payload_size=123456,
        has_images=True,
        sent_image_hashes=[prepared_hash],
        status_code=200,
        image_base64=base64.b64encode(output.read_bytes()).decode("ascii"),
        output_path=str(output),
        cost=0.017,
    )
    report, _ = _run(tmp_path, photo, result)
    assert report["status"] == "PASS"
    assert report["payload_size"] == 123456
    assert report["cost"] == 0.017
    assert report["checks"]["sent_photo_hashes"] == [prepared_hash]


def test_live_observed_different_photo_fails(tmp_path, photo, other_photo):
    output = tmp_path / "edited.png"
    output.write_bytes(_png_bytes())
    other_hash = mod._sha256_bytes(image_to_base64(other_photo).encode("utf-8"))
    result = mod.ProviderBoundaryResult(
        provider="openrouter",
        model="google/gemini-nano-banana-3",
        payload=None,
        payload_size=123456,
        has_images=True,
        sent_image_hashes=[other_hash],
        status_code=200,
        image_base64=base64.b64encode(output.read_bytes()).decode("ascii"),
        output_path=str(output),
    )
    report, _ = _run(tmp_path, photo, result)
    assert report["status"] == "FAIL"
    assert "photo_mismatch" in report["reasons"]


def test_live_has_images_without_observable_photo_fails(tmp_path, photo):
    output = tmp_path / "edited.png"
    output.write_bytes(_png_bytes())
    result = mod.ProviderBoundaryResult(
        provider="openrouter",
        model="google/gemini-nano-banana-3",
        payload=None,
        payload_size=123456,
        has_images=True,
        sent_image_hashes=None,
        status_code=200,
        image_base64=base64.b64encode(output.read_bytes()).decode("ascii"),
        output_path=str(output),
    )
    report, _ = _run(tmp_path, photo, result)
    assert report["status"] == "FAIL"
    assert "missing_sent_photo" in report["reasons"]


def test_live_boundary_observes_logged_fingerprint_and_cost(tmp_path, photo, monkeypatch):
    import requests

    log = tmp_path / "app.log"
    log.write_text("")
    output = tmp_path / "edited.png"
    output.write_bytes(_png_bytes())
    prepared_hash = mod._sha256_bytes(image_to_base64(photo).encode("utf-8"))

    class Resp:
        def __init__(self, data=None):
            self._data = data

        def raise_for_status(self):
            return None

        def json(self):
            return self._data

    def fake_post(url, **kwargs):
        if url.endswith("/api/chat-images"):
            return Resp({"name": "yard.png", "path": photo})
        if url.endswith("/api/agents"):
            return Resp({"id": "chat-1"})
        if url.endswith("/send"):
            log.write_text(
                "OpenRouter request: model=google/gemini-nano-banana-3, payload_size=777, "
                f"has_images=True, image_sha256={prepared_hash}\n"
                "OpenRouter image generation successful: model=google/gemini-nano-banana-3, cost=0.024\n"
                "ImageGenerator: Image produced by openrouter/google/gemini-nano-banana-3\n"
            )
            return Resp({"turn_id": None, "turn_status": {"done": True, "assistant_text": f"Image saved to: {output}"}})
        raise AssertionError(url)

    def fake_get(url, **kwargs):
        assert url.endswith("/api/agents/chat-1")
        return Resp({"messages": [{"role": "assistant", "content": f"Image saved to: {output}"}]})

    monkeypatch.setattr(requests, "post", fake_post)
    monkeypatch.setattr(requests, "get", fake_get)

    result = mod.live_decisions_provider_call(
        photo=photo,
        prompt="Edit the yard. Do not change anything else",
        log_path=str(log),
    )
    assert result.provider == "openrouter"
    assert result.model == "google/gemini-nano-banana-3"
    assert result.payload is None
    assert result.has_images is True
    assert result.sent_image_hashes == [prepared_hash]
    assert result.payload_size == 777
    assert result.cost == 0.024
    assert result.output_path == str(output)


def test_cli_dry_run_without_report_flag_writes_no_default_file(tmp_path, photo, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        mod,
        "live_decisions_provider_call",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("--live was not passed")),
    )
    rc = mod.main(["--photo", photo, "--prompt", "Add shade cloth. Do not change anything else"])
    assert rc == 0
    assert not (tmp_path / mod.DEFAULT_REPORT).exists()
