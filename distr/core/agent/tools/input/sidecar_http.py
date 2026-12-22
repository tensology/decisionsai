from __future__ import annotations

"""
Local sidecar RPC & HTTP client (R23 + Phase 3 / WS-5 Reflexes).

Python tools talk to the Go sidecar over a persistent Unix Domain Socket
(``~/.decisions/cache/sidecar.sock`` or ``DECISIONSAI_SIDECAR_SOCKET``) using
4-byte big-endian length-prefixed JSON frames, falling back seamlessly to a
pooled HTTP session on ``127.0.0.1:DECISIONSAI_SIDECAR_HTTP_PORT`` (default 11435).
Also provides zero-copy POSIX ``mmap`` shared-memory RGBA frame loading.
"""

# Must stay aligned with ``sidecarWireVersion`` in ``DecisionsAI/sidecar/main.go`` and the relay
# ``SIDECAR_WIRE_VERSION_MAX_SUPPORTED`` in ``decisions.tensology.com/backend/app/main.py``.
SIDECAR_WIRE_VERSION = 1

import itertools
import json
import logging
import mmap
import os
import platform
import socket
import struct
import threading
from typing import Any, Mapping

import requests
from requests.adapters import HTTPAdapter

logger = logging.getLogger(__name__)

SHM_FRAME_MAGIC = b"DCFR"
SHM_FRAME_VERSION = 1
SHM_FRAME_HEADER_SIZE = 64
MAX_UDS_FRAME_BYTES = 32 * 1024 * 1024

_ORIG_REQUESTS_GET = requests.get
_ORIG_REQUESTS_POST = requests.post


def sidecar_http_port() -> int:
    return int(os.environ.get("DECISIONSAI_SIDECAR_HTTP_PORT", "11435"))


def sidecar_base_url() -> str:
    return f"http://127.0.0.1:{sidecar_http_port()}"


def sidecar_socket_path() -> str:
    env_sock = os.environ.get("DECISIONSAI_SIDECAR_SOCKET", "").strip()
    if env_sock:
        return os.path.expanduser(env_sock)
    if platform.system() == "Windows":
        return ""
    return os.path.expanduser("~/.decisions/cache/sidecar.sock")


def _uds_enabled() -> bool:
    if platform.system() == "Windows":
        return False
    flag = os.environ.get("DECISIONSAI_SIDECAR_DISABLE_UDS", "").strip().lower()
    return flag not in {"1", "true", "yes", "on"}


class SidecarRemoteToolError(RuntimeError):
    """Raised when the live sidecar returns ``ok=False`` over Unix socket RPC."""


