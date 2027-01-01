"""Layer 3 RSI: Isolated Worktree Self-Mutation Engine.

Executes candidate mutations in an isolated detached Git worktree (never creating
a Git branch and never mutating main), enforces protected-path guardrails, runs
the Layer 2 fitness scorecard on the candidate worktree, captures unified diff,
and cleans up the worktree unconditionally.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import Any, Callable, Iterator

from distr.core.mempalace.selfimprove import config as si_config
from distr.core.mempalace.selfimprove.redact import redact
from distr.core.rsi.miner import DEFAULT_RSI_DIR
from distr.core.rsi.scorecard import (
    DEFAULT_SUITES,
    REPO_ROOT,
    compare_scorecards,
    compute_scorecard,
)

DEFAULT_PROPOSALS_DIR = DEFAULT_RSI_DIR / "proposals"

_PROTECTED_PATH_PATTERNS = [
    r"(?:^|/)db/settings\.db$",
    r"(?:^|/)\.env(?:\.|$)",
    r"\b539\b",
    r"\btts\b|\bvoice\b|\bspeech\b|\bread_aloud\b|\bgreeting\b|\binitiative\b",
    *si_config.EXCLUDE_PATTERNS,
]
_PROTECTED_PATH_RES = [re.compile(p, re.I) for p in _PROTECTED_PATH_PATTERNS]


def is_protected_path(rel_path: str) -> bool:
    """Return True if rel_path touches any protected surface or P1/live-money zone."""
    p = str(rel_path or "").replace("\\", "/").strip()
    if not p:
        return True
    normalized = p.replace("_", " ").replace("-", " ")
    return any(rx.search(p) or rx.search(normalized) for rx in _PROTECTED_PATH_RES)


def _git(cwd: Path, *args: str, check: bool = True, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE"):
        env.pop(key, None)
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
        check=check,
    )


@contextmanager
def isolated_experiment_worktree(repo_root: Path | str = REPO_ROOT) -> Iterator[Path]:
    """Create a detached Git worktree at HEAD and remove it cleanly on exit."""
    root = Path(repo_root).resolve()
    parent_tmp = Path(tempfile.mkdtemp(prefix="rsi_wt_"))
    wt_dir = parent_tmp / "worktree"
    added = False
    try:
        _git(root, "worktree", "add", "--detach", str(wt_dir), "HEAD", check=True)
        added = True
        yield wt_dir
    finally:
        if added:
            _git(root, "worktree", "remove", "--force", str(wt_dir), check=False)
            _git(root, "worktree", "prune", check=False)
        shutil.rmtree(parent_tmp, ignore_errors=True)


def _collect_worktree_changes(wt_dir: Path) -> tuple[list[str], str]:
    """Return (changed_relative_paths, unified_diff) including untracked files."""
    status = _git(wt_dir, "status", "--porcelain", "-uall", check=True).stdout
    changed: list[str] = []
    for raw in status.splitlines():
        if not raw.strip():
            continue
        rel = raw[3:].strip()
        if " -> " in rel:
            rel = rel.split(" -> ", 1)[1].strip()
        changed.append(rel)

    # Stage untracked files with intent-to-add so `git diff` captures them too
    untracked = [ln[3:].strip() for ln in status.splitlines() if ln.startswith("?? ")]
    if untracked:
        _git(wt_dir, "add", "-N", "--", *untracked, check=False)
    diff_text = _git(wt_dir, "diff", "HEAD", check=False).stdout
    return sorted(set(changed)), diff_text


def apply_patch_file(wt_dir: Path, patch_path: Path | str) -> None:
    """Apply a unified diff patch file inside the isolated worktree."""
    p = Path(patch_path).resolve()
    if not p.is_file():
        raise FileNotFoundError(f"Patch file not found: {p}")
    _git(wt_dir, "apply", "--whitespace=nowarn", str(p), check=True)


def run_rsi_proposal(
    *,
    benchmark: dict[str, Any],
    mutate_fn: Callable[[Path], None] | None = None,
    patch_path: Path | str | None = None,
    repo_root: Path | str = REPO_ROOT,
    baseline_scorecard: dict[str, Any] | None = None,
    suites: tuple[str, ...] | list[str] = DEFAULT_SUITES,
    skip_tests: bool = False,
    out_dir: Path | str = DEFAULT_PROPOSALS_DIR,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Run one isolated RSI self-mutation experiment and return a proposal packet."""
    if mutate_fn is None and patch_path is None:
        raise ValueError("Either mutate_fn or patch_path is required")
    root = Path(repo_root).resolve()
    bench_id = str(benchmark.get("id") or "rsi_benchmark")

    base_sc = baseline_scorecard or compute_scorecard(
        repo_root=root, benchmarks=[benchmark], suites=suites, skip_tests=skip_tests
    )

    with isolated_experiment_worktree(root) as wt:
        if patch_path is not None:
            apply_patch_file(wt, patch_path)
        if mutate_fn is not None:
            mutate_fn(wt)

        changed_files, diff_text = _collect_worktree_changes(wt)
        blocked = [p for p in changed_files if is_protected_path(p)]
        if blocked:
            return {
                "schema": "decisionsai-rsi-proposal-v1",
                "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "benchmark_id": bench_id,
                "status": "rejected_protected_path",
                "blocked_paths": blocked,
                "changed_files": changed_files,
                "diff": "",
                "baseline_scorecard": base_sc,
                "candidate_scorecard": None,
                "comparison": None,
            }

        cand_sc = compute_scorecard(
            repo_root=wt, benchmarks=[benchmark], suites=suites, skip_tests=skip_tests
        )

    comparison = compare_scorecards(base_sc, cand_sc)
    status = "evaluated" if cand_sc["fitness_ok"] and not comparison["regressions"] else "rejected_regression"

    packet: dict[str, Any] = {
        "schema": "decisionsai-rsi-proposal-v1",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "benchmark_id": bench_id,
        "status": status,
        "blocked_paths": [],
        "changed_files": changed_files,
        "diff": redact(diff_text),
        "baseline_scorecard": base_sc,
        "candidate_scorecard": cand_sc,
        "comparison": comparison,
    }

    if not dry_run:
        target = Path(out_dir)
        target.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(target, 0o700)
        except OSError:
            pass
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", bench_id).strip("_") or "proposal"
        out_path = target / f"proposal_{slug}.json"
        out_path.write_text(json.dumps(packet, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        packet["proposal_file"] = str(out_path)

    return packet
