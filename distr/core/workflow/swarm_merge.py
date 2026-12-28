"""Atomic Merge & Verification Arbiter for Development Swarm Workers (Phase 4).

Guarantees swarm workers never corrupt the live repository working tree:
1. Collects unified git patches (including newly created files) from each
   completed worker worktree in deterministic order.
2. Applies all patches into a fresh, isolated verification worktree.
3. Requires a combined test command + ``verify_patch_blindly()`` on the
   combined diff inside the verification worktree.
4. Lands the verified combined patch onto the live repository ONLY if all
   patches apply cleanly, tests pass, and Blind Verifier returns ``unbroken``.
   Otherwise rejects cleanly with zero mutations to the live repo.
"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Sequence

from distr.core.trust.blind_verifier import verify_patch_blindly
from distr.core.work_intake.acceptance_compiler import AcceptanceContract


def _git(cwd: Path, args: Sequence[str], *, input_text: str | None = None, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        input=input_text,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def collect_worktree_patch(worktree_path: str | Path) -> str:
    """Return a unified git diff (including new untracked files) for a worker worktree."""
    wt = Path(worktree_path).expanduser().resolve()
    if not wt.is_dir():
        return ""
    # Mark untracked files intent-to-add so `git diff HEAD` captures them cleanly.
    untracked = _git(wt, ["ls-files", "--others", "--exclude-standard"])
    if untracked.returncode == 0 and untracked.stdout.strip():
        files = [line for line in untracked.stdout.splitlines() if line.strip()]
        if files:
            _git(wt, ["add", "-N", "--", *files])
    diff = _git(wt, ["diff", "--binary", "HEAD"])
    return diff.stdout if diff.returncode == 0 else ""


def merge_and_verify_worktrees(
    repo_root: str | Path,
    worktree_paths: Sequence[str | Path],
    *,
    original_request: str = "",
    forbidden_paths: Sequence[str] = (".env", ".git/", "~/.ssh"),
    test_cmd: Sequence[str] | None = None,
    apply_to_repo: bool = True,
    stage_base: str | None = None,
    blackboard: Any = None,
    chat_id: int | None = None,
) -> dict[str, Any]:
    """Deterministically merge, test, blind-verify, and atomically land worker worktree patches."""
    repo = Path(repo_root).expanduser().resolve()
    if stage_base is not None and (apply_to_repo or test_cmd):
        raise ValueError("staging cannot apply or run verification")
    patches: list[tuple[str, str]] = []
    for wt in worktree_paths:
        if stage_base is not None:
            patch_text = subprocess.check_output(
                ["git", "-C", str(wt), "diff", "--cached", "--binary", "--no-ext-diff",
                 "--no-textconv", "--no-renames", stage_base]).decode()
            if not patch_text:
                raise ValueError("empty staged shard")
        else:
            patch_text = collect_worktree_patch(wt)
        if patch_text.strip():
            patches.append((str(wt), patch_text))

    if not patches:
        return {
            "ok": True,
            "status": "noop",
            "applied_shards": 0,
            "landed": False,
            "findings": [],
        }

    verify_parent = Path(tempfile.mkdtemp(prefix="decisions-swarm-verify-"))
    verify_wt = verify_parent / "verify"
    try:
        add_res = _git(repo, ["-c", "core.hooksPath=/dev/null", "worktree", "add", "--detach",
                               str(verify_wt), stage_base or "HEAD"])
        if add_res.returncode != 0:
            return {
                "ok": False,
                "status": "verify_worktree_failed",
                "error": (add_res.stderr or add_res.stdout).strip()[:500],
                "applied_shards": 0,
                "landed": False,
                "findings": [],
            }

        applied = 0
        for idx, (wt_label, patch_text) in enumerate(patches):
            chk = _git(verify_wt, ["apply", "--check", "--whitespace=nowarn", "-"], input_text=patch_text)
            if chk.returncode != 0:
                reason = (chk.stderr or chk.stdout or "patch conflict").strip()[:500]
                if blackboard is not None and chat_id is not None:
                    blackboard.post(chat_id, "merge-arbiter", "blocker", f"Merge conflict on shard {idx + 1}: {reason}")
                return {
                    "ok": False,
                    "status": "conflict",
                    "conflict_shard": idx,
                    "conflict_worktree": wt_label,
                    "error": reason,
                    "applied_shards": applied,
                    "landed": False,
                    "findings": [f"Merge conflict applying shard {idx + 1}: {reason}"],
                }
            index_flags = ["--index"] if stage_base is not None else []
            app = _git(verify_wt, ["apply", *index_flags, "--whitespace=nowarn", "-"], input_text=patch_text)
            if app.returncode != 0:
                return {
                    "ok": False,
                    "status": "apply_failed",
                    "error": (app.stderr or app.stdout).strip()[:500],
                    "applied_shards": applied,
                    "landed": False,
                    "findings": [],
                }
            applied += 1

        if stage_base is not None:
            # No test or verifier verdict belongs to the pre-refinement candidate.
            patch = subprocess.check_output(
                ["git", "-C", str(verify_wt), "diff", "--cached", "--binary",
                 "--no-ext-diff", "--no-textconv", "--no-renames", stage_base])
            return {"ok": True, "status": "staged", "landed": False, "verified": False,
                    "base": stage_base, "patch": patch, "applied_shards": applied}

        combined_diff = collect_worktree_patch(verify_wt)

        test_passed = False
        test_output = ""
        if test_cmd:
            tproc = subprocess.run(
                list(test_cmd),
                cwd=str(verify_wt),
                capture_output=True,
                text=True,
                timeout=300,
                check=False,
            )
            test_passed = tproc.returncode == 0
            test_output = ((tproc.stdout or "") + "\n" + (tproc.stderr or "")).strip()[:2000]

        req_summary = str(original_request or "Swarm merge")
        contract = AcceptanceContract(
            work_item_id=f"swarm-{chat_id or 'merge'}",
            source_channel="swarm",
            assertions=(req_summary,),
            forbidden_paths=tuple(str(p).strip() for p in forbidden_paths if str(p).strip()),
            needs_clarification=False,
            contract_hash=hashlib.sha256(req_summary.encode("utf-8")).hexdigest()[:16],
        )
        blind = verify_patch_blindly(
            original_request=req_summary,
            contract=contract,
            git_diff=combined_diff,
            test_passed=test_passed,
            audit_only=False,
        )

        if not test_cmd and not any(not f.startswith("Required test/") for f in blind["findings"]):
            return dict(ok=False, landed=False, status="tests_unavailable",
                        findings=blind["findings"], blind_verdict=blind)
        if test_cmd and not test_passed:
            if blackboard is not None and chat_id is not None:
                blackboard.post(chat_id, "merge-arbiter", "verdict", f"Merge rejected: tests failed ({test_output[:200]})")
            return {
                "ok": False,
                "status": "tests_failed",
                "applied_shards": applied,
                "landed": False,
                "test_output": test_output,
                "blind_verdict": blind,
                "findings": list(blind["findings"]),
            }

        if blind["verdict"] != "unbroken":
            if blackboard is not None and chat_id is not None:
                blackboard.post(chat_id, "merge-arbiter", "verdict", f"Merge rejected by Blind Verifier: {blind['findings']}")
            return {
                "ok": False,
                "status": "blind_rejected",
                "applied_shards": applied,
                "landed": False,
                "blind_verdict": blind,
                "findings": list(blind["findings"]),
            }

        landed = False
        if apply_to_repo:
            chk_live = _git(repo, ["apply", "--check", "--whitespace=nowarn", "-"], input_text=combined_diff)
            if chk_live.returncode != 0:
                reason = (chk_live.stderr or chk_live.stdout).strip()[:500]
                return {
                    "ok": False,
                    "status": "live_apply_conflict",
                    "error": reason,
                    "applied_shards": applied,
                    "landed": False,
                    "blind_verdict": blind,
                    "findings": [f"Live working tree conflict: {reason}"],
                }
            app_live = _git(repo, ["apply", "--whitespace=nowarn", "-"], input_text=combined_diff)
            if app_live.returncode != 0:
                return {
                    "ok": False,
                    "status": "live_apply_failed",
                    "error": (app_live.stderr or app_live.stdout).strip()[:500],
                    "applied_shards": applied,
                    "landed": False,
                    "blind_verdict": blind,
                    "findings": [],
                }
            landed = True

        if blackboard is not None and chat_id is not None:
            blackboard.post(
                chat_id,
                "merge-arbiter",
                "verdict",
                f"Merged and verified {applied} shard(s) cleanly (evidence={blind['evidence_hash']})",
                metadata={"evidence_hash": blind["evidence_hash"], "landed": landed},
            )

        return {
            "ok": True,
            "status": "merged",
            "applied_shards": applied,
            "landed": landed,
            "touched_files": list(blind["touched_files"]),
            "evidence_hash": blind["evidence_hash"],
            "blind_verdict": blind,
            "findings": [],
        }
    finally:
        _git(repo, ["worktree", "remove", "--force", str(verify_wt)])
        shutil.rmtree(verify_parent, ignore_errors=True)


def apply_verified_patch(repo, base, tree, patch):
    """Coordinator only. Apply to the index and working files without committing."""
    def git(*args, data=None):
        return subprocess.check_output(["git", "-C", str(repo), *args], input=data, timeout=60)

    if (git("rev-parse", "HEAD").decode().strip() != base
            or git("status", "--porcelain", "--untracked-files=no")):
        raise ValueError("base changed or tracked edits present")
    git("apply", "--index", "--check", "-", data=patch)
    git("apply", "--index", "-", data=patch)
    if git("write-tree").decode().strip() != tree:
        raise ValueError("unexpected landed tree, manual reconciliation required")