class SidecarUnixClient:
    """Thread-safe persistent Unix Domain Socket length-prefixed JSON RPC client."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._sock_path: str = ""
        self._seq = itertools.count(1)

    def close(self) -> None:
        with self._lock:
            self._close_locked()

    def _close_locked(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
            self._sock_path = ""

    def _ensure_connected_locked(self, sock_path: str, timeout: float) -> socket.socket:
        if self._sock is not None and self._sock_path != sock_path:
            self._close_locked()
        if self._sock is None:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(max(0.05, float(timeout)))
            try:
                s.connect(sock_path)
            except Exception:
                try:
                    s.close()
                except OSError:
                    pass
                raise
            self._sock = s
            self._sock_path = sock_path
        else:
            self._sock.settimeout(max(0.05, float(timeout)))
        return self._sock

    @staticmethod
    def _recv_exact(sock: socket.socket, n: int) -> bytes:
        buf = bytearray(n)
        view = memoryview(buf)
        pos = 0
        while pos < n:
            chunk = sock.recv(n - pos)
            if not chunk:
                raise EOFError("Unix socket closed while reading frame")
            end = pos + len(chunk)
            view[pos:end] = chunk
            pos = end
        return bytes(buf)

    def _roundtrip_locked(self, sock_path: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        frame = struct.pack(">I", len(raw)) + raw

        last_err: Exception | None = None
        for _attempt in range(2):
            try:
                sock = self._ensure_connected_locked(sock_path, timeout)
                sock.sendall(frame)
                hdr = self._recv_exact(sock, 4)
                (resp_len,) = struct.unpack(">I", hdr)
                if resp_len <= 0 or resp_len > MAX_UDS_FRAME_BYTES:
                    raise OSError(f"Invalid UDS frame size: {resp_len}")
                body = self._recv_exact(sock, resp_len)
                decoded = json.loads(body.decode("utf-8"))
                if not isinstance(decoded, dict):
                    raise OSError("UDS sidecar response is not a JSON object")
                return decoded
            except (OSError, EOFError, ValueError) as exc:
                last_err = exc
                self._close_locked()
        assert last_err is not None
        raise last_err

    def request(
        self,
        op: str,
        *,
        tool: str = "",
        params: dict[str, Any] | None = None,
        timeout: float = 5.0,
        sock_path: str | None = None,
    ) -> dict[str, Any]:
        target_path = sock_path if sock_path is not None else sidecar_socket_path()
        if not target_path or not os.path.exists(target_path):
            raise FileNotFoundError(target_path or "sidecar unix socket path unset")
        req_id = f"py-{next(self._seq)}"
        req_obj: dict[str, Any] = {"op": op, "id": req_id}
        if tool:
            req_obj["tool"] = tool
        if params is not None:
            req_obj["params"] = params
        with self._lock:
            resp = self._roundtrip_locked(target_path, req_obj, timeout)
        if not resp.get("ok"):
            raise SidecarRemoteToolError(str(resp.get("error") or f"sidecar {op} failed"))
        result = resp.get("result")
        if not isinstance(result, dict):
            raise SidecarRemoteToolError(f"Sidecar returned non-object JSON for {tool or op!r}")
        return result

    def health(self, timeout: float = 2.0, *, sock_path: str | None = None) -> dict[str, Any] | None:
        try:
            data = self.request("health", timeout=timeout, sock_path=sock_path)
            if isinstance(data, dict) and data.get("ok"):
                return data
            return None
        except Exception:
            return None

    def call_tool(
        self,
        tool: str,
        params: dict[str, Any],
        *,
        timeout: float = 120.0,
        sock_path: str | None = None,
    ) -> dict[str, Any]:
        return self.request("tool", tool=tool, params=params, timeout=timeout, sock_path=sock_path)


_uds_client = SidecarUnixClient()
_http_session_lock = threading.Lock()
_http_session: requests.Session | None = None


def get_sidecar_uds_client() -> SidecarUnixClient:
    return _uds_client


def _get_http_session() -> requests.Session:
    global _http_session
    if _http_session is None:
        with _http_session_lock:
            if _http_session is None:
                sess = requests.Session()
                adapter = HTTPAdapter(pool_connections=4, pool_maxsize=16)
                sess.mount("http://", adapter)
                sess.mount("https://", adapter)
                _http_session = sess
    return _http_session


class _ShmReaderCache:
    """Thread-safe read-only mmap cache keyed by file path and current size."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, tuple[int, int, mmap.mmap]] = {}

    def close_all(self) -> None:
        with self._lock:
            for _path, (fd, _size, mm) in list(self._entries.items()):
                try:
                    mm.close()
                except Exception:
                    pass
                try:
                    os.close(fd)
                except OSError:
                    pass
            self._entries.clear()

    def read_rgba_image(self, shm_meta: Mapping[str, Any]):
        from PIL import Image

        path = str(shm_meta.get("path") or "").strip()
        if not path or not os.path.isfile(path):
            return None
        offset = int(shm_meta.get("offset") or 0)
        byte_len = int(shm_meta.get("byte_length") or 0)
        width = int(shm_meta.get("width") or 0)
        height = int(shm_meta.get("height") or 0)
        stride = int(shm_meta.get("stride") or (width * 4))
        expected_seq = int(shm_meta.get("seq") or 0)

        if (
            offset < SHM_FRAME_HEADER_SIZE
            or width <= 0
            or height <= 0
            or stride < width * 4
            or byte_len < height * stride
        ):
            return None

        with self._lock:
            st_size = os.path.getsize(path)
            if st_size < offset + byte_len:
                return None
            cached = self._entries.get(path)
            if cached is None or cached[1] != st_size:
                if cached is not None:
                    try:
                        cached[2].close()
                    except Exception:
                        pass
                    try:
                        os.close(cached[0])
                    except OSError:
                        pass
                fd = os.open(path, os.O_RDONLY)
                try:
                    mm = mmap.mmap(fd, st_size, access=mmap.ACCESS_READ)
                except Exception:
                    os.close(fd)
                    raise
                self._entries[path] = (fd, st_size, mm)
            else:
                mm = cached[2]

            magic, version, seq_before = struct.unpack_from("<4sIQ", mm, 0)
            if magic != SHM_FRAME_MAGIC or version != SHM_FRAME_VERSION:
                return None
            # Double-buffered ring holds 2 slots; if writer advanced by >=2 frames, slot wrapped.
            if expected_seq > 0 and seq_before > expected_seq + 1:
                return None
            raw_bytes = mm[offset : offset + byte_len]
            seq_after = struct.unpack_from("<Q", mm, 8)[0]
            if expected_seq > 0 and seq_after > expected_seq + 1:
                return None

        return Image.frombytes("RGBA", (width, height), raw_bytes, "raw", "RGBA", stride, 1)


