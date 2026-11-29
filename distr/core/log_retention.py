"""Small, dependency-free retention helpers for append-only diagnostics."""

from __future__ import annotations

from pathlib import Path


LOG_BACKUPS = 3
_BACKUP_SUFFIXES = {str(index) for index in range(1, LOG_BACKUPS + 1)}
ROTATED_REVIEW_LOGS = frozenset({"decisions.log", "telegram_websocket_detailed.log"})
REVIEW_LOGS = ROTATED_REVIEW_LOGS | {
    "initiative_outcome_audit.jsonl", "runtime_lifecycle.jsonl",
    "job_progress.jsonl", "selfimprove-approvals.jsonl",
}


def is_review_log(filename: str) -> bool:
    base, _, suffix = filename.rpartition(".")
    return filename in REVIEW_LOGS or (
        base in ROTATED_REVIEW_LOGS and suffix in _BACKUP_SUFFIXES
    )


def log_generations(path: Path) -> tuple[Path, ...]:
    """Return retained log paths in oldest-to-newest order."""
    return tuple(path.with_name(f"{path.name}.{index}") for index in range(LOG_BACKUPS, 0, -1)) + (path,)


def rotate_oversize_file(
    path: str | Path,
    *,
    max_bytes: int = 10 * 1024 * 1024,
    backups: int = LOG_BACKUPS,
) -> bool:
    """Rotate ``path`` when it exceeds ``max_bytes``.

    Rotation happens during service setup, before that service starts writing,
    which avoids the cross-process races of a live rotating log handler.
    """
    target = Path(path)
    if max_bytes < 1 or backups < 1 or not target.is_file():
        return False
    try:
        if target.stat().st_size <= max_bytes:
            return False
        oldest = target.with_name(f"{target.name}.{backups}")
        oldest.unlink(missing_ok=True)
        for index in range(backups - 1, 0, -1):
            source = target.with_name(f"{target.name}.{index}")
            if source.exists():
                source.replace(target.with_name(f"{target.name}.{index + 1}"))
        target.replace(target.with_name(f"{target.name}.1"))
        return True
    except OSError:
        return False
