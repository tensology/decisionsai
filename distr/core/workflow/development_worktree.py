"""Resolve and hot-pool Development thread Git worktrees."""

from dataclasses import dataclass
import hashlib
import logging
import os
from pathlib import Path
import shutil
import subprocess
import threading
import uuid

logger = logging.getLogger(__name__)


def _clean_git_env() -> dict[str, str]:
    env = os.environ.copy()
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
                 "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES"):
        env.pop(name, None)
    return env


def _worktree_git_paths(folder):
    result = subprocess.run(
        ["git", "-C", str(folder), "rev-parse", "--path-format=absolute",
         "--show-toplevel", "--git-common-dir", "--git-dir"],
        capture_output=True, check=True, text=True, timeout=5, env=_clean_git_env(),
    )
    return tuple(Path(value).resolve(strict=True) for value in result.stdout.splitlines())


def validate_development_worktree(project_folder, worktree_path):
    """Return the canonical path and Git directory of a separate linked worktree."""
    try:
        if not project_folder:
            raise ValueError
        project = Path(project_folder).expanduser().resolve(strict=True)
        candidate = Path(worktree_path).expanduser()
        if not candidate.is_absolute():
            raise ValueError
        candidate = candidate.resolve(strict=True)
        project_root, common_root, _ = _worktree_git_paths(project)
        candidate_root, candidate_common, candidate_git = _worktree_git_paths(candidate)
        if (candidate != candidate_root or candidate_common != common_root or candidate_git == common_root
                or candidate.is_relative_to(project_root) or project_root.is_relative_to(candidate)
                or not candidate_git.is_relative_to(common_root / "worktrees")):
            raise ValueError
        registered = Path((candidate_git / "gitdir").read_text(encoding="utf-8").strip())
        if not registered.is_absolute():
            registered = candidate_git / registered
        if registered.resolve(strict=True) != candidate / ".git":
            raise ValueError
        return {"path": str(candidate), "git_dir": str(candidate_git)}
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        raise ValueError("Select a separate registered Git worktree of the linked project.") from exc


def resolve_development_worktree(project_folder, binding):
    if not isinstance(binding, dict) or not isinstance(binding.get("path"), str):
        raise ValueError("The thread's Git worktree binding is invalid.")
    resolved = validate_development_worktree(project_folder, binding["path"])
    if resolved != binding:
        raise ValueError("The thread's Git worktree identity changed.")
    return resolved["path"]


@dataclass
class WorktreeLease:
    """An acquired hot-pooled worktree bound to a single Development thread."""

    slot_id: str
    project_folder: str
    path: str
    git_dir: str
    thread_id: int | str | None = None
    warm_hit: bool = False

    def binding(self) -> dict[str, str]:
        return {"path": self.path, "git_dir": self.git_dir}


