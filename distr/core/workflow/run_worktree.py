"""Per-ticket detached Git worktree isolation for workflow runs.

Creates an isolated detached worktree per ticket run under
~/.decisions/worktrees (or DECISIONS_WORKTREES_DIR), seeds any
uncommitted working-tree changes from the main project folder, and applies the
run's diff back onto the main working tree as uncommitted changes via a 3-way
merge that refuses cleanly on conflict without mutating main.

Never creates named Git branches and never commits to the main repository.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import uuid
from typing import Any

logger = logging.getLogger(__name__)

_APPLY_LOCKS_GUARD = threading.Lock()
_APPLY_LOCKS: dict[str, threading.Lock] = {}


def _apply_lock_for(source_folder: str) -> threading.Lock:
    key = os.path.realpath(os.path.expanduser(str(source_folder or "")))
    with _APPLY_LOCKS_GUARD:
        lock = _APPLY_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _APPLY_LOCKS[key] = lock
        return lock


def _clean_git_env(*, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    for name in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    ):
        env.pop(name, None)
    if extra:
        env.update(extra)
    return env


def _git(
    cwd: str | Path,
    *args: str,
    check: bool = True,
    timeout: int = 60,
    env_extra: dict[str, str] | None = None,
    binary: bool = False,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=not binary,
        timeout=timeout,
        env=_clean_git_env(extra=env_extra),
        check=check,
    )


def worktrees_root() -> Path:
    explicit = os.environ.get("DECISIONS_WORKTREES_DIR", "").strip()
    return Path(explicit).expanduser() if explicit else Path.home() / ".decisions" / "worktrees"


def is_git_repo(folder: str | Path | None) -> bool:
    if not folder:
        return False
    p = Path(str(folder)).expanduser()
    if not p.is_dir():
        return False
    try:
        res = _git(p, "rev-parse", "--is-inside-work-tree", check=False, timeout=5)
        return res.returncode == 0 and res.stdout.strip().lower() == "true"
    except Exception:
        return False


def repo_toplevel(folder: str | Path) -> Path:
    res = _git(Path(str(folder)).expanduser(), "rev-parse", "--show-toplevel", check=True, timeout=10)
    return Path(res.stdout.strip()).resolve(strict=True)


def should_isolate_run(
    run_settings: dict[str, Any] | None,
    run_metadata: dict[str, Any] | None,
    *,
    ticket_id: int | None,
) -> bool:
    """Return True when a workflow run should execute in an isolated worktree."""
    meta = run_metadata if isinstance(run_metadata, dict) else {}
    settings = run_settings if isinstance(run_settings, dict) else {}
    if meta.get("isolate_worktree") is False:
        return False
    if meta.get("isolate_worktree") is True:
        return True
    if ticket_id is None:
        return False
    return bool(settings.get("branch_per_ticket"))


def resolve_project_folder_for_run(
    db: Any,
    *,
    run_metadata: dict[str, Any] | None = None,
    ticket_id: int | None = None,
    board_id: int | None = None,
    first_step: Any = None,
) -> str:
    """Resolve the canonical main project folder for a workflow run."""
    meta = run_metadata if isinstance(run_metadata, dict) else {}
    explicit = str(meta.get("worktree_source_folder") or meta.get("project_folder") or "").strip()
    if explicit and Path(explicit).expanduser().is_dir():
        return str(Path(explicit).expanduser().resolve())

    project_id = None
    raw_pid = meta.get("project_id")
    if raw_pid is not None and str(raw_pid).strip().isdigit():
        project_id = int(str(raw_pid).strip())

    if not project_id and ticket_id is not None:
        try:
            from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket

            ticket = db.query(KanbanTicket).filter(KanbanTicket.id == int(ticket_id)).first()
            if ticket:
                if ticket.linked_project_id:
                    project_id = int(ticket.linked_project_id)
                elif ticket.lane_id:
                    lane = db.query(KanbanLane).filter(KanbanLane.id == int(ticket.lane_id)).first()
                    if lane and lane.board_id:
                        board = db.query(KanbanBoard).filter(KanbanBoard.id == int(lane.board_id)).first()
                        if board and board.default_project_id:
                            project_id = int(board.default_project_id)
        except Exception:
            logger.debug("resolve_project_folder_for_run: ticket project lookup failed", exc_info=True)

    if not project_id and board_id is not None:
        try:
            from distr.core.db.kanban import KanbanBoard

            board = db.query(KanbanBoard).filter(KanbanBoard.id == int(board_id)).first()
            if board and board.default_project_id:
                project_id = int(board.default_project_id)
        except Exception:
            logger.debug("resolve_project_folder_for_run: board project lookup failed", exc_info=True)

    if not project_id and first_step is not None and getattr(first_step, "linked_project_id", None):
        project_id = int(first_step.linked_project_id)

    if project_id:
        try:
            from distr.core.db.projects import Project

            project = db.query(Project).filter(Project.id == int(project_id)).first()
            folder = str(getattr(project, "folder_location", "") or "").strip()
            if folder and Path(folder).expanduser().is_dir():
                return str(Path(folder).expanduser().resolve())
        except Exception:
            logger.debug("resolve_project_folder_for_run: project lookup failed", exc_info=True)

    return ""


def _seed_uncommitted_changes(
    source_root: Path,
    target_wt: Path,
    *,
    only_untracked_paths: set[str] | None = None,
) -> bool:
    """Copy tracked uncommitted diff and untracked non-ignored files into target_wt.

    Does not mutate source_root's working tree or index.
    Returns True if any change was seeded.
    """
    seeded = False
    diff_res = _git(source_root, "diff", "--binary", "HEAD", check=False, binary=True)
    if diff_res.returncode == 0 and diff_res.stdout:
        fd, patch_path = tempfile.mkstemp(suffix=".patch", prefix="decisions-seed-")
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(diff_res.stdout)
            app = _git(target_wt, "apply", "--whitespace=nowarn", patch_path, check=False)
            if app.returncode != 0:
                detail = (app.stderr or app.stdout or "seed apply failed").strip()[:400]
                raise RuntimeError(f"Could not seed tracked uncommitted changes into worktree: {detail}")
            seeded = True
        finally:
            try:
                os.unlink(patch_path)
            except OSError:
                pass

    untracked_res = _git(
        source_root, "ls-files", "--others", "--exclude-standard", "-z", check=False, binary=True
    )
    if untracked_res.returncode == 0 and untracked_res.stdout:
        for raw in untracked_res.stdout.split(b"\x00"):
            if not raw:
                continue
            rel = raw.decode("utf-8", errors="surrogateescape")
            if only_untracked_paths is not None and rel not in only_untracked_paths:
                continue
            src = source_root / rel
            dst = target_wt / rel
            if not src.exists() or src.is_dir():
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src.is_symlink():
                if dst.exists() or dst.is_symlink():
                    dst.unlink()
                os.symlink(os.readlink(src), dst)
            else:
                shutil.copy2(src, dst)
            seeded = True

    return seeded


def create_run_worktree(
    project_folder: str | Path,
    *,
    run_id: int,
    ticket_id: int | None = None,
) -> dict[str, Any]:
    """Create a detached Git worktree for a workflow run and seed uncommitted changes."""
    if not is_git_repo(project_folder):
        raise ValueError(f"Project folder is not a Git repository: {project_folder}")
    source_root = repo_toplevel(project_folder)
    root = worktrees_root()
    root.mkdir(parents=True, exist_ok=True)
    ticket_part = str(int(ticket_id)) if ticket_id is not None else "none"
    wt_path = root / f"run-{int(run_id)}-ticket-{ticket_part}-{uuid.uuid4().hex[:6]}"

    _git(source_root, "worktree", "add", "--detach", str(wt_path), "HEAD", check=True, timeout=60)
    try:
        seeded = _seed_uncommitted_changes(source_root, wt_path)
        if seeded:
            _git(wt_path, "add", "-A", check=True, timeout=30)
            _git(
                wt_path,
                "-c",
                "user.name=DecisionsAI",
                "-c",
                "user.email=decisions@local",
                "commit",
                "-q",
                "--no-verify",
                "-m",
                f"decisions: seed uncommitted working tree for run {int(run_id)}",
                check=True,
                timeout=30,
            )
        base_sha = _git(wt_path, "rev-parse", "HEAD", check=True, timeout=10).stdout.strip()
        return {
            "worktree_path": str(wt_path.resolve()),
            "source_folder": str(source_root.resolve()),
            "base_sha": base_sha,
            "seeded": seeded,
            "status": "active",
        }
    except Exception:
        remove_run_worktree(str(source_root), str(wt_path))
        raise


def capture_run_worktree_diff(
    worktree_path: str | Path,
    *,
    base_sha: str | None = None,
) -> dict[str, Any]:
    """Capture all changes (tracked + untracked) made in worktree_path relative to base_sha.

    Uses a temporary GIT_INDEX_FILE so the worktree's own index is untouched.
    """
    wt = Path(str(worktree_path)).expanduser().resolve(strict=True)
    base_ref = (base_sha or "HEAD").strip() or "HEAD"
    git_dir_res = _git(wt, "rev-parse", "--path-format=absolute", "--git-dir", check=True, timeout=10)
    git_dir = Path(git_dir_res.stdout.strip())
    real_index = git_dir / "index"

    fd, tmp_index = tempfile.mkstemp(prefix="decisions-wt-idx-")
    os.close(fd)
    try:
        if real_index.exists():
            shutil.copy2(real_index, tmp_index)
        else:
            os.unlink(tmp_index)
        env_extra = {"GIT_INDEX_FILE": tmp_index}
        _git(wt, "add", "-A", check=True, timeout=30, env_extra=env_extra)
        patch_res = _git(
            wt, "diff", "--cached", "--binary", base_ref, check=True, timeout=60, env_extra=env_extra, binary=True
        )
        stat_res = _git(
            wt, "diff", "--cached", "--stat", base_ref, check=False, timeout=30, env_extra=env_extra
        )
        ns_res = _git(
            wt, "diff", "--cached", "--name-status", "-z", base_ref, check=False, timeout=30, env_extra=env_extra, binary=True
        )

        files: list[str] = []
        deleted_files: set[str] = set()
        if ns_res.returncode == 0 and ns_res.stdout:
            tokens = [t for t in ns_res.stdout.split(b"\x00") if t]
            i = 0
            while i < len(tokens):
                status = tokens[i].decode("utf-8", errors="replace")
                i += 1
                if status.startswith(("R", "C")) and i + 1 < len(tokens):
                    old_p = tokens[i].decode("utf-8", errors="surrogateescape")
                    new_p = tokens[i + 1].decode("utf-8", errors="surrogateescape")
                    i += 2
                    if status.startswith("R"):
                        deleted_files.add(old_p)
                        files.append(old_p)
                    files.append(new_p)
                elif i < len(tokens):
                    p = tokens[i].decode("utf-8", errors="surrogateescape")
                    i += 1
                    files.append(p)
                    if status == "D":
                        deleted_files.add(p)

        seen: set[str] = set()
        dedup_files = [f for f in files if not (f in seen or seen.add(f))]
        patch_bytes = patch_res.stdout or b""
        return {
            "patch_bytes": patch_bytes,
            "patch": patch_bytes.decode("utf-8", errors="surrogateescape"),
            "stat": (stat_res.stdout or "").strip(),
            "files": dedup_files,
            "deleted_files": sorted(deleted_files),
            "has_changes": bool(patch_bytes.strip()),
        }
    finally:
        try:
            if os.path.exists(tmp_index):
                os.unlink(tmp_index)
        except OSError:
            pass


def remove_run_worktree(source_folder: str | Path | None, worktree_path: str | Path | None) -> bool:
    """Remove a detached worktree cleanly without touching any named branches."""
    if not worktree_path:
        return False
    wt_str = str(worktree_path).strip()
    if not wt_str:
        return False
    if source_folder and Path(str(source_folder)).expanduser().is_dir():
        _git(source_folder, "worktree", "remove", "--force", wt_str, check=False, timeout=30)
    shutil.rmtree(wt_str, ignore_errors=True)
    if source_folder and Path(str(source_folder)).expanduser().is_dir():
        _git(source_folder, "worktree", "prune", check=False, timeout=15)
    return not Path(wt_str).exists()


def apply_run_worktree_to_main(
    source_folder: str | Path,
    worktree_path: str | Path,
    *,
    base_sha: str | None = None,
) -> dict[str, Any]:
    """Apply a run worktree's diff back onto source_folder as uncommitted changes.

    Uses a read-only check first, then a 3-way merge inside an isolated scratch
    worktree so a conflict NEVER mutates source_folder. On conflict, keeps
    worktree_path intact and returns ok=False, conflict=True.
    On clean apply, removes worktree_path and returns ok=True, applied=True.
    """
    src_root = repo_toplevel(source_folder)
    wt_path = Path(str(worktree_path)).expanduser().resolve()
    if not wt_path.is_dir():
        return {
            "ok": False,
            "applied": False,
            "conflict": False,
            "error": f"Worktree path does not exist: {wt_path}",
            "files": [],
            "summary": "",
            "worktree_path": str(wt_path),
            "worktree_removed": False,
        }

    with _apply_lock_for(str(src_root)):
        diff = capture_run_worktree_diff(wt_path, base_sha=base_sha)
        if not diff["has_changes"]:
            removed = remove_run_worktree(src_root, wt_path)
            return {
                "ok": True,
                "applied": False,
                "empty": True,
                "conflict": False,
                "files": [],
                "summary": "No file changes in worktree to apply.",
                "worktree_path": str(wt_path),
                "worktree_removed": removed,
            }

        fd, patch_file = tempfile.mkstemp(suffix=".patch", prefix="decisions-apply-")
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(diff["patch_bytes"])

            # Fast path: read-only check on main working tree.
            chk = _git(src_root, "apply", "--check", "--whitespace=nowarn", patch_file, check=False, timeout=60)
            if chk.returncode == 0:
                app = _git(src_root, "apply", "--whitespace=nowarn", patch_file, check=False, timeout=60)
                if app.returncode == 0:
                    removed = remove_run_worktree(src_root, wt_path)
                    return {
                        "ok": True,
                        "applied": True,
                        "method": "direct",
                        "conflict": False,
                        "files": diff["files"],
                        "summary": diff["stat"] or f"Applied {len(diff['files'])} file(s).",
                        "worktree_path": str(wt_path),
                        "worktree_removed": removed,
                    }

            # 3-way merge path in an isolated scratch worktree: main is never touched on conflict.
            scratch_dir = worktrees_root() / f".apply-scratch-{uuid.uuid4().hex[:8]}"
            scratch_dir.parent.mkdir(parents=True, exist_ok=True)
            _git(src_root, "worktree", "add", "--detach", str(scratch_dir), "HEAD", check=True, timeout=60)
            try:
                _seed_uncommitted_changes(
                    src_root,
                    scratch_dir,
                    only_untracked_paths=set(diff["files"]),
                )
                # Stage main's current working-tree state in scratch so --3way uses it as "ours".
                _git(scratch_dir, "add", "-A", check=True, timeout=30)
                three_way = _git(
                    scratch_dir,
                    "apply",
                    "--3way",
                    "--whitespace=nowarn",
                    patch_file,
                    check=False,
                    timeout=60,
                )
                unmerged = _git(scratch_dir, "ls-files", "--unmerged", check=False, timeout=15)
                if three_way.returncode != 0 or (unmerged.stdout or "").strip():
                    detail = (three_way.stderr or three_way.stdout or "merge conflict").strip()[:600]
                    return {
                        "ok": False,
                        "applied": False,
                        "conflict": True,
                        "error": f"3-way apply conflict (main working tree left untouched): {detail}",
                        "files": diff["files"],
                        "summary": diff["stat"],
                        "worktree_path": str(wt_path),
                        "worktree_removed": False,
                    }

                # Clean 3-way merge! Copy merged results into main working tree as uncommitted changes.
                deleted_set = set(diff["deleted_files"])
                for rel in diff["files"]:
                    src_file = scratch_dir / rel
                    dst_file = src_root / rel
                    if rel in deleted_set and not src_file.exists():
                        if dst_file.exists() or dst_file.is_symlink():
                            dst_file.unlink()
                    elif src_file.exists() or src_file.is_symlink():
                        dst_file.parent.mkdir(parents=True, exist_ok=True)
                        if src_file.is_symlink():
                            if dst_file.exists() or dst_file.is_symlink():
                                dst_file.unlink()
                            os.symlink(os.readlink(src_file), dst_file)
                        else:
                            shutil.copy2(src_file, dst_file)

                removed = remove_run_worktree(src_root, wt_path)
                return {
                    "ok": True,
                    "applied": True,
                    "method": "3way",
                    "conflict": False,
                    "files": diff["files"],
                    "summary": diff["stat"] or f"Applied {len(diff['files'])} file(s) via 3-way merge.",
                    "worktree_path": str(wt_path),
                    "worktree_removed": removed,
                }
            finally:
                remove_run_worktree(src_root, scratch_dir)
        finally:
            try:
                os.unlink(patch_file)
            except OSError:
                pass


def cleanup_prior_ticket_worktrees(
    db: Any,
    ticket_id: int,
    *,
    exclude_run_id: int | None = None,
) -> list[str]:
    """Remove leftover worktrees from prior failed or cancelled runs of ticket_id on retry."""
    from distr.core.db.workflow import AutoWorkflowRun

    query = db.query(AutoWorkflowRun).filter(
        AutoWorkflowRun.ticket_id == int(ticket_id),
        AutoWorkflowRun.status.in_(("failed", "cancelled")),
    )
    if exclude_run_id is not None:
        query = query.filter(AutoWorkflowRun.id != int(exclude_run_id))

    cleaned: list[str] = []
    for prior in query.all():
        try:
            data = json.loads(prior.run_data or "{}") or {}
        except (TypeError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        wt_path = str(data.get("worktree_path") or "").strip()
        wt_status = str(data.get("worktree_status") or "").strip()
        if not wt_path or wt_status in {"removed", "removed_on_retry", "applied", "applied_empty"}:
            continue
        source_folder = str(data.get("worktree_source_folder") or data.get("project_folder") or "").strip()
        remove_run_worktree(source_folder, wt_path)
        data["worktree_status"] = "removed_on_retry"
        prior.run_data = json.dumps(data)
        cleaned.append(wt_path)
    return cleaned

