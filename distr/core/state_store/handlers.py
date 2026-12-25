"""Live deterministic tool handlers used during replay (outputs compared to recorded digests)."""

from __future__ import annotations

from pathlib import Path
from typing import Any


def h_policy_check(args: dict[str, Any], root: Path) -> dict[str, Any]:
    from distr.core.trust.policy_engine import evaluate, load_engine

    return evaluate(load_engine(), str(args.get("tool") or ""), args.get("args") if isinstance(args.get("args"), dict) else {},
                    mode=str(args.get("mode") or "default"), interactive=args.get("interactive"))


def h_design_lint(args: dict[str, Any], root: Path) -> dict[str, Any]:
    from distr.core.design.lint import lint_text

    path = root / str(args.get("path") or "DESIGN.md")
    return lint_text(path.read_text(encoding="utf-8"))


def h_file_read(args: dict[str, Any], root: Path) -> dict[str, Any]:
    import hashlib

    path = root / str(args.get("path") or "")
    raw = path.read_bytes()
    return {"path": str(args.get("path")), "sha256": hashlib.sha256(raw).hexdigest(),
            "bytes": len(raw), "text": raw.decode("utf-8", errors="replace")}


REPLAY_HANDLERS = {
    "policy.check": h_policy_check,
    "design.lint": h_design_lint,
    "file.read": h_file_read,
}
