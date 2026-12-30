#!/usr/bin/env python3
"""Reusable live check for Decisions image edits.

Default mode is a dry run: it validates the source photo and prepares the image
exactly as `image_generator.image_to_base64` would, without making any network
call. Pass `--live` to drive one edit through the running Decisions app (new
conversation, speaking off, attached photo) and verify:

1. the expected provider/model was actually called;
2. the outgoing request carried the prepared attached photo as `image_url`;
3. the response is a decodable image that was saved.

A redacted JSON report is written for live runs (default
check_image_edit_report.json) or whenever --report is passed; a plain dry run
writes no file unless asked. API keys and full base64 images are never written
to the report.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

DEFAULT_EXPECTED_PROVIDER = "openrouter"
DEFAULT_EXPECTED_MODEL = "google/gemini-nano-banana-3"
DEFAULT_BASE_URL = "http://127.0.0.1:8765"
DEFAULT_REPORT = "check_image_edit_report.json"


@dataclass
class ProviderBoundaryResult:
    """What the provider boundary observed for one edit request."""

    provider: Optional[str] = None
    model: Optional[str] = None
    payload: Optional[dict[str, Any]] = None
    payload_size: Optional[int] = None
    status_code: Optional[int] = None
    response_text: Optional[str] = None
    error: Optional[str] = None
    timed_out: bool = False
    image_base64: Optional[str] = None
    output_path: Optional[str] = None
    duration_s: float = 0.0
    cost: Optional[float] = None
    outgoing_call_count: Optional[int] = None
    has_images: Optional[bool] = None
    sent_image_hashes: Optional[list[str]] = None


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _source_photo_prepare(photo_path: str) -> tuple[Optional[str], Optional[str]]:
    """Return (prepared_b64, source_sha256) or (None, None) on failure."""
    path = Path(photo_path)
    if not path.is_file():
        return None, None
    try:
        raw = path.read_bytes()
    except OSError:
        return None, None
    from distr.core.agent.tools.vision.image_generator import image_to_base64

    prepared = image_to_base64(str(path))
    return prepared, _sha256_bytes(raw)


def _extract_sent_images(payload: Optional[dict[str, Any]]) -> list[str]:
    images: list[str] = []
    if not isinstance(payload, dict):
        return images
    for msg in payload.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict) or part.get("type") != "image_url":
                continue
            image_url = part.get("image_url")
            url = image_url.get("url") if isinstance(image_url, dict) else image_url
            if isinstance(url, str) and ";base64," in url:
                images.append(url.split(";base64,", 1)[1])
    return images


def _decode_image_bytes(image_b64: str) -> tuple[Optional[bytes], Optional[str]]:
    if not isinstance(image_b64, str) or not image_b64.strip():
        return None, "empty image data"
    data_part = image_b64
    if data_part.startswith("data:") and ";base64," in data_part:
        data_part = data_part.split(";base64,", 1)[1]
    try:
        raw = base64.b64decode(data_part, validate=True)
    except Exception as exc:
        return None, f"invalid base64: {type(exc).__name__}"
    try:
        from PIL import Image

        with Image.open(io.BytesIO(raw)) as im:
            im.verify()
        with Image.open(io.BytesIO(raw)) as im2:
            im2.load()
            if im2.size[0] <= 0 or im2.size[1] <= 0:
                return None, "invalid image dimensions"
    except Exception as exc:
        return None, f"undecodable image: {type(exc).__name__}: {exc}"
    return raw, None


def _has_clear_error(result: ProviderBoundaryResult) -> bool:
    for text in (result.error, result.response_text):
        if isinstance(text, str) and len(text.strip()) >= 5:
            lowered = text.lower()
            if (
                "error" in lowered
                or "http " in lowered
                or "failed" in lowered
                or "balance" in lowered
                or "timeout" in lowered
                or "unauthorized" in lowered
            ):
                return True
    return bool(result.status_code and result.status_code >= 400)


def _verify_expected_failure(result: ProviderBoundaryResult) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    if result.timed_out:
        reasons.append("timeout")
    if not _has_clear_error(result):
        reasons.append("expected_failure_without_clear_error")
    if result.image_base64 and str(result.image_base64).strip():
        reasons.append("substitute_image_produced")
    if result.output_path and Path(str(result.output_path)).is_file():
        reasons.append("substitute_image_saved")
    if result.outgoing_call_count is not None and result.outgoing_call_count > 1:
        reasons.append("more_than_one_paid_call")
    return (not reasons), reasons


def _verify_success(
    result: ProviderBoundaryResult,
    *,
    prepared_b64: Optional[str],
    expected_provider: str,
    expected_model: str,
) -> tuple[bool, list[str], dict[str, Any]]:
    reasons: list[str] = []
    checks: dict[str, Any] = {}

    if result.timed_out:
        reasons.append("timeout")
    if result.status_code == 402:
        reasons.append("http_402")
    elif result.status_code is not None and result.status_code >= 400:
        reasons.append(f"http_{result.status_code}")
    if result.error and str(result.error).strip():
        reasons.append("provider_error_returned")

    payload = result.payload if isinstance(result.payload, dict) else None
    actual_provider = (result.provider or "").strip().lower()
    actual_model = (result.model or "").strip()
    payload_model = str(payload.get("model") or "").strip() if payload else ""

    if payload and not actual_model and payload_model:
        actual_model = payload_model

    checks["route"] = {
        "expected_provider": expected_provider,
        "expected_model": expected_model,
        "actual_provider": actual_provider or None,
        "actual_model": actual_model or None,
    }

    if not actual_provider or not actual_model:
        reasons.append("missing_actual_route")
    else:
        if actual_provider != expected_provider.strip().lower():
            reasons.append("wrong_provider")
        if actual_model != expected_model.strip():
            reasons.append("wrong_model")
    if payload and payload_model and payload_model != expected_model.strip():
        if "wrong_model" not in reasons:
            reasons.append("wrong_model")

    if payload is not None:
        sent_images = _extract_sent_images(payload)
        checks["request_image_count"] = len(sent_images)
        if not sent_images:
            reasons.append("text_to_image_fallback")
        elif prepared_b64 is None:
            reasons.append("photo_prepare_failed")
        else:
            prepared_hash = _sha256_bytes(prepared_b64.encode("utf-8"))
            sent_hashes = [_sha256_bytes(img.encode("utf-8")) for img in sent_images]
            checks["prepared_photo_hash"] = prepared_hash
            checks["sent_photo_hashes"] = sent_hashes
            if prepared_b64 not in sent_images:
                reasons.append("photo_mismatch")
        computed_size = len(json.dumps(payload))
        checks["computed_payload_size"] = computed_size
        if result.payload_size is not None and int(result.payload_size) != computed_size:
            reasons.append("payload_size_mismatch")
    elif result.has_images is not None or result.sent_image_hashes is not None:
        hashes = [h for h in (result.sent_image_hashes or []) if isinstance(h, str) and h]
        checks["request_image_count"] = len(hashes)
        if result.has_images is False or (result.has_images is None and not hashes):
            reasons.append("text_to_image_fallback")
        elif not hashes:
            reasons.append("missing_sent_photo")
        elif prepared_b64 is None:
            reasons.append("photo_prepare_failed")
        else:
            prepared_hash = _sha256_bytes(prepared_b64.encode("utf-8"))
            checks["prepared_photo_hash"] = prepared_hash
            checks["sent_photo_hashes"] = hashes
            if prepared_hash not in hashes:
                reasons.append("photo_mismatch")
    else:
        reasons.append("missing_request_payload")

    if result.payload_size is not None:
        checks["payload_size"] = int(result.payload_size)
    elif payload is not None:
        checks["payload_size"] = len(json.dumps(payload))

    if result.image_base64 is None or not str(result.image_base64).strip():
        reason = "text_only_response" if (result.response_text or "").strip() else "no_image_returned"
        reasons.append(reason)
    else:
        decoded, decode_err = _decode_image_bytes(str(result.image_base64))
        if decoded is None:
            reasons.append("corrupt_image")
            checks["decode_error"] = decode_err
        else:
            checks["response_image_bytes"] = len(decoded)
            checks["response_image_sha256"] = _sha256_bytes(decoded)
            out_path = str(result.output_path or "").strip()
            if not out_path:
                reasons.append("output_not_saved")
            elif not Path(out_path).is_file():
                reasons.append("output_not_saved")
            else:
                try:
                    saved_bytes = Path(out_path).read_bytes()
                except OSError:
                    reasons.append("output_not_saved")
                else:
                    if saved_bytes != decoded:
                        reasons.append("saved_image_mismatch")
                    _, saved_err = _decode_image_bytes(
                        base64.b64encode(saved_bytes).decode("ascii")
                    )
                    if saved_err:
                        reasons.append("corrupt_saved_output")
                    checks["output_path"] = out_path
                    checks["output_image_sha256"] = _sha256_bytes(saved_bytes)

    if result.outgoing_call_count is not None and result.outgoing_call_count > 1:
        reasons.append("more_than_one_paid_call")

    return (not reasons), reasons, checks


_SECRET_PATTERNS = [
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]+"),
    re.compile(r"sk-[A-Za-z0-9_\-]{6,}"),
    re.compile(r"(?i)(api[_-]?key\s*[:=]\s*)[^\s,;\"']+"),
]
_LONG_B64 = re.compile(r"[A-Za-z0-9+/=]{120,}")


def _redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(v) for v in value]
    if isinstance(value, str):
        text = value
        for pattern in _SECRET_PATTERNS:
            text = pattern.sub(lambda m: (m.group(1) if m.lastindex else "") + "[redacted]", text)
        text = _LONG_B64.sub("[redacted-base64]", text)
        return text
    return value


def _base_report(
    *,
    photo: str,
    prompt: str,
    expected_provider: str,
    expected_model: str,
    live: bool,
    expect_failure: bool,
) -> dict[str, Any]:
    return {
        "schema": "decisions.image_edit_live_check.v1",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "mode": "live" if live else "dry_run",
        "dry_run": not live,
        "live_call_made": False,
        "expected_failure": bool(expect_failure),
        "expected_provider": expected_provider,
        "expected_model": expected_model,
        "provider": None,
        "model": None,
        "photo_path": str(photo),
        "photo_hash": None,
        "prepared_photo_hash": None,
        "payload_size": None,
        "output_path": None,
        "duration_s": 0.0,
        "cost": None,
        "status": "FAIL",
        "reasons": [],
        "checks": {},
        "prompt_length": len(prompt or ""),
    }


def run_check(
    *,
    photo: str,
    prompt: str,
    expected_provider: str = DEFAULT_EXPECTED_PROVIDER,
    expected_model: str = DEFAULT_EXPECTED_MODEL,
    live: bool = False,
    expect_failure: bool = False,
    provider_call: Optional[Callable[..., ProviderBoundaryResult]] = None,
    base_url: str = DEFAULT_BASE_URL,
    timeout: float = 180.0,
    log_path: Optional[str] = None,
    report_path: Optional[str] = None,
) -> dict[str, Any]:
    """Run the check and optionally write the redacted JSON report."""
    report = _base_report(
        photo=photo,
        prompt=prompt,
        expected_provider=expected_provider,
        expected_model=expected_model,
        live=live,
        expect_failure=expect_failure,
    )
    if not str(prompt or "").strip():
        report["reasons"] = ["prompt_missing"]
        return _finish(report, report_path)

    prepared_b64, source_hash = _source_photo_prepare(str(photo))
    report["photo_hash"] = source_hash
    if source_hash is None:
        report["reasons"] = ["missing_photo"]
        return _finish(report, report_path)
    if prepared_b64 is None:
        report["reasons"] = ["photo_prepare_failed"]
        return _finish(report, report_path)
    report["prepared_photo_hash"] = _sha256_bytes(prepared_b64.encode("utf-8"))

    if not live:
        report["status"] = "PASS"
        report["checks"] = {
            "local_photo_valid": True,
            "network_calls": 0,
            "prepared_photo_bytes": len(prepared_b64),
        }
        return _finish(report, report_path)

    call = provider_call or live_decisions_provider_call
    started = time.monotonic()
    try:
        result = call(
            photo=str(photo),
            prompt=prompt,
            expected_provider=expected_provider,
            expected_model=expected_model,
            base_url=base_url,
            timeout=timeout,
            log_path=log_path,
        )
    except Exception as exc:  # boundary failures are reported, not raised
        result = ProviderBoundaryResult(error=f"{type(exc).__name__}: {exc}")
    elapsed = time.monotonic() - started
    report["live_call_made"] = True

    if not isinstance(result, ProviderBoundaryResult):
        report["reasons"] = ["invalid_provider_result"]
        return _finish(report, report_path)

    report["duration_s"] = round(
        float(result.duration_s) if result.duration_s and result.duration_s > 0 else elapsed, 3
    )
    report["provider"] = result.provider
    report["model"] = result.model
    report["cost"] = result.cost
    report["output_path"] = result.output_path
    report["error"] = _redact(result.error) if result.error else None
    report["status_code"] = result.status_code
    report["timed_out"] = bool(result.timed_out)
    if result.payload_size is not None:
        report["payload_size"] = int(result.payload_size)

    if expect_failure:
        ok, reasons = _verify_expected_failure(result)
        report["reasons"] = reasons
        report["status"] = "PASS" if ok else "FAIL"
        return _finish(report, report_path)

    ok, reasons, checks = _verify_success(
        result,
        prepared_b64=prepared_b64,
        expected_provider=expected_provider,
        expected_model=expected_model,
    )
    report["reasons"] = reasons
    report["checks"] = checks
    report["status"] = "PASS" if ok else "FAIL"
    if result.payload_size is None and checks.get("payload_size") is not None:
        report["payload_size"] = checks["payload_size"]
    return _finish(report, report_path)


def _finish(report: dict[str, Any], report_path: Optional[str]) -> dict[str, Any]:
    redacted = _redact(report)
    if report_path:
        out = Path(report_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(redacted, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return redacted


# ---------------------------------------------------------------------------
# Live Decisions app boundary
# ---------------------------------------------------------------------------

_OPENROUTER_REQUEST_RE = re.compile(
    r"OpenRouter request:\s*model=([^,\s]+),\s*payload_size=(\d+),\s*has_images=(True|False)"
    r"(?:,\s*image_sha256=([0-9a-f]+(?:,[0-9a-f]+)*|none))?"
)
_OPENROUTER_SUCCESS_RE = re.compile(
    r"OpenRouter image generation successful:\s*model=([^,\s]+)(?:,\s*cost=([^,\s]+))?"
)


def _discover_log_path(log_path: Optional[str]) -> Optional[str]:
    if log_path:
        return log_path
    try:
        from distr.core.kanban.evidence import discover_log_path

        return discover_log_path()
    except Exception:
        return None


def _read_new_log_lines(path: Optional[str], offset: int) -> tuple[list[str], int]:
    if not path or not os.path.isfile(path):
        return [], offset
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            handle.seek(offset)
            chunk = handle.read()
            new_offset = handle.tell()
        return chunk.splitlines(), new_offset
    except OSError:
        return [], offset


def _extract_saved_path(text: str) -> Optional[str]:
    if not text:
        return None
    match = re.search(r"saved to:\s*(.+)", text)
    if not match:
        return None
    path = match.group(1).splitlines()[0].strip()
    return path or None


def live_decisions_provider_call(
    *,
    photo: str,
    prompt: str,
    expected_provider: str = DEFAULT_EXPECTED_PROVIDER,
    expected_model: str = DEFAULT_EXPECTED_MODEL,
    base_url: str = DEFAULT_BASE_URL,
    timeout: float = 180.0,
    log_path: Optional[str] = None,
) -> ProviderBoundaryResult:
    """Drive one edit through the running Decisions app and observe the route."""
    del expected_provider, expected_model
    import requests

    base = str(base_url).rstrip("/")
    started = time.monotonic()
    result = ProviderBoundaryResult()
    resolved_log = _discover_log_path(log_path)

    try:
        with open(photo, "rb") as handle:
            upload = requests.post(
                f"{base}/api/chat-images",
                files={"file": (Path(photo).name, handle)},
                timeout=min(float(timeout), 60.0),
            )
        upload.raise_for_status()
        uploaded = upload.json()
        image_name = uploaded.get("name") or uploaded.get("path")
        if not image_name:
            result.error = "Upload did not return an image name/path"
            result.duration_s = time.monotonic() - started
            return result

        created = requests.post(
            f"{base}/api/agents",
            json={
                "title": f"Image edit live check {datetime.now().strftime('%Y%m%d-%H%M%S')}",
                "speak": False,
            },
            timeout=min(float(timeout), 60.0),
        )
        created.raise_for_status()
        chat_id = created.json().get("id")
        if not chat_id:
            result.error = "Decisions did not return a conversation id"
            result.duration_s = time.monotonic() - started
            return result

        log_offset = os.path.getsize(resolved_log) if resolved_log and os.path.isfile(resolved_log) else 0
        sent = requests.post(
            f"{base}/api/agents/{chat_id}/send",
            params={"wait": "true", "timeout": int(max(1, min(timeout, 300)))},
            json={"message": prompt, "speak": False, "image_path": image_name},
            timeout=float(timeout) + 15.0,
        )
        sent.raise_for_status()
        sent_payload = sent.json()
        turn_id = sent_payload.get("turn_id")
        turn_status = sent_payload.get("turn_status") or {}
        if turn_id and not turn_status.get("done"):
            polled = requests.get(
                f"{base}/api/agents/{chat_id}/turns/{turn_id}",
                params={"wait": "true", "timeout": int(max(1, min(timeout, 300)))},
                timeout=float(timeout) + 15.0,
            )
            polled.raise_for_status()
            turn_status = polled.json()

        assistant_text = str(turn_status.get("assistant_text") or "")
        chat_resp = requests.get(f"{base}/api/agents/{chat_id}", timeout=60.0)
        chat_resp.raise_for_status()
        messages = chat_resp.json().get("messages") or []

        tool_text = ""
        combined_texts: list[str] = [assistant_text]
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            tool_event = msg.get("tool_event")
            if isinstance(tool_event, dict) and tool_event.get("tool_name") == "image_generator":
                tool_text = str(tool_event.get("result_detail") or tool_event.get("result_summary") or "")
                combined_texts.append(tool_text)
            elif msg.get("role") == "assistant":
                content = msg.get("content") or msg.get("response") or ""
                if content:
                    combined_texts.append(str(content))

        log_lines, _ = _read_new_log_lines(resolved_log, log_offset)
        requests_seen = []
        produced = None
        log_cost: Optional[float] = None
        log_errors: list[str] = []
        for line in log_lines:
            match = _OPENROUTER_REQUEST_RE.search(line)
            if match:
                hash_field = match.group(4) or ""
                hashes = [] if hash_field in ("", "none") else hash_field.split(",")
                requests_seen.append((match.group(1), int(match.group(2)), match.group(3) == "True", hashes))
            success_match = _OPENROUTER_SUCCESS_RE.search(line)
            if success_match and success_match.group(2):
                try:
                    log_cost = float(success_match.group(2))
                except ValueError:
                    log_cost = None
            produced_match = re.search(r"ImageGenerator: Image produced by ([^/\s]+)/([^\s]+)", line)
            if produced_match:
                produced = (produced_match.group(1), produced_match.group(2))
            if "image generation failed" in line.lower() or "did not generate an image" in line:
                log_errors.append(line.strip())

        result.outgoing_call_count = len(requests_seen) or None
        result.cost = log_cost
        if requests_seen:
            actual_model, payload_size, has_images, image_hashes = requests_seen[-1]
            result.provider = "openrouter"
            result.model = actual_model
            result.payload_size = payload_size
            result.has_images = has_images
            result.sent_image_hashes = image_hashes
        if produced:
            result.provider = produced[0].lower()
            result.model = produced[1]

        saved_path = None
        for text in combined_texts:
            saved_path = _extract_saved_path(text)
            if saved_path:
                break
        error_text = ""
        for text in combined_texts:
            if text.strip().lower().startswith("error:") or "\nerror:" in text.lower():
                error_text = text.strip()
                break
        if not error_text and log_errors:
            error_text = log_errors[-1]
        if not error_text and turn_status.get("error"):
            error_text = str(turn_status.get("error"))

        if saved_path and Path(saved_path).is_file() and not error_text:
            raw = Path(saved_path).read_bytes()
            result.image_base64 = base64.b64encode(raw).decode("ascii")
            result.output_path = saved_path
        elif error_text:
            result.error = error_text
            result.status_code = 402 if "balance below" in error_text.lower() or "402" in error_text else None
            result.timed_out = "timeout" in error_text.lower()
        elif saved_path:
            result.output_path = saved_path
        else:
            result.error = error_text or assistant_text[:300] or "No image result found in conversation"
            result.response_text = assistant_text
        result.duration_s = time.monotonic() - started
        return result
    except requests.exceptions.Timeout:
        result.timed_out = True
        result.error = "Request timeout waiting for Decisions/image provider"
        result.duration_s = time.monotonic() - started
        return result
    except Exception as exc:
        result.error = f"{type(exc).__name__}: {exc}"
        result.duration_s = time.monotonic() - started
        return result


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify one Decisions image edit route/photo/output. Dry run by default."
    )
    parser.add_argument("--photo", required=True, help="Path to the source photo")
    parser.add_argument("--prompt", required=True, help="Edit prompt to send")
    parser.add_argument("--expected-provider", default=DEFAULT_EXPECTED_PROVIDER)
    parser.add_argument("--expected-model", default=DEFAULT_EXPECTED_MODEL)
    parser.add_argument("--live", action="store_true", help="Allow exactly one paid live call")
    parser.add_argument(
        "--expect-failure",
        action="store_true",
        help="Expect a clear error and no substitute image",
    )
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--timeout", type=float, default=180.0)
    parser.add_argument("--log-path", default=None, help="Decisions app log to observe")
    parser.add_argument(
        "--report",
        default=None,
        help=f"JSON report path (default for --live: {DEFAULT_REPORT}; dry run writes none unless given)",
    )
    args = parser.parse_args(argv)
    report_path = args.report or (DEFAULT_REPORT if args.live else None)

    report = run_check(
        photo=args.photo,
        prompt=args.prompt,
        expected_provider=args.expected_provider,
        expected_model=args.expected_model,
        live=bool(args.live),
        expect_failure=bool(args.expect_failure),
        base_url=args.base_url,
        timeout=args.timeout,
        log_path=args.log_path,
        report_path=report_path,
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report.get("status") == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