_shm_reader_cache = _ShmReaderCache()


def read_shm_frame_as_pil(shm_meta: Mapping[str, Any] | None):
    """Load a double-buffered POSIX ``mmap`` RGBA frame directly into a PIL Image without PNG decode."""
    if not isinstance(shm_meta, Mapping):
        return None
    try:
        return _shm_reader_cache.read_rgba_image(shm_meta)
    except Exception as exc:
        logger.debug("shm_frame mmap load failed: %s", exc)
        return None


def close_shm_reader_cache() -> None:
    _shm_reader_cache.close_all()


def sidecar_health(timeout: float = 2.0) -> dict[str, Any] | None:
    """
    Probe sidecar health via persistent Unix socket first, falling back to ``GET /health``.
    Returns the decoded JSON body when ``ok`` is truthy, else ``None``.
    """
    # Honor unit tests that monkeypatch ``requests.get`` directly.
    http_get_patched = requests.get is not _ORIG_REQUESTS_GET
    if not http_get_patched and _uds_enabled():
        uds_data = _uds_client.health(timeout=timeout)
        if uds_data is not None:
            return uds_data

    try:
        getter = requests.get if http_get_patched else _get_http_session().get
        r = getter(f"{sidecar_base_url()}/health", timeout=timeout)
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
    # Fast path (Phase 3 / WS-5): Go sidecar or desktop_local already masked
    # params["secure_rects"] and params["ax_elements"] directly on raw RGBA pixels before encoding.
    if result.get("secure_masked_native") is True and not result.get("elements"):
        return result
    secure_rects = params.get("secure_rects")
    ax_elements = params.get("ax_elements") or result.get("elements")
    if not secure_rects and not ax_elements:
        return result
    img_key = next(
        (k for k in ("data", "image_base64", "image", "screenshot") if isinstance(result.get(k), str) and result.get(k)),
        None,
    )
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
    Execute a sidecar tool over persistent Unix socket RPC (or ``POST /tool/{tool}`` fallback).

    On macOS, supported window/screenshot/accessibility tools run in the Decisions
    process first so TCC grants attach to the app. Other tools use the Sidecar.
    Mutating input tools acquire ``desktop_acting_lease`` to prevent cursor collisions.
    """
    from contextlib import nullcontext
    from distr.core.safety.acting_lease import desktop_acting_lease

    params = params if params is not None else {}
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
        if platform.system() == "Darwin" and not params.get("_force_sidecar"):
            try:
                local_first = _run_in_decisions_process(tool, params)
                if local_first is not None:
                    logger.debug("desktop tool %s ran in Decisions", tool)
                    return _apply_secure_field_mask_to_result(tool, params, local_first)
            except Exception as local_exc:
                logger.info("in-process desktop tool %s unavailable, trying Sidecar: %s", tool, local_exc)

        # Honor unit tests that monkeypatch ``requests.post`` directly.
        http_post_patched = requests.post is not _ORIG_REQUESTS_POST
        if not http_post_patched and _uds_enabled():
            sock_path = sidecar_socket_path()
            if sock_path and os.path.exists(sock_path):
                try:
                    uds_res = _uds_client.call_tool(tool, params, timeout=timeout, sock_path=sock_path)
                    return _apply_secure_field_mask_to_result(tool, params, uds_res)
                except SidecarRemoteToolError as tool_exc:
                    local = _run_in_decisions_process(tool, params)
                    if local is not None:
                        logger.info("desktop tool %s ran in Decisions (sidecar UDS: %s)", tool, tool_exc)
                        return _apply_secure_field_mask_to_result(tool, params, local)
                    raise RuntimeError(f"Sidecar HTTP error ({tool}): {tool_exc}") from tool_exc
                except OSError as sock_exc:
                    logger.debug("Sidecar UDS unavailable (%s); falling back to HTTP", sock_exc)

        url = f"{sidecar_base_url()}/tool/{tool}"
        try:
            poster = requests.post if http_post_patched else _get_http_session().post
            resp = poster(url, json=params, timeout=timeout)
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
