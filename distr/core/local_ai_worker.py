"""Resident Apple Silicon Unified-Memory Local AI Worker (WS-7.2).

Consolidates local Kokoro-82M ONNX TTS synthesis and 384-dim dense embeddings
into one persistent background worker communicating over a 4-byte length-prefixed
Unix domain socket (`~/.decisions/cache/local_ai_worker.sock`).

Eliminates cold model loads and duplicate ONNX/PyTorch runtimes across processes,
dropping local Kokoro first-chunk synthesis to ~45-90 ms and query embeddings to ~4-10 ms.
"""

from __future__ import annotations

import base64
import json
import logging
import os
from pathlib import Path
import platform
import socket
import struct
import subprocess
import sys
import threading
import time
from typing import Any, Sequence

import numpy as np

logger = logging.getLogger(__name__)

MAX_WORKER_FRAME_BYTES = 32 * 1024 * 1024


def default_local_ai_socket_path() -> str:
    env_sock = os.environ.get("DECISIONS_LOCAL_AI_SOCKET", "").strip()
    if env_sock:
        return os.path.expanduser(env_sock)
    if platform.system() == "Windows":
        return ""
    return os.path.expanduser("~/.decisions/cache/local_ai_worker.sock")


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray(n)
    view = memoryview(buf)
    pos = 0
    while pos < n:
        chunk = sock.recv(n - pos)
        if not chunk:
            raise EOFError("Local AI worker socket closed")
        end = pos + len(chunk)
        view[pos:end] = chunk
        pos = end
    return bytes(buf)


def _send_framed(sock: socket.socket, obj: dict[str, Any]) -> None:
    raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
    sock.sendall(struct.pack(">I", len(raw)) + raw)


def _recv_framed(sock: socket.socket) -> dict[str, Any]:
    (length,) = struct.unpack(">I", _recv_exact(sock, 4))
    if length <= 0 or length > MAX_WORKER_FRAME_BYTES:
        raise OSError(f"Invalid worker frame length: {length}")
    body = _recv_exact(sock, length)
    return json.loads(body.decode("utf-8"))


