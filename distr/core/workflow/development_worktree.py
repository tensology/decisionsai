"""Resolve a Development thread's explicitly selected, separate Git worktree."""

import os
import subprocess
from pathlib import Path


def _worktree_git_paths(folder):
    env = os.environ.copy()
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
                 "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES"):
        env.pop(name, None)
    result = subprocess.run(
        ["git", "-C", str(folder), "rev-parse", "--path-format=absolute",
         "--show-toplevel", "--git-common-dir", "--git-dir"],
        capture_output=True, check=True, text=True, timeout=5, env=env,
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
