"""Bite-Sized Task Decomposer & Micro-Checkpoint Stitcher (Stage S1).

Breaks non-trivial work items into atomic, independently verified slices
(reproduce -> implement -> harden -> handoff) inside an ephemeral worktree.
Each passing slice commits a local micro-checkpoint so a failure in Slice k
only rolls back Slice k, preserves Slices 1..k-1, and cleanly retries or
escalates that exact slice to Tier 2.
"""

from __future__ import annotations

import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable

from distr.core.work_intake.acceptance_compiler import AcceptanceContract


@dataclass(frozen=True)
class WorkSlice:
    slice_id: str
    kind: str
    title: str
    acceptance_check: str
    max_files: int = 3

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def decompose_into_slices(
    contract: AcceptanceContract,
    *,
    audit_only: bool = False,
) -> list[WorkSlice]:
    """Decompose an AcceptanceContract into ordered, bite-sized verifiable slices."""
    wid = contract.work_item_id
    if audit_only:
        return [
            WorkSlice(
                slice_id=f"{wid}:s1_inspect",
                kind="inspect",
                title="Inspect root cause in read-only sandbox",
                acceptance_check="Identify exact file/line cause with zero workspace edits.",
                max_files=0,
            ),
            WorkSlice(
                slice_id=f"{wid}:s2_report",
                kind="report",
                title="Assemble verified evidence report",
                acceptance_check="Confirm working tree is 100% clean and report findings.",
                max_files=0,
            ),
        ]

    hints = ", ".join(contract.target_hints[:3]) if contract.target_hints else "scoped target files"
    return [
        WorkSlice(
            slice_id=f"{wid}:s1_reproduce",
            kind="reproduce",
            title=f"Reproduce issue and baseline checks ({hints})",
            acceptance_check="Locate root cause and establish a repeatable verification check.",
            max_files=2,
        ),
        WorkSlice(
            slice_id=f"{wid}:s2_implement",
            kind="implement",
            title=f"Apply minimal scoped fix ({hints})",
            acceptance_check="Core fix passes targeted tests with no forbidden path edits.",
            max_files=3,
        ),
        WorkSlice(
            slice_id=f"{wid}:s3_harden",
            kind="harden",
            title="Add edge-case regression coverage and verify clean diff",
            acceptance_check="Regression suite passes with zero debug leftovers or skipped tests.",
            max_files=3,
        ),
    ]


def _git(wt: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(wt), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def execute_stitched_slices(
    worktree_path: str | Path,
    slices: list[WorkSlice],
    executor: Callable[[WorkSlice, Path, int, bool], dict[str, Any]],
    *,
    max_retries_per_slice: int = 1,
    audit_only: bool = False,
) -> dict[str, Any]:
    """Execute slices sequentially with per-slice git micro-checkpoints and isolated rollback."""
    wt = Path(worktree_path).expanduser().resolve()
    base_sha = _git(wt, "rev-parse", "HEAD").stdout.strip()
    completed: list[dict[str, Any]] = []
    failed_slice: dict[str, Any] | None = None

    for sl in slices:
        slice_base = _git(wt, "rev-parse", "HEAD").stdout.strip()
        slice_passed = False
        last_result: dict[str, Any] = {}

        for attempt in range(1, max(1, int(max_retries_per_slice) + 1) + 1):
            escalated_tier2 = attempt > 1
            try:
                last_result = dict(executor(sl, wt, attempt, escalated_tier2) or {})
            except Exception as exc:
                last_result = {"passed": False, "error": str(exc)}

            if last_result.get("passed"):
                checkpoint_sha = slice_base
                if not audit_only:
                    _git(wt, "add", "-A")
                    _git(wt, "commit", "--allow-empty", "-m", f"slice:{sl.slice_id}")
                    checkpoint_sha = _git(wt, "rev-parse", "HEAD").stdout.strip()
                completed.append(
                    {
                        "slice_id": sl.slice_id,
                        "kind": sl.kind,
                        "attempt": attempt,
                        "escalated_to_tier2": escalated_tier2,
                        "checkpoint_sha": checkpoint_sha,
                        "summary": str(last_result.get("summary") or "ok"),
                    }
                )
                slice_passed = True
                break

            # Roll back ONLY this failed slice, preserving all prior checkpointed slices
            if not audit_only and slice_base:
                _git(wt, "reset", "--hard", slice_base)
                _git(wt, "clean", "-fd")

        if not slice_passed:
            failed_slice = {
                "slice_id": sl.slice_id,
                "kind": sl.kind,
                "error": str(last_result.get("error") or "slice_failed"),
                "preserved_slices": [c["slice_id"] for c in completed],
            }
            break

    return {
        "all_passed": failed_slice is None and len(completed) == len(slices),
        "base_sha": base_sha,
        "head_sha": _git(wt, "rev-parse", "HEAD").stdout.strip(),
        "completed_slices": completed,
        "failed_slice": failed_slice,
    }
