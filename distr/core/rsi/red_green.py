"""Phase 3 S2 RSI: Universal Red-First Test Proof (Auto-Generated Replay).

Proves any newly discovered failure class inside an isolated detached worktree:
1. Writes the synthesized regression test to the unpatched HEAD worktree and runs
   pytest with an isolated temp DECISIONS_DB_PATH -> MUST FAIL (red_failed=True).
2. Applies the candidate fix inside the worktree and re-runs the same test ->
   MUST PASS (green_passed=True).
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any, Callable

from distr.core.rsi.proposer import is_protected_path


def _run_pytest_file(wt_dir: Path, test_rel_path: str, *, python_bin: str | None = None, timeout: int = 60) -> tuple[int, str]:
    root = wt_dir.resolve()
    py = python_bin or sys.executable
    with tempfile.TemporaryDirectory(prefix="rsi_rg_") as td:
        env = dict(os.environ)
        env["DECISIONS_DB_PATH"] = str(Path(td) / "rg.db")
        env["PYTHONPATH"] = str(root) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        proc = subprocess.run(
            [py, "-m", "pytest", test_rel_path, "-q"],
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    return proc.returncode, out[-500:]


def verify_red_green_in_worktree(
    wt_dir: Path | str,
    *,
    test_rel_path: str,
    test_content: str,
    apply_fix_fn: Callable[[Path], Any],
    python_bin: str | None = None,
    timeout: int = 60,
) -> dict[str, Any]:
    """Verify red-first (fail on HEAD) -> green-after-fix inside an isolated worktree."""
    root = Path(wt_dir).resolve()
    rel = str(test_rel_path or "").replace("\\", "/").strip()
    if not rel or not rel.startswith("tests/") or not rel.endswith(".py") or is_protected_path(rel):
        return {
            "verified": False,
            "red_failed": False,
            "green_passed": False,
            "reason": "invalid_or_protected_test_path",
            "test_path": rel,
        }

    test_fp = (root / rel).resolve()
    if not str(test_fp).startswith(str(root)):
        return {
            "verified": False,
            "red_failed": False,
            "green_passed": False,
            "reason": "test_path_escapes_worktree",
            "test_path": rel,
        }

    test_fp.parent.mkdir(parents=True, exist_ok=True)
    test_fp.write_text(str(test_content or ""), encoding="utf-8")

    red_rc, red_out = _run_pytest_file(root, rel, python_bin=python_bin, timeout=timeout)
    if red_rc == 0:
        return {
            "verified": False,
            "red_failed": False,
            "green_passed": False,
            "reason": "test_passed_on_baseline",
            "test_path": rel,
            "output": red_out,
        }

    apply_fix_fn(root)

    green_rc, green_out = _run_pytest_file(root, rel, python_bin=python_bin, timeout=timeout)
    if green_rc != 0:
        return {
            "verified": False,
            "red_failed": True,
            "green_passed": False,
            "reason": "test_failed_after_fix",
            "test_path": rel,
            "output": green_out,
        }

    return {
        "verified": True,
        "red_failed": True,
        "green_passed": True,
        "reason": "ok",
        "test_path": rel,
    }
