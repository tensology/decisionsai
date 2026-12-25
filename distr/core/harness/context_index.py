"""Committed context index: links product/tech/workflow docs + DESIGN.md + architecture.

``.decisions/context/index.md`` is generated from ``.decisions/router.md`` and the
canonical context documents; ``.decisions/context/manifest.json`` stores file hashes
so ``trust.context.context_index_freshness`` can detect stale indexes.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

CONTEXT_DIR = Path(".decisions") / "context"
INDEX_FILE = CONTEXT_DIR / "index.md"
MANIFEST_FILE = CONTEXT_DIR / "manifest.json"
SOURCES: tuple[str, ...] = (
    "design/DESIGN.md",
    "AGENTS.md",
    ".decisions/router.md",
    ".decisions/agents.md",
    "docs/development-architecture.md",
    "docs/architecture-budgets.json",
    "docs/trust-kernel-entry-points.md",
    "references/_studies/22-MASTER-PLAN.md",
    "references/_studies/23-PHASE-PLAN.md",
    "policies",
    "tools/registry",
    "skills/skills_registry.json",
    "skills/ecc_proficiency.json",
)
_SKIP_PARTS = {"__pycache__", ".DS_Store"}


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _collect_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for rel in SOURCES:
        target = root / rel
        if target.is_file() and target.name not in _SKIP_PARTS:
            files.append(target)
        elif target.is_dir():
            for child in sorted(target.iterdir(), key=lambda p: p.name):
                if child.is_file() and child.name not in _SKIP_PARTS and child.suffix in {".yaml", ".yml", ".json", ".toml", ".md"}:
                    files.append(child)
    unique: list[Path] = []
    seen: set[str] = set()
    for path in files:
        rel = path.relative_to(root).as_posix()
        if rel not in seen:
            seen.add(rel)
            unique.append(path)
    return unique


def _router_meta(root: Path) -> dict[str, str]:
    meta: dict[str, str] = {}
    router = root / ".decisions" / "router.md"
    if not router.is_file():
        return meta
    for line in router.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if stripped.startswith("- ") and ":" in stripped:
            key, _, value = stripped[2:].partition(":")
            meta[key.strip()] = value.strip()
        elif stripped.startswith("parent:"):
            meta["parent"] = stripped.partition(":")[2].strip()
    return meta


def build_context_index(root: str | Path, *, dry_run: bool = False) -> dict[str, Any]:
    base = Path(root).expanduser().resolve()
    files = _collect_files(base)
    hashes = {p.relative_to(base).as_posix(): _sha256(p) for p in files}
    meta = _router_meta(base)
    lines = [
        "# Context index (generated)",
        "",
        f"- generated_at: {_now()}",
        f"- project: {meta.get('project_id', '?')} · board: {meta.get('kanban_board_id', '?')}",
        f"- folder: `{meta.get('folder', str(base))}`",
        f"- documents: {len(hashes)}",
        "",
        "> Start here. Read the documents for your task, not everything. Regenerate with",
        "> `decisions context index` after architecture/spec changes; freshness is checked by",
        "> `decisions context check` (`trust.context.context_index_freshness`).",
        "",
        "## Context documents",
        "",
        "| document | sha256 |",
        "|---|---|",
    ]
    for rel in sorted(hashes):
        lines.append(f"| `{rel}` | `{hashes[rel][:12]}` |")
    lines += [
        "",
        "## Product / routing",
        "",
        f"- router source: `.decisions/router.md` (project {meta.get('project_id', '?')}, board "
        f"{meta.get('kanban_board_id', '?')}, coding backend {meta.get('coding_backend', '?')})",
        "- agent entry: `AGENTS.md` → `.decisions/agents.md` → `.decisions/router.md`",
        "",
        "## Engineering workflow",
        "",
        f"- policies: `policies/*.toml` ({len([h for h in hashes if h.startswith('policies/')])} files)",
        f"- MCP tool registry: `tools/registry/*.yaml` ({len([h for h in hashes if h.startswith('tools/registry/')])} files)",
        "- workflow rules: design gate (`trust.gate.enforce_design_gate`), mutation tokens "
        "(`trust.mutations`), Goldfish review (`workflow.goldfish`), drift (`workflow.drift`), "
        "revert-by-track (`workflow.revert`)",
        "",
    ]
    index_text = "\n".join(lines)
    manifest = {"schema": 1, "generated_at": _now(), "root": str(base), "files": hashes}
    index_path = base / INDEX_FILE
    manifest_path = base / MANIFEST_FILE
    if not dry_run:
        index_path.parent.mkdir(parents=True, exist_ok=True)
        index_path.write_text(index_text, encoding="utf-8")
        manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return {
        "dry_run": bool(dry_run),
        "index_path": str(index_path),
        "manifest_path": str(manifest_path),
        "files": len(hashes),
        "documents": sorted(hashes),
        "generated_at": manifest["generated_at"],
    }


def check_context_index(root: str | Path) -> dict[str, Any]:
    base = Path(root).expanduser().resolve()
    manifest_path = base / MANIFEST_FILE
    if not manifest_path.is_file():
        return {"ok": False, "reason": "context index manifest missing (run `decisions context index`)",
                "missing": [], "changed": [], "stale": True}
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason": f"manifest unreadable: {exc}", "missing": [], "changed": [], "stale": True}
    stored = manifest.get("files") if isinstance(manifest.get("files"), dict) else {}
    missing: list[str] = []
    changed: list[str] = []
    for rel, digest in stored.items():
        path = base / rel
        if not path.is_file():
            missing.append(rel)
        elif _sha256(path) != digest:
            changed.append(rel)
    # also detect sources that exist now but are not in the manifest
    current = {p.relative_to(base).as_posix() for p in _collect_files(base)}
    extra = sorted(current - set(stored))
    ok = not missing and not changed and not extra
    return {
        "ok": ok,
        "stale": not ok,
        "generated_at": manifest.get("generated_at"),
        "files": len(stored),
        "missing": missing,
        "changed": changed,
        "added_since_index": extra,
    }
