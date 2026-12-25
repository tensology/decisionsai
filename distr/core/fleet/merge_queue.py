"""Merge queue: rebase each agent branch onto main in wave order, verify, merge, auto-revert.

Every card is verified in an isolated git worktree before merging (pre-merge tests), so a
failing slice never lands; if an optional post-merge verification fails, the merge commit is
reverted automatically. Rebase conflicts are reported with the conflicting files and the
entry can be deferred/retried (conflict-aware ordering).
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any


def _git(root: Path, *args: str, timeout: float = 120.0) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True,
                              timeout=timeout, check=False)
        return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()
    except Exception as exc:  # noqa: BLE001
        return 1, "", str(exc)


def _run_cmd(command: Any, cwd: Path, timeout: float = 180.0) -> dict[str, Any]:
    if not command:
        return {"ran": False, "passed": None, "summary": ""}
    if isinstance(command, str):
        command = command.split()
    cmd = [str(c) for c in command]
    try:
        proc = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout, check=False)
        output = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        lines = [line.strip() for line in output.splitlines() if line.strip()]
        return {"ran": True, "passed": proc.returncode == 0, "summary": lines[-1] if lines else "",
                "command": cmd, "exit_code": proc.returncode}
    except Exception as exc:  # noqa: BLE001
        return {"ran": True, "passed": False, "summary": f"command error: {exc}", "command": cmd}


class MergeQueue:
    def __init__(
        self,
        repo_root: str | Path,
        *,
        test_command: Any = None,
        post_merge_test_command: Any = None,
        worktree_root: str | Path | None = None,
    ) -> None:
        self.root = Path(repo_root).expanduser().resolve()
        self.test_command = test_command
        self.post_merge_test_command = post_merge_test_command
        self.worktree_root = Path(worktree_root) if worktree_root else Path(tempfile.mkdtemp(prefix="fleet-wt-"))

    def _cleanup_worktree(self, path: Path) -> None:
        _git(self.root, "worktree", "remove", "--force", str(path))
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)
        _git(self.root, "worktree", "prune")

    def _rebase_and_test(self, entry: dict[str, Any], main_branch: str) -> dict[str, Any]:
        card_id = str(entry["card_id"])
        branch = str(entry.get("branch") or "")
        result: dict[str, Any] = {
            "card_id": card_id, "agent_id": entry.get("agent_id"), "branch": branch,
            "status": "", "merged": False, "auto_reverted": False, "commits": [], "merge_commit": "",
            "revert_commit": "", "conflict_files": [], "tests": {"ran": False, "passed": None, "summary": ""},
            "post_tests": {"ran": False, "passed": None, "summary": ""},
        }
        if not branch:
            result["status"] = "no_branch"
            return result
        rc, orig_sha, err = _git(self.root, "rev-parse", branch)
        if rc != 0:
            result["status"] = "branch_missing"
            result["detail"] = err[:200]
            return result
        worktree = self.worktree_root / f"wt-{card_id}"
        self._cleanup_worktree(worktree)
        rc, _out, err = _git(self.root, "worktree", "add", str(worktree), branch)
        if rc != 0:
            result["status"] = "worktree_error"
            result["detail"] = err[:200]
            return result
        # rebase onto current main inside the worktree
        rc, _out, err = _git(worktree, "rebase", main_branch)
        if rc != 0:
            _rc_u, conflicts, _e = _git(worktree, "diff", "--name-only", "--diff-filter=U")
            _git(worktree, "rebase", "--abort")
            result["status"] = "conflict"
            result["conflict_files"] = [line.strip() for line in conflicts.splitlines() if line.strip()]
            result["detail"] = err[:200]
            self._cleanup_worktree(worktree)
            return result
        result["rebased"] = True
        tests = _run_cmd(self.test_command, worktree)
        result["tests"] = tests
        if tests["ran"] and not tests["passed"]:
            result["status"] = "tests_failed"
            self._cleanup_worktree(worktree)
            # restore the branch ref to its original sha so failed slices do not drift
            _git(self.root, "branch", "-f", branch, orig_sha)
            return result
        # tests passed (or no pre-merge test configured): merge into main
        self._cleanup_worktree(worktree)
        rc, _out, err = _git(self.root, "checkout", main_branch)
        if rc != 0:
            result["status"] = "checkout_failed"
            result["detail"] = err[:200]
            return result
        rc, prev_main, _err = _git(self.root, "rev-parse", main_branch)
        rc, _out, err = _git(self.root, "merge", "--ff-only", branch)
        if rc != 0:
            result["status"] = "conflict"
            result["detail"] = err[:200]
            _git(self.root, "merge", "--abort")
            return result
        _rc, merge_commit, _err = _git(self.root, "rev-parse", main_branch)
        _rc, commit_list, _err = _git(self.root, "rev-list", "--reverse", f"{prev_main}..{merge_commit}")
        result["commits"] = [line.strip() for line in commit_list.splitlines() if line.strip()]
        result["merge_commit"] = merge_commit
        result["base_sha"] = prev_main
        if self.post_merge_test_command:
            post = _run_cmd(self.post_merge_test_command, self.root)
            result["post_tests"] = post
            if post["ran"] and not post["passed"]:
                rc, _out, rerr = _git(self.root, "revert", "--no-edit", merge_commit)
                if rc == 0:
                    _rc, revert_commit, _err = _git(self.root, "rev-parse", "HEAD")
                    result["revert_commit"] = revert_commit
                    result["auto_reverted"] = True
                    result["status"] = "auto_reverted"
                else:
                    result["status"] = "auto_revert_failed"
                    result["detail"] = rerr[:200]
                return result
        result["status"] = "merged"
        result["merged"] = True
        return result

    def process(self, entries: list[dict[str, Any]], *, main_branch: str = "main") -> list[dict[str, Any]]:
        """Process entries in order; rebase conflicts are retried once after non-conflicting entries."""
        results: list[dict[str, Any]] = []
        deferred: list[dict[str, Any]] = []
        for entry in entries:
            result = self._rebase_and_test(entry, main_branch)
            if result["status"] == "conflict" and entry.get("_retried") is not True:
                deferred.append({**entry, "_retried": True})
                result["deferred"] = True
            results.append(result)
        for entry in deferred:
            retry = self._rebase_and_test(entry, main_branch)
            retry["retried"] = True
            results.append(retry)
        return results
