"""Catalog doctor — ontology, hash/lock verification, and trigger-contract lint.

Separate from ``skills/lint.py`` (which validates the shared ``~/.agents/skills``
projection layout) so existing behaviour stays untouched. This module audits the
bundled catalog itself:

  * ontology completeness — category, tier, publisher, source, source_path, hash
  * hash/lock integrity — every locked skill's directory hash matches
    ``skills-lock.json`` (or is recorded as a local override)
  * trigger contract — description carries a "use when" trigger and, where the
    skill has one, a skip condition
  * tool declarations — ``allowed_tools`` reference known agent/MCP tools
  * own-skill quality — DecisionsAI-authored skills carry Red Flags + Verification
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from distr.core.skills.importer import dir_hash, load_lock
from distr.core.skills.registry import parse_frontmatter

# Claude Code re-attaches skills after compaction truncated at 20,000 bytes.
MAX_SKILL_MD_BYTES = 20_000
_LEAKED_DEV_EXACT = {"creation-log.md"}
_LEAKED_DEV_PREFIXES = ("test-pressure-", "pressure-test-")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _known_tool_names() -> set[str]:
    names: set[str] = set()
    try:
        from distr.core.mcp_server.tools import NATIVE_TOOLS

        names |= set(NATIVE_TOOLS)
    except Exception:
        pass
    try:
        from distr.core.agent.tools.registry import get_tool_registry  # type: ignore

        reg = get_tool_registry()
        names |= {r.tool.name for r in reg.iter_records()}
    except Exception:
        pass
    return names


_TRIGGER_HINTS = ("use when", "use at", "use before", "use for", "use this", "use with", "use whenever", "use if")
_SKIP_HINTS = ("skip ", "do not use", "don't use", "not for ")


def _find_leaked_dev_files(skill_dir: Path) -> list[str]:
    leaked: list[str] = []
    for child in sorted(skill_dir.rglob("*")):
        if not child.is_file():
            continue
        name = child.name.lower()
        if name in _LEAKED_DEV_EXACT or any(name.startswith(p) for p in _LEAKED_DEV_PREFIXES):
            leaked.append(child.relative_to(skill_dir).as_posix())
    return leaked


def check_skill_contract(skill_dir: Path, *, skill_id: str, allowed_tools: Iterable[str], known_tools: set[str],
                         own: bool) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    md = skill_dir / "SKILL.md"
    if not md.is_file():
        return [{"skill": skill_id, "check": "missing-skill-md", "severity": "error", "detail": str(skill_dir)}]
    raw_bytes = md.read_bytes()
    if os.environ.get("DECISIONS_SKILLS_SKIP_SIZE_GATE") != "1" and len(raw_bytes) >= MAX_SKILL_MD_BYTES:
        findings.append({
            "skill": skill_id,
            "check": "skill-md-compaction-limit",
            "severity": "error",
            "detail": f"SKILL.md is {len(raw_bytes)} bytes (limit < {MAX_SKILL_MD_BYTES} bytes for compaction survival); move deep material to references/",
        })
    leaked = _find_leaked_dev_files(skill_dir)
    if leaked:
        findings.append({
            "skill": skill_id,
            "check": "leaked-dev-files",
            "severity": "error",
            "detail": ", ".join(leaked[:5]),
        })
    text = raw_bytes.decode("utf-8", errors="replace")
    fm = parse_frontmatter(text) or {}
    desc = " ".join(str(fm.get("description") or "").split()).lower()
    if desc and not any(h in desc for h in _TRIGGER_HINTS):
        findings.append({"skill": skill_id, "check": "desc-no-trigger", "severity": "warn",
                         "detail": "description lacks a 'use when/use for' trigger phrase"})
    if desc and not any(h in desc for h in _SKIP_HINTS):
        findings.append({"skill": skill_id, "check": "desc-no-skip", "severity": "warn",
                         "detail": "description lacks an explicit skip condition"})
    unknown = sorted(t for t in allowed_tools if t and t not in known_tools)
    if unknown:
        findings.append({"skill": skill_id, "check": "unknown-allowed-tools", "severity": "warn",
                         "detail": ", ".join(unknown[:5])})
    if own:
        body = text.lower()
        if "## red flags" not in body:
            findings.append({"skill": skill_id, "check": "own-missing-red-flags", "severity": "warn",
                             "detail": "own skill lacks a '## Red Flags' section"})
        if "## verification" not in body:
            findings.append({"skill": skill_id, "check": "own-missing-verification", "severity": "warn",
                             "detail": "own skill lacks a '## Verification' section"})
    return findings


def catalog_doctor(
    *,
    skills_dir: Path | None = None,
    registry_path: Path | None = None,
    lock_path: Path | None = None,
    check_hashes: bool = True,
    skill_filter: str | None = None,
) -> dict[str, Any]:
    root = Path(__file__).resolve().parents[3]
    skills_dir = Path(skills_dir or root / "skills")
    registry_path = Path(registry_path or skills_dir / "skills_registry.json")
    lock_path = Path(lock_path or root / "skills-lock.json")

    rows: list[dict[str, Any]] = []
    if registry_path.is_file():
        try:
            raw = json.loads(registry_path.read_text(encoding="utf-8"))
            rows = [r for r in raw if isinstance(r, dict)] if isinstance(raw, list) else []
        except Exception:
            rows = []
    lock = load_lock(lock_path)["skills"]
    known_tools = _known_tool_names()

    findings: list[dict[str, Any]] = []
    checked = 0
    for row in rows:
        sid = str(row.get("id") or "").strip()
        if not sid:
            continue
        if skill_filter and skill_filter not in ("all", "*") and skill_filter.lower() not in sid.lower():
            continue
        skill_dir = skills_dir / sid
        if not skill_dir.is_dir():
            # Local projection rows (e.g. ~/.codex/skills/...) still need ontology fields.
            for field in ("category", "tier", "publisher", "source"):
                if not str(row.get(field) or "").strip():
                    findings.append({"skill": sid, "check": f"missing-{field}", "severity": "warn", "detail": ""})
            continue
        checked += 1
        for field in ("category", "tier", "publisher", "source", "source_path", "hash"):
            if not str(row.get(field) or "").strip():
                findings.append({"skill": sid, "check": f"missing-{field}", "severity": "error", "detail": ""})
        allowed = row.get("allowed_tools") or []
        if isinstance(allowed, str):
            allowed = allowed.split()
        own = str(row.get("source") or "").lower() in {"local", "decisionsai"} and str(
            row.get("publisher") or ""
        ).lower() == "decisionsai"
        findings.extend(
            check_skill_contract(skill_dir, skill_id=sid, allowed_tools=allowed, known_tools=known_tools, own=own)
        )
        if check_hashes:
            local_hash = dir_hash(skill_dir)
            lock_entry = lock.get(sid)
            row_hash = str(row.get("hash") or "")
            if row_hash and row_hash != local_hash:
                findings.append({"skill": sid, "check": "hash-mismatch", "severity": "error",
                                 "detail": f"registry={row_hash[:12]} local={local_hash[:12]}"})
            if lock_entry is not None:
                expected = str(lock_entry.get("computedHash") or "")
                if lock_entry.get("localOverrides"):
                    if local_hash == expected and str(lock_entry.get("localHash") or "") != local_hash:
                        findings.append({"skill": sid, "check": "override-drift", "severity": "warn",
                                         "detail": "local override no longer differs from upstream"})
                elif expected and local_hash != expected:
                    findings.append({"skill": sid, "check": "lock-mismatch", "severity": "error",
                                     "detail": f"locked={expected[:12]} local={local_hash[:12]}"})

    errors = sum(1 for f in findings if f["severity"] == "error")
    warnings = sum(1 for f in findings if f["severity"] == "warn")
    counts: dict[str, int] = {}
    for f in findings:
        counts[f["check"]] = counts.get(f["check"], 0) + 1
    return {
        "generated_at": _now(),
        "skills_checked": checked,
        "registry_rows": len(rows),
        "lock_entries": len(lock),
        "errors": errors,
        "warnings": warnings,
        "counts": dict(sorted(counts.items())),
        "findings": findings,
        "passed": errors == 0,
    }


def update_skill(
    skill_id: str,
    *,
    refs_root: Path | None = None,
    skills_dir: Path | None = None,
    registry_path: Path | None = None,
    lock_path: Path | None = None,
) -> dict[str, Any]:
    """Re-import a single locked skill from its recorded source path.

    Refuses to overwrite when the local directory differs from the last locked
    hash (local edits) unless the override marker is removed first.
    """
    root = Path(__file__).resolve().parents[3]
    refs_root = Path(refs_root or root / "references")
    skills_dir = Path(skills_dir or root / "skills")
    registry_path = Path(registry_path or skills_dir / "skills_registry.json")
    lock_path = Path(lock_path or root / "skills-lock.json")

    lock = load_lock(lock_path)
    entry = lock["skills"].get(skill_id)
    if not entry:
        return {"skill": skill_id, "updated": False, "reason": "not-in-lockfile"}
    src = refs_root / str(entry.get("sourcePath") or "")
    if not src.is_dir():
        return {"skill": skill_id, "updated": False, "reason": f"source-missing: {src}"}
    dest = skills_dir / skill_id
    upstream_hash = dir_hash(src)
    local_hash = dir_hash(dest) if dest.is_dir() else ""
    if dest.is_dir() and local_hash != str(entry.get("computedHash") or "") and not entry.get("localOverrides"):
        return {"skill": skill_id, "updated": False, "reason": "local-edits-detected"}

    from distr.core.skills.importer import _copy_skill, _metadata_for_skill

    if dest.exists():
        _copy_skill(src, dest)
    else:
        _copy_skill(src, dest)
    now = _now()
    meta = _metadata_for_skill(skill_id, dest)
    new_hash = dir_hash(dest)
    entry.update(
        {
            "computedHash": upstream_hash,
            "localHash": new_hash,
            "updatedAt": now,
            "localOverrides": False,
        }
    )
    lock_path.write_text(json.dumps(lock, indent=2) + "\n", encoding="utf-8")

    if registry_path.is_file():
        raw = json.loads(registry_path.read_text(encoding="utf-8"))
        rows = raw if isinstance(raw, list) else []
        for row in rows:
            if isinstance(row, dict) and str(row.get("id")) == skill_id:
                row["hash"] = new_hash
                row.setdefault("tier", meta.get("tier") or "atomic")
                row.setdefault("allowed_tools", meta.get("allowed_tools") or [])
        registry_path.write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")
    return {"skill": skill_id, "updated": True, "hash": new_hash, "sourcePath": entry.get("sourcePath")}


def format_doctor(result: dict[str, Any]) -> str:
    lines = [
        "Skills catalog doctor",
        f"  checked: {result['skills_checked']} skills | registry rows: {result['registry_rows']} | "
        f"lock entries: {result['lock_entries']}",
        f"  errors: {result['errors']} | warnings: {result['warnings']}",
    ]
    for check, n in (result.get("counts") or {}).items():
        lines.append(f"    {check:26s} {n}")
    return "\n".join(lines)
