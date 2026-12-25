"""Warm Worktree Pool (Stage F3 - Performance Axis).

Keeps clean, detached git worktrees pre-warmed per active project so sandboxed
work-item runs check out in milliseconds instead of cold-creating worktrees on
every ticket. Releases or discards dirty worktrees cleanly without ever touching
the live repository working tree.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any


class WarmWorktreePool:
    """Thread-safe pool of pre-warmed detached git worktrees for a repository."""

    def __init__(self, repo_root: str | Path, *, pool_size: int = 2, base_dir: str | Path | None = None) -> None:
        self.repo_root = Path(repo_root).expanduser().resolve()
        self.pool_size = max(1, int(pool_size))
        self.base_dir = (
            Path(base_dir).expanduser().resolve()
            if base_dir
            else Path(tempfile.mkdtemp(prefix="decisions-wt-pool-"))
        )
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._ready: list[Path] = []
        self._checked_out: set[Path] = set()
        self._seq = 0

    def _create_worktree(self) -> Path:
        self._seq += 1
        wt_path = self.base_dir / f"wt-{self._seq}-{int(time.time() * 1000)}"
        subprocess.run(
            ["git", "-C", str(self.repo_root), "worktree", "add", "--detach", str(wt_path), "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        )
        return wt_path

    def _remove_worktree(self, wt_path: Path) -> None:
        subprocess.run(
            ["git", "-C", str(self.repo_root), "worktree", "remove", "--force", str(wt_path)],
            check=False,
            capture_output=True,
            text=True,
        )
        if wt_path.exists():
            shutil.rmtree(wt_path, ignore_errors=True)

    def warm(self) -> int:
        """Ensure up to pool_size clean worktrees are pre-warmed and ready."""
        with self._lock:
            created = 0
            while len(self._ready) < self.pool_size:
                self._ready.append(self._create_worktree())
                created += 1
            return created

    def acquire(self) -> dict[str, Any]:
        """Acquire a pre-warmed worktree (or create one on demand) and return checkout latency."""
        t0 = time.perf_counter()
        with self._lock:
            hit = bool(self._ready)
            wt_path = self._ready.pop(0) if hit else self._create_worktree()
            self._checked_out.add(wt_path)
        # Ensure it points at current HEAD cleanly
        subprocess.run(
            ["git", "-C", str(wt_path), "reset", "--hard", "HEAD"],
            check=False,
            capture_output=True,
            text=True,
        )
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return {"path": wt_path, "pool_hit": hit, "acquire_ms": elapsed_ms}

    def release(self, wt_path: str | Path, *, reuse: bool = False) -> None:
        """Return a clean worktree to the pool or destroy it if dirty/not reusable."""
        target = Path(wt_path).expanduser().resolve()
        with self._lock:
            self._checked_out.discard(target)
            if reuse and len(self._ready) < self.pool_size and target.exists():
                subprocess.run(["git", "-C", str(target), "reset", "--hard", "HEAD"], check=False, capture_output=True)
                subprocess.run(["git", "-C", str(target), "clean", "-fd"], check=False, capture_output=True)
                self._ready.append(target)
                return
        self._remove_worktree(target)

    def shutdown(self) -> None:
        """Remove all pooled and checked-out worktrees cleanly."""
        with self._lock:
            all_paths = list(self._ready) + list(self._checked_out)
            self._ready.clear()
            self._checked_out.clear()
        for path in all_paths:
            self._remove_worktree(path)
        shutil.rmtree(self.base_dir, ignore_errors=True)
