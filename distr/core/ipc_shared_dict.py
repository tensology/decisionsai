"""Zero-process cross-process shared dictionary for DecisionsAI IPC.

Replaces ``multiprocessing.Manager().dict()`` for low-frequency cross-process
state (``screen_info_cache`` and ``confirmation_results_dict``) without
spawning extra Python interpreter processes on macOS ``spawn`` startup.

Semantics:
- Picklable across ``multiprocessing`` ``spawn`` boundaries (only stores path).
- Atomic cross-process reads/writes via temporary file + ``os.replace`` and
  advisory file locking (``fcntl.flock`` on POSIX).
- Fast stat-cached reads: repeated lookups with no intervening writes avoid
  re-reading or re-parsing the backing file.
- Exposes ``shutdown()`` / ``close()`` so lifecycle teardown can clean up the
  backing file without requiring a Manager server process.
"""

from __future__ import annotations

from collections.abc import Iterator, MutableMapping
import json
import os
import pickle
import tempfile
import threading
import uuid
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]


class SharedFileDict(MutableMapping[Any, Any]):
    """Cross-process dict backed by an atomic file with stat-based read caching."""

    def __init__(self, path: str | None = None, *, name: str = "shared") -> None:
        if path is None:
            run_dir = os.path.expanduser("~/.decisions/run")
            try:
                os.makedirs(run_dir, exist_ok=True)
                base_dir = run_dir
            except OSError:
                base_dir = tempfile.gettempdir()
            token = f"{name}_{os.getpid()}_{uuid.uuid4().hex[:8]}"
            path = os.path.join(base_dir, f"ipc_{token}.state")
        self._path = str(path)
        self._lock_path = f"{self._path}.lock"
        self._local_lock = threading.RLock()
        self._cache_sig: tuple[int, int] | None = None
        self._cache_data: dict[Any, Any] = {}
        self._closed = False

    def __getstate__(self) -> dict[str, Any]:
        return {"_path": self._path, "_lock_path": self._lock_path}

    def __setstate__(self, state: dict[str, Any]) -> None:
        self._path = state["_path"]
        self._lock_path = state["_lock_path"]
        self._local_lock = threading.RLock()
        self._cache_sig = None
        self._cache_data = {}
        self._closed = False

    def _acquire_file_lock(self):
        if fcntl is None:
            return None
        os.makedirs(os.path.dirname(self._lock_path) or ".", exist_ok=True)
        fh = open(self._lock_path, "a+b")
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        return fh

    @staticmethod
    def _release_file_lock(fh) -> None:
        if fh is None:
            return
        try:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            try:
                fh.close()
            except OSError:
                pass

    def _read_data_unlocked(self) -> dict[Any, Any]:
        try:
            st = os.stat(self._path)
        except FileNotFoundError:
            self._cache_sig = None
            self._cache_data = {}
            return {}
        sig = (st.st_mtime_ns, st.st_size)
        if self._cache_sig == sig:
            return dict(self._cache_data)
        try:
            with open(self._path, "rb") as fh:
                raw = fh.read()
        except FileNotFoundError:
            self._cache_sig = None
            self._cache_data = {}
            return {}
        if not raw:
            data: dict[Any, Any] = {}
        elif raw[:1] == b"J":
            data = json.loads(raw[1:].decode("utf-8"))
        elif raw[:1] == b"P":
            data = pickle.loads(raw[1:])
        else:
            data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            data = {}
        self._cache_sig = sig
        self._cache_data = data
        return dict(data)

    def _write_data_unlocked(self, data: dict[Any, Any]) -> None:
        os.makedirs(os.path.dirname(self._path) or ".", exist_ok=True)
        try:
            payload = b"J" + json.dumps(data, separators=(",", ":")).encode("utf-8")
        except (TypeError, ValueError):
            payload = b"P" + pickle.dumps(data, protocol=pickle.HIGHEST_PROTOCOL)
        tmp_path = f"{self._path}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp_path, "wb") as fh:
            fh.write(payload)
        os.replace(tmp_path, self._path)
        try:
            st = os.stat(self._path)
            self._cache_sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            self._cache_sig = None
        self._cache_data = dict(data)

    def __getitem__(self, key: Any) -> Any:
        with self._local_lock:
            return self._read_data_unlocked()[key]

    def __setitem__(self, key: Any, value: Any) -> None:
        with self._local_lock:
            lock_fh = self._acquire_file_lock()
            try:
                data = self._read_data_unlocked()
                data[key] = value
                self._write_data_unlocked(data)
            finally:
                self._release_file_lock(lock_fh)

    def __delitem__(self, key: Any) -> None:
        with self._local_lock:
            lock_fh = self._acquire_file_lock()
            try:
                data = self._read_data_unlocked()
                del data[key]
                self._write_data_unlocked(data)
            finally:
                self._release_file_lock(lock_fh)

    def __iter__(self) -> Iterator[Any]:
        with self._local_lock:
            return iter(self._read_data_unlocked())

    def __len__(self) -> int:
        with self._local_lock:
            return len(self._read_data_unlocked())

    def __contains__(self, key: object) -> bool:
        with self._local_lock:
            return key in self._read_data_unlocked()

    def get(self, key: Any, default: Any = None) -> Any:
        with self._local_lock:
            return self._read_data_unlocked().get(key, default)

    def pop(self, key: Any, *args: Any) -> Any:
        with self._local_lock:
            lock_fh = self._acquire_file_lock()
            try:
                data = self._read_data_unlocked()
                if key in data:
                    val = data.pop(key)
                    self._write_data_unlocked(data)
                    return val
                if args:
                    return args[0]
                raise KeyError(key)
            finally:
                self._release_file_lock(lock_fh)

    def clear(self) -> None:
        with self._local_lock:
            lock_fh = self._acquire_file_lock()
            try:
                self._write_data_unlocked({})
            finally:
                self._release_file_lock(lock_fh)

    def copy(self) -> dict[Any, Any]:
        with self._local_lock:
            return self._read_data_unlocked()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for p in (self._path, self._lock_path):
            try:
                os.unlink(p)
            except OSError:
                pass

    def shutdown(self) -> None:
        """Manager-compatible teardown alias."""
        self.close()
