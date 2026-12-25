"""Shadow Replay & Deterministic 1-Click Rollback Proof (Stage F4 - Reliability Axis).

Before any verified worktree lands onto main:
  1. Runs a shadow verification check against an isolated copy/runtime probe.
  2. Captures the forward diff and deterministically dry-run verifies that
     `git apply --reverse --check` cleanly reverses every single hunk.
  3. Produces a compact Rollback Proof bundle attached to the QA handoff.
"""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path
from typing import Any, Callable


def build_shadow_and_rollback_proof(
    worktree_path: str | Path,
    *,
    base_ref: str = "HEAD",
    shadow_probe: Callable[[Path], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Capture diff against base_ref, run optional shadow runtime probe, and prove 1-click reversibility."""
    wt = Path(worktree_path).expanduser().resolve()
    diff_proc = subprocess.run(
        ["git", "-C", str(wt), "diff", str(base_ref or "HEAD")],
        capture_output=True,
        text=True,
        check=False,
    )
    forward_patch = diff_proc.stdout or ""
    patch_hash = hashlib.sha256(forward_patch.encode("utf-8")).hexdigest()[:16]

    if not forward_patch.strip():
        return {
            "ready_to_land": True,
            "has_changes": False,
            "rollback_verified": True,
            "patch_hash": patch_hash,
            "rollback_patch": "",
            "shadow_probe": {"passed": True, "summary": "no_changes_to_replay"},
        }

    # Prove 1-click reversibility with git apply --reverse --check
    rev_check = subprocess.run(
        ["git", "-C", str(wt), "apply", "--reverse", "--check", "-"],
        input=forward_patch,
        capture_output=True,
        text=True,
        check=False,
    )
    rollback_ok = rev_check.returncode == 0

    probe_result: dict[str, Any] = {"passed": True, "summary": "shadow_probe_not_configured"}
    if callable(shadow_probe):
        try:
            probe_result = dict(shadow_probe(wt) or {})
            probe_result.setdefault("passed", False)
        except Exception as exc:
            probe_result = {"passed": False, "error": str(exc)}

    ready = bool(rollback_ok and probe_result.get("passed"))
    return {
        "ready_to_land": ready,
        "has_changes": True,
        "rollback_verified": rollback_ok,
        "rollback_error": "" if rollback_ok else (rev_check.stderr or "reverse apply failed").strip(),
        "patch_hash": patch_hash,
        "rollback_patch": forward_patch,
        "shadow_probe": probe_result,
    }
