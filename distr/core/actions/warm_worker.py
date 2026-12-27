"""Warm standby subprocess pool for recorder_worker.py and player_worker.py.

Pre-spawns idle Python worker processes (which import pynput once and block on
their first stdin init JSON line) so start_recording / play_action launches in
<30ms instead of paying a 400-800ms cold Python + pynput startup penalty.

Cleans up all standby processes automatically at interpreter exit.
"""

from __future__ import annotations

import atexit
import io
import logging
import subprocess
import sys
import threading

logger = logging.getLogger(__name__)


def _drain_stderr(pipe, label: str) -> None:
    try:
        for raw in iter(pipe.readline, b""):
            line = raw.decode("utf-8", errors="replace").rstrip()
            if line:
                logger.debug("[%s stderr] %s", label, line)
    except Exception:
        pass
    finally:
        try:
            pipe.close()
        except Exception:
            pass


def spawn_worker_process(script_path: str, label: str = "action_worker") -> subprocess.Popen:
    """Spawn a worker subprocess with UTF-8 line-buffered stdin and a drained stderr thread."""
    proc = subprocess.Popen(
        [sys.executable, script_path],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=False,
        bufsize=0,
    )
    if proc.stderr is not None:
        threading.Thread(target=_drain_stderr, args=(proc.stderr, label), daemon=True).start()
    proc.stdin = io.TextIOWrapper(proc.stdin, encoding="utf-8", line_buffering=True)
    return proc


class WarmWorkerPool:
    """Thread-safe 1-deep standby pool keyed by worker script path."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._standby: dict[str, subprocess.Popen] = {}
        self._closed = False
        atexit.register(self.shutdown)

    def prewarm(self, script_path: str, label: str = "action_worker") -> None:
        """Spawn a standby worker in the background if one is not already ready."""
        def _spawn():
            with self._lock:
                if self._closed:
                    return
                existing = self._standby.get(script_path)
                if existing is not None and existing.poll() is None:
                    return
            try:
                proc = spawn_worker_process(script_path, label=label)
            except Exception as exc:
                logger.debug("WarmWorkerPool prewarm failed for %s: %s", label, exc)
                return
            with self._lock:
                if self._closed or (script_path in self._standby and self._standby[script_path].poll() is None):
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    return
                self._standby[script_path] = proc

        threading.Thread(target=_spawn, daemon=True).start()

    def acquire(self, script_path: str, label: str = "action_worker", *, replenish: bool = False) -> subprocess.Popen:
        """Return a ready warm standby worker if alive, else spawn a fresh one."""
        proc = None
        with self._lock:
            candidate = self._standby.pop(script_path, None)
            if candidate is not None and candidate.poll() is None:
                proc = candidate
        if proc is None:
            proc = spawn_worker_process(script_path, label=label)
        if replenish and not self._closed:
            self.prewarm(script_path, label=label)
        return proc

    def shutdown(self) -> None:
        """Terminate all standby worker processes cleanly."""
        with self._lock:
            self._closed = True
            procs = list(self._standby.values())
            self._standby.clear()
        for proc in procs:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
            except Exception:
                pass


warm_worker_pool = WarmWorkerPool()
