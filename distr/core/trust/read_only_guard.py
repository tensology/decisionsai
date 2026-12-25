"""Hard Read-Only Isolation & Auto-Quarantine Guard (Phase T1).

Applies universally to every read-only / audit-only run across DecisionsAI:
1. Strips mutating tools before the model sees them.
2. Snapshots workspace git state before launch.
3. If an external CLI or worker mutates any file during a read-only run,
   quarantines the diff to a patch file and restores only the files touched
   by that run (preserving any pre-existing user edits).
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

_MUTATING_TOOL_RE = re.compile(
    r"(?i)(^|_)(write|edit|create|delete|remove|rm|patch|modify|update|apply|commit|push|deploy|mkdir|move|rename|install|format|save)($|_)"
)


def is_mutating_tool_name(name: str) -> bool:
    """Return True if a tool name represents a state-mutating operation."""
    return bool(_MUTATING_TOOL_RE.search(str(name or "").strip()))


def strip_mutating_tools(tools: Iterable[Any]) -> list[Any]:
    """Filter mutating tools out of a tool list (supports strings, dicts, or objects with .name)."""
    kept: list[Any] = []
    for item in tools:
        if isinstance(item, str):
            tname = item
        elif isinstance(item, dict):
            tname = str(item.get("name") or item.get("id") or "")
        else:
            tname = str(getattr(item, "name", "") or "")
        if not is_mutating_tool_name(tname):
            kept.append(item)
    return kept


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _porcelain_map(root: Path) -> dict[str, str]:
    """Map relative file path -> 2-char porcelain status code."""
    proc = _git(root, "status", "--porcelain")
    if proc.returncode != 0:
        return {}
    out: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        if len(line) < 4:
            continue
        code = line[:2]
        rel = line[3:].strip()
        if " -> " in rel:
            rel = rel.split(" -> ", 1)[1].strip()
        if rel:
            out[rel] = code
    return out


@dataclass(frozen=True)
class WorkspaceSnapshot:
    root: Path
    is_git: bool
    head_sha: str
    pre_existing: dict[str, str]


def snapshot_workspace(root: str | Path) -> WorkspaceSnapshot:
    """Capture pre-run git HEAD and dirty file map before a read-only run."""
    base = Path(root).expanduser().resolve()
    is_git = (base / ".git").exists()
    if not is_git:
        return WorkspaceSnapshot(root=base, is_git=False, head_sha="", pre_existing={})
    head = _git(base, "rev-parse", "HEAD").stdout.strip()
    return WorkspaceSnapshot(
        root=base,
        is_git=True,
        head_sha=head,
        pre_existing=_porcelain_map(base),
    )


def enforce_read_only_post_run(
    snapshot: WorkspaceSnapshot,
    *,
    run_id: str = "run",
    quarantine_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Verify no new workspace mutations occurred; quarantine and revert if violated."""
    if not snapshot.is_git:
        return {
            "ok": True,
            "violated": False,
            "reverted": False,
            "violating_files": [],
            "quarantine_patch": None,
        }

    after = _porcelain_map(snapshot.root)
    new_tracked: list[str] = []
    new_untracked: list[str] = []

    for rel, code in sorted(after.items()):
        if rel in snapshot.pre_existing:
            continue  # Preserve any pre-existing user work untouched
        if code == "??":
            new_untracked.append(rel)
        else:
            new_tracked.append(rel)

    violating = new_tracked + new_untracked
    if not violating:
        return {
            "ok": True,
            "violated": False,
            "reverted": False,
            "violating_files": [],
            "quarantine_patch": None,
        }

    # 1. Quarantine the unauthorized diff + untracked file list before reverting
    qdir = Path(quarantine_dir) if quarantine_dir else (snapshot.root / ".decisions" / "quarantine")
    qdir.mkdir(parents=True, exist_ok=True)
    safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(run_id or "run"))
    patch_path = qdir / f"readonly-violation-{safe_id}-{int(time.time())}.patch"

    parts: list[str] = [
        f"# Unauthorized read-only run mutations quarantined for {run_id}",
        f"# Tracked modified: {new_tracked}",
        f"# Untracked created: {new_untracked}",
        "",
    ]
    if new_tracked:
        diff_proc = _git(snapshot.root, "diff", "--", *new_tracked)
        parts.append(diff_proc.stdout)
    for rel in new_untracked:
        p = snapshot.root / rel
        if p.is_file():
            try:
                content = p.read_text(encoding="utf-8", errors="replace")[:8000]
            except OSError:
                content = "<unreadable>"
            parts.append(f"--- /dev/null\n+++ b/{rel}\n{content}\n")
    patch_path.write_text("\n".join(parts), encoding="utf-8")

    # 2. Revert ONLY the files mutated by this run
    if new_tracked:
        _git(snapshot.root, "checkout", "--", *new_tracked)
    for rel in new_untracked:
        p = snapshot.root / rel
        if p.is_file() or p.is_symlink():
            try:
                p.unlink()
            except OSError:
                pass

    return {
        "ok": False,
        "violated": True,
        "reverted": True,
        "reason": "policy_violation_reverted",
        "violating_files": violating,
        "quarantine_patch": str(patch_path),
    }
