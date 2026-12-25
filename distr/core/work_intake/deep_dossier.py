"""Deep Root-Cause Dossier Builder (Stage S2 - Depth Axis).

Assembles a compact, high-signal engineering dossier before Slice 1 starts:
  - Recent git history on target files (or repo HEAD)
  - Scoped file matches inside the repository
  - Matching business rules from ProjectInvariantStore (F5)
  - Earned Autonomy trust profile (F5)
So even cheap Tier 1 models (DeepSeek 4.1, Muse Glimmer) enter Slice 1 with
senior-engineer context instead of guessing blindly.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any


def _git_recent_commits(repo: Path, target_hints: tuple[str, ...] | list[str], limit: int = 5) -> list[str]:
    file_args = [h for h in target_hints if not h.startswith("/") and (repo / h).exists()]
    cmd = ["git", "-C", str(repo), "log", f"-n{int(limit)}", "--oneline"]
    if file_args:
        cmd.extend(["--", *file_args[:4]])
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        return []
    return [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()][:limit]


def build_deep_dossier(
    repo_root: str | Path,
    *,
    project_key: str,
    prompt: str,
    target_hints: tuple[str, ...] | list[str] = (),
    invariants: tuple[str, ...] | list[str] = (),
    trust_profile: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a compact structured engineering dossier for Slice 1."""
    repo = Path(repo_root).expanduser().resolve()
    existing_targets = [
        h for h in target_hints if not h.startswith("/") and (repo / h).exists()
    ]
    recent_commits = _git_recent_commits(repo, target_hints, limit=5) if (repo / ".git").exists() else []
    inv_list = [str(i).strip() for i in invariants if str(i).strip()]
    trust = dict(trust_profile or {"score": 50, "autonomy_mode": "strict"})

    lines = [
        f"Project: {project_key}",
        f"Trust Mode: {trust.get('autonomy_mode', 'strict')} (score={trust.get('score', 50)})",
    ]
    if existing_targets:
        lines.append("Target files: " + ", ".join(existing_targets[:5]))
    if inv_list:
        lines.append("Project invariants:")
        for inv in inv_list[:5]:
            lines.append(f"- {inv}")
    if recent_commits:
        lines.append("Recent commits:")
        for c in recent_commits[:5]:
            lines.append(f"- {c}")

    return {
        "project_key": str(project_key),
        "repo_root": str(repo),
        "existing_targets": existing_targets,
        "recent_commits": recent_commits,
        "invariants": inv_list,
        "trust_profile": trust,
        "summary_text": "\n".join(lines),
    }
