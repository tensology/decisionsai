from __future__ import annotations

"""
Local sidecar HTTP client (R23).

Python tools talk to the Go sidecar on ``127.0.0.1:DECISIONSAI_SIDECAR_HTTP_PORT`` (default 11435).
``GET /health`` returns HTTP 200 with JSON ``ok: true`` plus ``wire_version``, ``os``, ``tools``, etc.
"""

# Must stay aligned with ``sidecarWireVersion`` in ``DecisionsAI/sidecar/main.go`` and the relay
# ``SIDECAR_WIRE_VERSION_MAX_SUPPORTED`` in ``decisions.tensology.com/backend/app/main.py``.
SIDECAR_WIRE_VERSION = 1

import logging
import os
import platform
from typing import Any

import requests

logger = logging.getLogger(__name__)


def sidecar_http_port() -> int:
    return int(os.environ.get("DECISIONSAI_SIDECAR_HTTP_PORT", "11435"))


def sidecar_base_url() -> str:
    return f"http://127.0.0.1:{sidecar_http_port()}"


def sidecar_health(timeout: float = 2.0) -> dict[str, Any] | None:
    """
    Probe ``GET /health``. Returns the decoded JSON body when ``ok`` is truthy, else ``None``.
    """
    try:
        r = requests.get(f"{sidecar_base_url()}/health", timeout=timeout)
        if r.status_code != 200:
            return None
        data = r.json()
        if isinstance(data, dict) and data.get("ok"):
            return data
        return None
    except Exception as e:
        logger.debug("sidecar health check failed: %s", e)
        return None


def is_sidecar_reachable(timeout: float = 2.0) -> bool:
    return sidecar_health(timeout=timeout) is not None


_MUTATING_SIDECAR_TOOLS: frozenset[str] = frozenset(
    {
        "click",
        "double_click",
        "right_click",
        "drag",
        "scroll",
        "type",
        "type_text",
        "press",
        "press_key",
        "hotkey",
        "key_combo",
        "mouse_move",
        "mouse_down",
        "mouse_up",
    }
)


def _apply_secure_field_mask_to_result(tool: str, params: dict, result: dict) -> dict:
    """Black out any AXSecureTextField/password rects on captured screenshot payloads."""
    if "screenshot" not in tool and "capture" not in tool:
        return result
    secure_rects = params.get("secure_rects")
    ax_elements = params.get("ax_elements") or result.get("elements")
    if not secure_rects and not ax_elements:
        return result
    img_key = next((k for k in ("data", "image_base64", "image", "screenshot") if isinstance(result.get(k), str) and result.get(k)), None)
    if not img_key:
        return result
    try:
        import base64
        from io import BytesIO
        from PIL import Image
        from distr.core.capture.secure_field_mask import extract_secure_field_rects, mask_secure_fields

        rects = list(secure_rects or [])
        if ax_elements:
            rects.extend(extract_secure_field_rects(ax_elements))
        if not rects:
            return result
        raw_bytes = base64.b64decode(result[img_key])
        with Image.open(BytesIO(raw_bytes)) as im:
            fmt = (im.format or "JPEG").upper()
            masked = mask_secure_fields(im, rects)
            buf = BytesIO()
            masked.save(buf, format=fmt)
        patched = dict(result)
        patched[img_key] = base64.b64encode(buf.getvalue()).decode("ascii")
        patched["secure_fields_masked"] = len(rects)
        return patched
    except Exception as exc:
        logger.debug("Secure-field screenshot masking skipped: %s", exc)
        return result


def call_sidecar_tool(tool: str, params: dict, *, timeout: float = 120, owner: str = "desktop-agent") -> dict:
    """
    ``POST /tool/{tool}`` with JSON body.

    On macOS, supported window/screenshot/accessibility tools run in the Decisions
    process first so TCC grants attach to the app. Other tools use the Sidecar.
    Mutating input tools acquire ``desktop_acting_lease`` to prevent cursor collisions.
    """
    from contextlib import nullcontext
    from distr.core.safety.acting_lease import desktop_acting_lease

    lease_ctx = (
        desktop_acting_lease.hold(owner, task_label=f"sidecar:{tool}")
        if tool in _MUTATING_SIDECAR_TOOLS
        else nullcontext()
    )
    with lease_ctx:
        # On macOS, TCC grants belong to the signed Decisions app. Prefer the
        # equivalent in-process implementation whenever it exists so rebuilding an
        # optional helper cannot silently invalidate Accessibility or Screen
        # Recording. Private Space operations still go to the Sidecar.
        if platform.system() == "Darwin":
            try:
                local_first = _run_in_decisions_process(tool, params)
                if local_first is not None:
                    logger.debug("desktop tool %s ran in Decisions", tool)
                    return _apply_secure_field_mask_to_result(tool, params, local_first)
            except Exception as local_exc:
                logger.info("in-process desktop tool %s unavailable, trying Sidecar: %s", tool, local_exc)

        url = f"{sidecar_base_url()}/tool/{tool}"
        try:
            resp = requests.post(url, json=params, timeout=timeout)
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, dict):
                raise RuntimeError(f"Sidecar returned non-object JSON for {tool!r}")
            return _apply_secure_field_mask_to_result(tool, params, data)
        except Exception as exc:
            local = _run_in_decisions_process(tool, params)
            if local is not None:
                logger.info("desktop tool %s ran in Decisions (sidecar: %s)", tool, exc)
                return _apply_secure_field_mask_to_result(tool, params, local)
            if isinstance(exc, requests.ConnectionError):
                raise RuntimeError(
                    "Sidecar not running. Start the sidecar (bundled with the app) or check "
                    f"{sidecar_base_url()}/health."
                ) from exc
            if isinstance(exc, requests.HTTPError):
                body = ""
                try:
                    body = (exc.response.text or "")[:500]
                except Exception:
                    pass
                raise RuntimeError(f"Sidecar HTTP error ({tool}): {exc} {body}") from exc
            if isinstance(exc, RuntimeError):
                raise
            raise RuntimeError(f"Sidecar call failed ({tool}): {exc}") from exc


def _run_in_decisions_process(tool: str, params: dict) -> dict[str, Any] | None:
    from distr.core.agent.tools.input.desktop_local import LOCAL_DESKTOP_TOOLS, run_local_desktop_tool

    if tool not in LOCAL_DESKTOP_TOOLS:
        return None
    return run_local_desktop_tool(tool, params)
