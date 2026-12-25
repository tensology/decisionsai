"""Optional native Swift/AppKit + Metal 120 Hz Oracle shell bridge (Phase 5).

Allows DecisionsAI to drive the lightweight native macOS Metal orb (`<100 ms` boot,
`~15 MB` RAM) over a persistent Unix domain socket without requiring PySide6 repaint timers.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import platform
import socket
import subprocess
import threading
import time
from typing import Any, Mapping

_REPO_ROOT = Path(__file__).resolve().parents[3]
_DEFAULT_BIN = _REPO_ROOT / "native" / "oracle_shell" / "dist" / "decisionsai-oracle-shell"
NATIVE_ORACLE_FLAG_PATH = Path.home() / ".decisions" / "cache" / "native_oracle.enabled"

_HOOK_TO_ORACLE_STATE: dict[str, tuple[str, float, str]] = {
    "idle": ("idle", 0.12, ""),
    "hands_free_listening": ("listening", 0.45, "Listening"),
    "ptt_active": ("listening", 0.72, "Listening..."),
    "dictation": ("listening", 0.65, "Dictating..."),
    "ticket_dictation": ("listening", 0.65, "Ticket Dictation..."),
    "recording_action": ("listening", 0.60, "Recording..."),
    "thinking": ("thinking", 0.50, "Thinking..."),
    "running_action": ("thinking", 0.58, "Running action..."),
    "running_step_runner": ("thinking", 0.58, "Running workflow..."),
    "tts_response": ("speaking", 0.68, ""),
    "talking": ("speaking", 0.68, ""),
    "needs_attention": ("error", 0.75, "Needs attention"),
    "snippet_copied": ("idle", 0.30, "Copied"),
    "file_drop_success": ("idle", 0.30, "File attached"),
}


def map_event_hook_to_oracle_state(hook: str) -> tuple[str, float, str]:
    """Map an `EventHookDispatcher` hook name to `(metal_state, audio_level, caption)`."""
    return _HOOK_TO_ORACLE_STATE.get(str(hook or "idle").strip().lower(), ("idle", 0.12, ""))


def native_oracle_binary_path() -> Path:
    env_bin = os.environ.get("DECISIONS_NATIVE_ORACLE_BIN", "").strip()
    if env_bin:
        return Path(os.path.expanduser(env_bin))
    return _DEFAULT_BIN


def is_native_oracle_enabled(settings: Mapping[str, Any] | None = None) -> bool:
    if platform.system() != "Darwin" or not native_oracle_binary_path().is_file():
        return False
    env_val = os.environ.get("DECISIONS_NATIVE_ORACLE", "").strip().lower()
    if env_val in {"0", "false", "no", "off"}:
        return False
    if env_val in {"1", "true", "yes", "on"}:
        return True
    if isinstance(settings, Mapping) and settings.get("native_metal_oracle") is True:
        return True
    return NATIVE_ORACLE_FLAG_PATH.is_file()


def set_native_oracle_enabled(enabled: bool) -> bool:
    """Persist the local 120 Hz Metal Oracle opt-in flag without mutating the Settings SQLite schema."""
    if enabled:
        NATIVE_ORACLE_FLAG_PATH.parent.mkdir(parents=True, exist_ok=True)
        NATIVE_ORACLE_FLAG_PATH.write_text("1\n", encoding="utf-8")
        return True
    try:
        if NATIVE_ORACLE_FLAG_PATH.exists():
            NATIVE_ORACLE_FLAG_PATH.unlink()
    except OSError:
        pass
    return False


class NativeOracleShell:
    """Lifecycle and Unix-socket controller for the Swift/Metal Oracle shell."""

    def __init__(self, *, sock_path: str | None = None, headless_rpc: bool = False) -> None:
        self.sock_path = sock_path or os.path.expanduser("~/.decisions/cache/oracle_shell.sock")
        self.headless_rpc = bool(headless_rpc)
        self._proc: subprocess.Popen[bytes] | None = None

    def start(self, *, state: str = "idle", caption: str = "", timeout_s: float = 2.0) -> dict[str, Any]:
        binary = native_oracle_binary_path()
        if not binary.is_file():
            raise FileNotFoundError(f"Native Oracle shell binary not built at {binary}")
        cmd = [str(binary), "--socket", self.sock_path, "--state", state]
        if caption:
            cmd.extend(["--caption", caption])
        if self.headless_rpc:
            cmd.append("--headless-rpc")
        self._proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        deadline = time.monotonic() + max(0.2, float(timeout_s))
        while time.monotonic() < deadline:
            if os.path.exists(self.sock_path):
                try:
                    return self.ping(timeout_s=0.4)
                except OSError:
                    pass
            time.sleep(0.01)
        raise RuntimeError(f"Native Oracle shell did not bind {self.sock_path} within {timeout_s}s")

    def _send(self, payload: dict[str, Any], *, timeout_s: float = 1.0) -> dict[str, Any]:
        raw = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(max(0.05, float(timeout_s)))
            s.connect(self.sock_path)
            s.sendall(raw)
            buf = bytearray()
            while not buf.endswith(b"\n"):
                chunk = s.recv(4096)
                if not chunk:
                    break
                buf.extend(chunk)
        return json.loads(buf.decode("utf-8").strip())

    def ping(self, *, timeout_s: float = 1.0) -> dict[str, Any]:
        return self._send({"op": "ping"}, timeout_s=timeout_s)

    def set_state(
        self,
        state: str,
        *,
        level: float | None = None,
        caption: str | None = None,
        timeout_s: float = 1.0,
    ) -> dict[str, Any]:
        cmd: dict[str, Any] = {"op": "state", "state": state}
        if level is not None:
            cmd["level"] = float(level)
        if caption is not None:
            cmd["caption"] = str(caption)
        return self._send(cmd, timeout_s=timeout_s)

    def sync_hook(self, hook: str, *, async_dispatch: bool = True) -> dict[str, Any] | None:
        """Sync an `EventHookDispatcher` hook name to the Metal Oracle shell."""
        state, level, caption = map_event_hook_to_oracle_state(hook)
        if not async_dispatch:
            return self.set_state(state, level=level, caption=caption, timeout_s=0.5)

        def _fire() -> None:
            try:
                self.set_state(state, level=level, caption=caption, timeout_s=0.4)
            except Exception:
                pass

        threading.Thread(target=_fire, daemon=True).start()
        return None

    def stop(self) -> None:
        if self._proc is not None:
            try:
                self._send({"op": "quit"}, timeout_s=0.3)
            except Exception:
                pass
            self._proc.terminate()
            try:
                self._proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait(timeout=1.0)
            self._proc = None
        try:
            if os.path.exists(self.sock_path):
                os.unlink(self.sock_path)
        except OSError:
            pass