class WorktreePool:
    """Thread-safe pool of pre-warmed detached Git worktrees per project.

    Eliminates per-thread checkout cold starts and keeps parallel threads
    isolated from the project's primary working tree.
    """

    def __init__(self, pool_root: str | Path | None = None) -> None:
        default_root = Path(os.path.expanduser("~")) / ".decisions" / "worktree-pool"
        self._pool_root = Path(pool_root) if pool_root is not None else default_root
        self._lock = threading.Lock()
        # project_root -> list[dict]
        self._slots: dict[str, list[dict]] = {}

    def _project_root(self, project_folder: str | Path) -> Path:
        root, _, _ = _worktree_git_paths(Path(project_folder).expanduser().resolve(strict=True))
        return root

    def _head_sha(self, repo_root: Path) -> str:
        res = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
            capture_output=True, check=True, text=True, timeout=5, env=_clean_git_env(),
        )
        return res.stdout.strip()

    def _create_slot(self, project_root: Path) -> dict:
        project_key = hashlib.sha1(str(project_root).encode("utf-8")).hexdigest()[:12]
        slot_id = f"wt-{uuid.uuid4().hex[:10]}"
        target_dir = (self._pool_root / project_key / slot_id).resolve()
        target_dir.parent.mkdir(parents=True, exist_ok=True)
        head = self._head_sha(project_root)
        subprocess.run(
            ["git", "-C", str(project_root), "worktree", "add", "--detach", str(target_dir), head],
            capture_output=True, check=True, text=True, timeout=30, env=_clean_git_env(),
        )
        validated = validate_development_worktree(str(project_root), str(target_dir))
        return {
            "slot_id": slot_id,
            "project_folder": str(project_root),
            "path": validated["path"],
            "git_dir": validated["git_dir"],
            "in_use": False,
            "thread_id": None,
        }

    def _sync_slot_to_head(self, slot: dict) -> None:
        head = self._head_sha(Path(slot["project_folder"]))
        env = _clean_git_env()
        subprocess.run(
            ["git", "-C", slot["path"], "checkout", "--detach", "--force", head],
            capture_output=True, check=True, text=True, timeout=15, env=env,
        )
        subprocess.run(
            ["git", "-C", slot["path"], "reset", "--hard", head],
            capture_output=True, check=True, text=True, timeout=15, env=env,
        )
        subprocess.run(
            ["git", "-C", slot["path"], "clean", "-fd"],
            capture_output=True, check=True, text=True, timeout=15, env=env,
        )

    def warm(self, project_folder: str | Path, *, count: int = 1) -> list[dict]:
        """Ensure at least ``count`` idle warm worktrees exist for ``project_folder``."""
        target = max(0, int(count))
        project_root = self._project_root(project_folder)
        key = str(project_root)
        created: list[dict] = []
        with self._lock:
            slots = self._slots.setdefault(key, [])
            idle = sum(1 for s in slots if not s["in_use"])
            needed = max(0, target - idle)
        for _ in range(needed):
            slot = self._create_slot(project_root)
            with self._lock:
                self._slots.setdefault(key, []).append(slot)
            created.append(dict(slot))
        return created

    def acquire(self, project_folder: str | Path, *, thread_id: int | str | None = None) -> WorktreeLease:
        """Claim an idle warm worktree in milliseconds, or create one on demand."""
        project_root = self._project_root(project_folder)
        key = str(project_root)
        chosen = None
        warm_hit = False
        with self._lock:
            for slot in self._slots.setdefault(key, []):
                if not slot["in_use"] and Path(slot["path"]).is_dir():
                    slot["in_use"] = True
                    slot["thread_id"] = thread_id
                    chosen = slot
                    warm_hit = True
                    break

        if chosen is not None:
            try:
                self._sync_slot_to_head(chosen)
            except Exception:
                logger.warning("Warm worktree %s failed reset; provisioning a fresh slot", chosen["slot_id"], exc_info=True)
                with self._lock:
                    self._slots[key] = [s for s in self._slots.get(key, []) if s["slot_id"] != chosen["slot_id"]]
                chosen = None
                warm_hit = False

        if chosen is None:
            chosen = self._create_slot(project_root)
            chosen["in_use"] = True
            chosen["thread_id"] = thread_id
            with self._lock:
                self._slots.setdefault(key, []).append(chosen)

        return WorktreeLease(
            slot_id=chosen["slot_id"],
            project_folder=chosen["project_folder"],
            path=chosen["path"],
            git_dir=chosen["git_dir"],
            thread_id=thread_id,
            warm_hit=warm_hit,
        )

    def release(self, slot_id: str, *, reset: bool = True) -> bool:
        """Reset and return a leased worktree slot to the idle pool."""
        target = None
        with self._lock:
            for slots in self._slots.values():
                for slot in slots:
                    if slot["slot_id"] == slot_id:
                        target = slot
                        break
                if target is not None:
                    break
        if target is None:
            return False
        if reset:
            self._sync_slot_to_head(target)
        with self._lock:
            target["in_use"] = False
            target["thread_id"] = None
        return True

    def stats(self, project_folder: str | Path | None = None) -> dict[str, int]:
        with self._lock:
            if project_folder is not None:
                key = str(self._project_root(project_folder))
                slots = list(self._slots.get(key, []))
            else:
                slots = [s for group in self._slots.values() for s in group]
        in_use = sum(1 for s in slots if s["in_use"])
        return {"total": len(slots), "in_use": in_use, "idle": len(slots) - in_use}

    def cleanup(self, project_folder: str | Path | None = None) -> int:
        """Remove pooled worktrees cleanly via git worktree remove."""
        with self._lock:
            if project_folder is not None:
                key = str(self._project_root(project_folder))
                to_remove = self._slots.pop(key, [])
            else:
                to_remove = [s for group in self._slots.values() for s in group]
                self._slots.clear()
        removed = 0
        env = _clean_git_env()
        for slot in to_remove:
            try:
                subprocess.run(
                    ["git", "-C", slot["project_folder"], "worktree", "remove", "--force", slot["path"]],
                    capture_output=True, check=False, text=True, timeout=15, env=env,
                )
                if Path(slot["path"]).exists():
                    shutil.rmtree(slot["path"], ignore_errors=True)
                removed += 1
            except Exception:
                logger.debug("Could not remove pooled worktree %s", slot["path"], exc_info=True)
        return removed


_DEFAULT_POOL: WorktreePool | None = None
_DEFAULT_POOL_LOCK = threading.Lock()


def get_worktree_pool() -> WorktreePool:
    global _DEFAULT_POOL
    with _DEFAULT_POOL_LOCK:
        if _DEFAULT_POOL is None:
            _DEFAULT_POOL = WorktreePool()
        return _DEFAULT_POOL
