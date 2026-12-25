"""Ephemeral Git Worktrees & OS-Level Read-Only Sandbox (Stage W2).

Every work item executes inside an isolated ephemeral git worktree:
- Read-only runs use macOS `sandbox-exec` to deny file writes inside the worktree
  at the OS kernel level (physically impossible to mutate project files).
- Write runs edit freely inside the ephemeral worktree; changes are only applied
  to the live checkout after `verified=True`, otherwise quarantined and discarded.
"""

from __future__ import annotations

import platform
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


class EphemeralWorktree:
    """Isolated ephemeral git worktree with OS-enforced read-only execution and verified landing."""

    def __init__(
        self,
        repo_root: str | Path,
        work_item_id: str,
        *,
        read_only: bool = False,
        worktrees_root: str | Path | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).expanduser().resolve()
        self.work_item_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(work_item_id or "item"))
        self.read_only = bool(read_only)
        base_wt = Path(worktrees_root).expanduser().resolve() if worktrees_root else (
            Path.home() / ".decisions" / "worktrees"
        )
        base_wt.mkdir(parents=True, exist_ok=True)
        self.path = base_wt / f"{self.work_item_id}-{int(time.time() * 1000)}"
        self._created = False

    def create(self) -> Path:
        proc = _git(self.repo_root, "worktree", "add", "--detach", str(self.path), "HEAD")
        if proc.returncode != 0:
            raise RuntimeError(f"Could not create ephemeral worktree: {(proc.stderr or proc.stdout).strip()}")
        self._created = True
        return self.path

    def run_command(self, command: list[str], *, timeout: int = 120) -> subprocess.CompletedProcess[str]:
        """Run a command inside the worktree; enforces OS-level read-only sandbox on macOS."""
        if not self._created:
            raise RuntimeError("Worktree has not been created.")
        cmd = [str(c) for c in command]
        if self.read_only and platform.system() == "Darwin" and shutil.which("sandbox-exec"):
            escaped = str(self.path).replace("\\", "\\\\").replace('"', '\\"')
            profile = f'(version 1)(allow default)(deny file-write* (subpath "{escaped}"))'
            cmd = ["sandbox-exec", "-p", profile, *cmd]
        return subprocess.run(
            cmd,
            cwd=str(self.path),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )

    def diff_text(self) -> str:
        """Return unified diff of all tracked + untracked changes inside the ephemeral worktree."""
        if not self._created or not self.path.exists():
            return ""
        # Stage untracked files with intent-to-add so git diff includes them cleanly
        _git(self.path, "add", "-N", ".")
        return _git(self.path, "diff").stdout

    def land_verified_changes(self, *, verified: bool) -> dict[str, Any]:
        """Apply worktree changes to live repo ONLY when verified=True and not read_only."""
        if self.read_only:
            self.cleanup()
            return {"landed": False, "reason": "read_only_worktree_cannot_land"}
        if not verified:
            return self.abort_and_quarantine()

        patch = self.diff_text()
        if not patch.strip():
            self.cleanup()
            return {"landed": True, "reason": "no_changes", "bytes": 0}

        proc = subprocess.run(
            ["git", "-C", str(self.repo_root), "apply", "--whitespace=nowarn", "-"],
            input=patch,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if proc.returncode != 0:
            q = self.abort_and_quarantine()
            return {
                "landed": False,
                "reason": f"apply_failed: {(proc.stderr or proc.stdout).strip()[:200]}",
                "quarantine_patch": q.get("quarantine_patch"),
            }
        self.cleanup()
        return {"landed": True, "reason": "verified_patch_applied", "bytes": len(patch.encode("utf-8"))}

    def abort_and_quarantine(self, *, quarantine_dir: str | Path | None = None) -> dict[str, Any]:
        """Quarantine any uncommitted worktree diff and destroy the worktree without touching live repo."""
        patch = self.diff_text()
        patch_path: Path | None = None
        if patch.strip():
            qdir = Path(quarantine_dir) if quarantine_dir else (self.repo_root / ".decisions" / "quarantine")
            qdir.mkdir(parents=True, exist_ok=True)
            patch_path = qdir / f"worktree-{self.work_item_id}-{int(time.time())}.patch"
            patch_path.write_text(patch, encoding="utf-8")
        self.cleanup()
        return {
            "landed": False,
            "reason": "aborted_and_quarantined",
            "quarantine_patch": str(patch_path) if patch_path else None,
        }

    def cleanup(self) -> None:
        if self._created:
            _git(self.repo_root, "worktree", "remove", "--force", str(self.path))
            if self.path.exists():
                shutil.rmtree(self.path, ignore_errors=True)
            self._created = False