class _ResidentModelHub:
    """Holds warm Kokoro TTS and embedding models inside the single resident worker process."""

    def __init__(self) -> None:
        self._started_at = time.monotonic()
        self._lock = threading.Lock()
        self._kokoro = None
        self._kokoro_paths: tuple[str, str] | None = None
        self._embed_model = None
        self._embed_name: str = ""
        self._mlx_available = self._probe_mlx()

    @staticmethod
    def _probe_mlx() -> bool:
        try:
            import mlx  # noqa: F401

            return True
        except Exception:
            return False

    def health(self) -> dict[str, Any]:
        return {
            "ok": True,
            "pid": os.getpid(),
            "uptime_s": round(time.monotonic() - self._started_at, 2),
            "mlx_available": self._mlx_available,
            "kokoro_loaded": self._kokoro is not None,
            "embed_loaded": self._embed_model is not None,
            "embed_model": self._embed_name,
        }

    def synthesize_tts(
        self,
        *,
        text: str,
        model_path: str,
        voices_path: str,
        voice: str = "af_heart",
        speed: float = 1.0,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        if not text.strip():
            return {"ok": True, "sample_rate": 24000, "pcm16_b64": "", "synth_ms": 0.0}
        with self._lock:
            if self._kokoro is None or self._kokoro_paths != (model_path, voices_path):
                from kokoro_onnx import Kokoro

                self._kokoro = Kokoro(model_path, voices_path)
                self._kokoro_paths = (model_path, voices_path)
            samples, sample_rate = self._kokoro.create(text, voice=voice, speed=float(speed))
        pcm16 = np.clip(np.asarray(samples, dtype=np.float32) * 32767.0, -32768.0, 32767.0).astype(np.int16)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return {
            "ok": True,
            "sample_rate": int(sample_rate),
            "num_samples": int(pcm16.size),
            "pcm16_b64": base64.b64encode(pcm16.tobytes()).decode("ascii"),
            "synth_ms": elapsed_ms,
        }

    def _unload_embed_model(self) -> None:
        with self._lock:
            self._embed_model = None
            self._embed_name = None

    def embed_texts(
        self,
        *,
        texts: Sequence[str],
        model_name: str = "all-MiniLM-L6-v2",
        normalize: bool = True,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        items = [str(t or "") for t in texts]
        if not items:
            return {"ok": True, "vectors": [], "dim": 0, "embed_ms": 0.0}
        with self._lock:
            if self._embed_model is None or self._embed_name != model_name:
                os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
                from sentence_transformers import SentenceTransformer

                self._embed_model = SentenceTransformer(model_name)
                self._embed_name = model_name
                try:
                    from distr.core.ml_lifecycle import get_idle_model_reaper

                    get_idle_model_reaper().register(
                        f"local_ai_worker_embed:{id(self)}",
                        self._unload_embed_model,
                    )
                except Exception:
                    pass
            else:
                try:
                    from distr.core.ml_lifecycle import get_idle_model_reaper

                    get_idle_model_reaper().touch(f"local_ai_worker_embed:{id(self)}")
                except Exception:
                    pass
            vecs = self._embed_model.encode(items, convert_to_numpy=True, show_progress_bar=False)
        arr = np.asarray(vecs, dtype=np.float32)
        if arr.ndim == 1:
            arr = arr.reshape(1, -1)
        if normalize and arr.size > 0:
            norms = np.linalg.norm(arr, axis=1, keepdims=True)
            norms = np.where(norms > 1e-12, norms, 1.0)
            arr = arr / norms
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return {
            "ok": True,
            "dim": int(arr.shape[1]),
            "vectors": arr.tolist(),
            "embed_ms": elapsed_ms,
        }


def serve_local_ai_worker(sock_path: str) -> None:
    """Run the persistent Unix domain socket Local AI Worker server loop."""
    Path(sock_path).parent.mkdir(parents=True, exist_ok=True)
    if os.path.exists(sock_path):
        try:
            os.unlink(sock_path)
        except OSError:
            pass

    hub = _ResidentModelHub()
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(sock_path)
    os.chmod(sock_path, 0o600)
    srv.listen(16)
    stop_event = threading.Event()

    def _handle_client(conn: socket.socket) -> None:
        with conn:
            while not stop_event.is_set():
                try:
                    req = _recv_framed(conn)
                except (EOFError, OSError):
                    break
                op = str(req.get("op") or "health")
                try:
                    if op == "health":
                        resp = hub.health()
                    elif op == "tts":
                        resp = hub.synthesize_tts(
                            text=str(req.get("text") or ""),
                            model_path=str(req.get("model_path") or ""),
                            voices_path=str(req.get("voices_path") or ""),
                            voice=str(req.get("voice") or "af_heart"),
                            speed=float(req.get("speed") or 1.0),
                        )
                    elif op == "embed":
                        resp = hub.embed_texts(
                            texts=list(req.get("texts") or ()),
                            model_name=str(req.get("model_name") or "all-MiniLM-L6-v2"),
                            normalize=bool(req.get("normalize", True)),
                        )
                    elif op == "quit":
                        _send_framed(conn, {"ok": True})
                        stop_event.set()
                        try:
                            srv.close()
                        except OSError:
                            pass
                        break
                    else:
                        resp = {"ok": False, "error": f"unknown_op:{op}"}
                except Exception as exc:
                    resp = {"ok": False, "error": str(exc)}
                try:
                    _send_framed(conn, resp)
                except OSError:
                    break

    try:
        while not stop_event.is_set():
            try:
                conn, _ = srv.accept()
            except OSError:
                break
            threading.Thread(target=_handle_client, args=(conn,), daemon=True).start()
    finally:
        try:
            srv.close()
        except OSError:
            pass
        try:
            if os.path.exists(sock_path):
                os.unlink(sock_path)
        except OSError:
            pass


class LocalAIWorkerClient:
    """Thread-safe persistent UDS client for the resident Apple Silicon local AI worker."""

    def __init__(self, *, sock_path: str | None = None) -> None:
        self.sock_path = sock_path or default_local_ai_socket_path()
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._proc: subprocess.Popen[bytes] | None = None

    def start(self, *, timeout_s: float = 4.0) -> dict[str, Any]:
        if os.path.exists(self.sock_path):
            try:
                return self.health(timeout_s=0.5)
            except Exception:
                pass
        env = dict(os.environ)
        repo_root = str(Path(__file__).resolve().parents[2])
        env["PYTHONPATH"] = repo_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        self._proc = subprocess.Popen(
            [sys.executable, "-m", "distr.core.local_ai_worker", "--socket", self.sock_path],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + max(0.5, float(timeout_s))
        while time.monotonic() < deadline:
            if os.path.exists(self.sock_path):
                try:
                    return self.health(timeout_s=0.5)
                except Exception:
                    pass
            time.sleep(0.02)
        raise RuntimeError(f"Local AI worker did not start on {self.sock_path}")

    def _roundtrip(self, payload: dict[str, Any], *, timeout_s: float = 15.0) -> dict[str, Any]:
        with self._lock:
            for _ in range(2):
                try:
                    if self._sock is None:
                        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                        s.settimeout(max(0.1, float(timeout_s)))
                        s.connect(self.sock_path)
                        self._sock = s
                    else:
                        self._sock.settimeout(max(0.1, float(timeout_s)))
                    _send_framed(self._sock, payload)
                    return _recv_framed(self._sock)
                except (OSError, EOFError):
                    if self._sock is not None:
                        try:
                            self._sock.close()
                        except OSError:
                            pass
                        self._sock = None
            raise OSError(f"Failed to communicate with local AI worker at {self.sock_path}")

    def health(self, *, timeout_s: float = 2.0) -> dict[str, Any]:
        return self._roundtrip({"op": "health"}, timeout_s=timeout_s)

    def embed(
        self,
        texts: Sequence[str],
        *,
        model_name: str = "all-MiniLM-L6-v2",
        timeout_s: float = 20.0,
    ) -> np.ndarray:
        resp = self._roundtrip(
            {"op": "embed", "texts": list(texts), "model_name": model_name, "normalize": True},
            timeout_s=timeout_s,
        )
        if not resp.get("ok"):
            raise RuntimeError(str(resp.get("error") or "embed_failed"))
        return np.asarray(resp.get("vectors") or [], dtype=np.float32)

    def synthesize_tts(
        self,
        text: str,
        *,
        model_path: str,
        voices_path: str,
        voice: str = "af_heart",
        speed: float = 1.0,
        timeout_s: float = 15.0,
    ) -> tuple[bytes, int, float]:
        resp = self._roundtrip(
            {
                "op": "tts",
                "text": text,
                "model_path": model_path,
                "voices_path": voices_path,
                "voice": voice,
                "speed": speed,
            },
            timeout_s=timeout_s,
        )
        if not resp.get("ok"):
            raise RuntimeError(str(resp.get("error") or "tts_failed"))
        pcm = base64.b64decode(resp.get("pcm16_b64") or "")
        return pcm, int(resp.get("sample_rate") or 24000), float(resp.get("synth_ms") or 0.0)

    def stop(self) -> None:
        try:
            self._roundtrip({"op": "quit"}, timeout_s=0.4)
        except Exception:
            pass
        with self._lock:
            if self._sock is not None:
                try:
                    self._sock.close()
                except OSError:
                    pass
                self._sock = None
        if self._proc is not None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait(timeout=1.0)
            self._proc = None
        try:
            if os.path.exists(self.sock_path):
                os.unlink(self.sock_path)
        except OSError:
            pass


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="DecisionsAI Resident Local AI Worker")
    parser.add_argument("--socket", default=default_local_ai_socket_path())
    args = parser.parse_args()
    serve_local_ai_worker(args.socket)
