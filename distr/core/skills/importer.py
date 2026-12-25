"""Skill catalog importer — Phase 1 of the harness roadmap.

Imports skills from the reference repositories cloned under ``references/`` into
``skills/`` with three hard guarantees:

  * provenance — every skill keeps ``source``, ``sourcePath``, ``commit`` and a
    directory content hash in ``skills/skills-lock.json`` (v2);
  * non-destruction — a locally existing skill is never silently overwritten:
    identical content is adopted, differing content is kept and recorded as a
    local override (``skills/<id>/.decisions-import-override.json``);
  * determinism — the same references + registry produce the same report.

Everything is additive to the existing registry format: rows gain ontology
fields (category, tier, publisher, version, requires, allowed_tools, source_path,
hash) while curated descriptions and tags are preserved.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

from distr.core.skills.registry import parse_frontmatter

# Repo → publisher / category / priority. Lower priority number wins duplicates.
# All paths are relative to the ``references/`` root.
SOURCE_SPECS: tuple[dict[str, Any], ...] = (
    {"repo": "google-skills", "subdir": "skills", "publisher": "google", "category_from_path": True, "priority": 10},
    {"repo": "android-skills", "subdir": "", "publisher": "android", "category_from_path": True, "priority": 20},
    {"repo": "gemini-skills", "subdir": "skills", "publisher": "google-gemini", "category": "ai", "priority": 30},
    {"repo": "stitch-skills", "subdir": "plugins", "publisher": "google-labs-code", "category": "design", "priority": 40},
    {"repo": "googleworkspace-cli", "subdir": "skills", "publisher": "googleworkspace", "category": "workspace", "priority": 50},
    {"repo": "chrome-devtools-mcp", "subdir": "skills", "publisher": "ChromeDevTools", "category": "browser", "priority": 60},
    {"repo": "design-md", "subdir": ".agents/skills", "publisher": "google-labs-code", "category": "design", "priority": 70},
    {"repo": "elephant-goldfish-model", "subdir": "skills", "publisher": "google", "category": "review", "priority": 80},
    {"repo": "conductor", "subdir": "skills", "publisher": "gemini-cli-extensions", "category": "workflow", "priority": 90},
    {"repo": "adk-python", "subdir": ".agents/skills", "publisher": "google", "category": "adk", "priority": 100},
    {"repo": "genmedia-creative-studio", "subdir": "experiments/mcp-genmedia/skills", "publisher": "GoogleCloudPlatform", "category": "media", "priority": 110},
    {"repo": "firebase-tools", "subdir": ".agent/skills", "publisher": "firebase", "category": "firebase", "priority": 120},
    {"repo": "spannercg", "subdir": "plugin/skills", "publisher": "cloudspannerecosystem", "category": "codegraph", "priority": 130},
    {"repo": "addyosmani-agent-skills", "subdir": "skills", "publisher": "addyosmani", "category": "engineering", "priority": 140},
    {"repo": "dart-mcp-server", "subdir": ".agents/skills", "publisher": "dart-lang", "category": "dart", "priority": 150},
    {"repo": "mcp-toolbox", "subdir": "skills", "publisher": "googleapis", "category": "mcp", "priority": 160},
)

SKIP_PATH_PARTS = {
    "node_modules",
    ".git",
    "__pycache__",
    "tests",
    "test",
    "fixtures",
    "contributing",
    "examples",
    "archive",
    "legacy",
    "legacy-command-shims",
    "docs",
}

_HUB_SKILLS = {
    "gws-shared",
    "gws-gmail",
    "gws-calendar",
    "gws-drive",
    "gws-docs",
    "gws-sheets",
    "gws-slides",
    "gws-chat",
    "gws-meet",
    "gws-keep",
    "gws-tasks",
    "gws-people",
    "gws-forms",
    "gws-classroom",
    "gws-script",
    "gws-events",
    "gws-modelarmor",
    "gws-admin-reports",
    "adk-agent-builder",
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def dir_hash(path: Path) -> str:
    """Stable sha256 over a skill directory's relative file paths + contents."""
    digest = hashlib.sha256()
    if not path.is_dir():
        return digest.hexdigest()
    for child in sorted(path.rglob("*"), key=lambda p: p.relative_to(path).as_posix()):
        rel = child.relative_to(path).as_posix()
        if any(part in SKIP_PATH_PARTS for part in child.relative_to(path).parts):
            continue
        if child.is_dir():
            continue
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        try:
            digest.update(child.read_bytes())
        except OSError:
            continue
        digest.update(b"\0")
    return digest.hexdigest()


def classify_tier(skill_id: str, meta: dict[str, Any] | None = None) -> str:
    """Tier ontology: atomic | hub | persona | recipe | workflow."""
    sid = str(skill_id or "").strip().lower()
    meta = meta or {}
    explicit = str(meta.get("tier") or "").strip().lower()
    if explicit in {"atomic", "hub", "persona", "recipe", "workflow"}:
        return explicit
    if sid.startswith(("persona-", "gws-persona")):
        return "persona"
    if sid.startswith("recipe-"):
        return "recipe"
    if sid.startswith("gws-workflow"):
        return "workflow"
    if sid in _HUB_SKILLS or sid.startswith(("gws-gmail-",)):
        return "hub" if sid in _HUB_SKILLS else "atomic"
    return "atomic"


def _normalise_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        parts: list[str] = []
        for item in value:
            parts.extend(str(item).replace(",", " ").split())
        return [p.strip() for p in parts if p.strip()]
    return [p.strip() for p in str(value).replace(",", " ").split() if p.strip()]


@dataclass
class SourceSkill:
    skill_id: str
    path: Path
    repo: str
    source_path: str
    publisher: str
    category: str
    tier: str
    commit: str
    priority: int
    name: str = ""
    description: str = ""
    version: str = ""
    allowed_tools: list[str] = field(default_factory=list)
    requires: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)


def _git_commit(repo_dir: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        out = (proc.stdout or "").strip()
        if proc.returncode == 0 and out:
            return out
    except Exception:
        pass
    head = repo_dir / ".git" / "HEAD"
    try:
        text = head.read_text(encoding="utf-8").strip()
        if text.startswith("ref: "):
            ref = repo_dir / ".git" / text[5:].strip()
            if ref.is_file():
                return ref.read_text(encoding="utf-8").strip()
        return text
    except OSError:
        return ""


def _skill_dirs_under(root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    found: list[Path] = []
    for md in root.rglob("SKILL.md"):
        rel_parts = md.parent.relative_to(root).parts
        if any(part in SKIP_PATH_PARTS for part in rel_parts):
            continue
        found.append(md.parent)
    return sorted(set(found), key=lambda p: p.as_posix().lower())


def _metadata_for_skill(skill_id: str, skill_dir: Path) -> dict[str, Any]:
    skill_md = skill_dir / "SKILL.md"
    try:
        text = skill_md.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    fm = parse_frontmatter(text) or {}
    meta = fm.get("metadata") if isinstance(fm.get("metadata"), dict) else {}
    name = str(fm.get("name") or skill_id).strip()
    description = " ".join(str(fm.get("description") or "").split())
    version = str(meta.get("version") or fm.get("version") or "").strip()
    allowed = _normalise_list(fm.get("allowed-tools") or fm.get("allowed_tools") or meta.get("allowed-tools"))
    requires = _normalise_list(fm.get("requires") or meta.get("requires"))
    return {
        "name": name,
        "description": description,
        "version": version,
        "allowed_tools": allowed,
        "requires": requires,
        "metadata": meta,
        "tier": meta.get("tier"),
    }


def discover(refs_root: Path) -> tuple[list[SourceSkill], list[dict[str, Any]], dict[str, str]]:
    """Discover skills across all reference specs, deduped by id (priority order)."""
    seen: dict[str, SourceSkill] = {}
    skipped: list[dict[str, Any]] = []
    commits: dict[str, str] = {}

    ordered = sorted(SOURCE_SPECS, key=lambda s: int(s.get("priority") or 999))
    for spec in ordered:
        repo = str(spec["repo"])
        repo_dir = refs_root / repo
        if not repo_dir.is_dir():
            skipped.append({"reason": "repo-missing", "repo": repo})
            continue
        commits[repo] = _git_commit(repo_dir)
        root = repo_dir / str(spec.get("subdir") or "")
        for skill_dir in _skill_dirs_under(root):
            skill_id = skill_dir.name
            if not skill_id or skill_id.startswith("."):
                continue
            if skill_id in seen:
                skipped.append(
                    {
                        "reason": "duplicate-id",
                        "id": skill_id,
                        "kept": seen[skill_id].source_path,
                        "dropped": _rel(skill_dir, refs_root),
                    }
                )
                continue
            meta = _metadata_for_skill(skill_id, skill_dir)
            category = str(spec.get("category") or "").strip()
            if spec.get("category_from_path"):
                rel_parts = skill_dir.relative_to(root).parts
                category = rel_parts[0] if len(rel_parts) > 1 else (rel_parts[0] if rel_parts else "general")
            tier = classify_tier(skill_id, meta)
            seen[skill_id] = SourceSkill(
                skill_id=skill_id,
                path=skill_dir,
                repo=repo,
                source_path=_rel(skill_dir, refs_root),
                publisher=str(spec.get("publisher") or repo),
                category=category or "general",
                tier=tier,
                commit=commits[repo],
                priority=int(spec.get("priority") or 999),
                name=meta["name"],
                description=meta["description"],
                version=meta["version"],
                allowed_tools=meta["allowed_tools"],
                requires=meta["requires"],
                metadata=meta["metadata"],
            )
    return sorted(seen.values(), key=lambda s: s.skill_id.lower()), skipped, commits


def _rel(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def _load_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=False) + "\n", encoding="utf-8")


def load_lock(path: Path) -> dict[str, Any]:
    raw = _load_json(path, {})
    skills = raw.get("skills") if isinstance(raw, dict) else None
    if not isinstance(skills, dict):
        skills = {}
    migrated: dict[str, dict[str, Any]] = {}
    for skill_id, entry in skills.items():
        if not isinstance(entry, dict):
            continue
        item = dict(entry)
        # v1 used skillPath/sourceType; keep both keys readable for v2 consumers.
        if "sourcePath" not in item and item.get("skillPath"):
            item["sourcePath"] = item["skillPath"]
        migrated[str(skill_id)] = item
    return {"version": 2, "skills": migrated}


def _copy_skill(src: Path, dest: Path) -> None:
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(
        src,
        dest,
        ignore=shutil.ignore_patterns("__pycache__", "node_modules", ".DS_Store"),
    )


def import_skills(
    *,
    refs_root: Path,
    skills_dir: Path,
    registry_path: Path,
    lock_path: Path,
    report_path: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Import every discovered reference skill into the local catalog."""
    refs_root = Path(refs_root)
    skills_dir = Path(skills_dir)
    registry_path = Path(registry_path)
    lock = load_lock(lock_path)
    lock_skills: dict[str, dict[str, Any]] = lock["skills"]

    discovered, skipped, commits = discover(refs_root)

    registry_raw = _load_json(registry_path, [])
    rows: list[dict[str, Any]] = [r for r in registry_raw if isinstance(r, dict)] if isinstance(registry_raw, list) else []
    by_id: dict[str, dict[str, Any]] = {}
    for row in rows:
        rid = str(row.get("id") or "").strip()
        if rid:
            by_id[rid] = row

    counts = {
        "discovered": len(discovered),
        "imported_new": 0,
        "updated": 0,
        "adopted_identical": 0,
        "kept_local_override": 0,
        "duplicates_skipped": sum(1 for s in skipped if s.get("reason") == "duplicate-id"),
        "repos_missing": sum(1 for s in skipped if s.get("reason") == "repo-missing"),
    }
    overrides: list[dict[str, Any]] = []
    imported: list[str] = []
    now = _now()

    for src in discovered:
        dest = skills_dir / src.skill_id
        upstream_hash = dir_hash(src.path)
        lock_entry = lock_skills.get(src.skill_id)
        row = by_id.get(src.skill_id)
        local_exists = dest.is_dir()

        if not local_exists:
            if not dry_run:
                _copy_skill(src.path, dest)
            outcome = "imported_new"
            counts["imported_new"] += 1
        else:
            local_hash = dir_hash(dest)
            if local_hash == upstream_hash:
                outcome = "adopted_identical"
                counts["adopted_identical"] += 1
            elif lock_entry and str(lock_entry.get("computedHash") or "") == local_hash:
                # Previously imported and untouched since → safe to refresh from upstream.
                if not dry_run:
                    _copy_skill(src.path, dest)
                outcome = "updated"
                counts["updated"] += 1
            else:
                outcome = "kept_local_override"
                counts["kept_local_override"] += 1
                marker = {
                    "skill_id": src.skill_id,
                    "source": src.repo,
                    "sourcePath": src.source_path,
                    "commit": src.commit,
                    "upstreamHash": upstream_hash,
                    "localHash": local_hash,
                    "recordedAt": now,
                }
                overrides.append(marker)
                if not dry_run:
                    try:
                        marker_path = dest / ".decisions-import-override.json"
                        marker_path.write_text(json.dumps(marker, indent=2) + "\n", encoding="utf-8")
                    except OSError:
                        pass

        if not dry_run:
            lock_skills[src.skill_id] = {
                "source": src.repo,
                "sourcePath": src.source_path,
                "commit": src.commit,
                "computedHash": upstream_hash,
                "localHash": dir_hash(dest) if dest.is_dir() else upstream_hash,
                "importedAt": str((lock_entry or {}).get("importedAt") or now),
                "updatedAt": now,
                "category": src.category,
                "tier": src.tier,
                "publisher": src.publisher,
                "localOverrides": outcome == "kept_local_override",
            }
            if outcome == "kept_local_override":
                lock_skills[src.skill_id]["computedHash"] = upstream_hash
                lock_skills[src.skill_id]["localHash"] = dir_hash(dest)

            existing = by_id.get(src.skill_id)
            if existing is None:
                row = {
                    "id": src.skill_id,
                    "name": src.name or src.skill_id,
                    "description": src.description,
                    "path": src.skill_id,
                    "source": src.repo,
                    "editable": True,
                    "tags": [src.category, src.tier],
                }
                rows.append(row)
                by_id[src.skill_id] = row
            else:
                row = existing
            row.setdefault("description", src.description)
            if not str(row.get("description") or "").strip():
                row["description"] = src.description
            for key, value in (
                ("category", src.category),
                ("tier", src.tier),
                ("publisher", src.publisher),
                ("version", src.version or row.get("version") or "1.0.0"),
                ("source", row.get("source") or src.repo),
                ("source_path", f"references/{src.source_path}"),
                ("hash", dir_hash(dest) if dest.is_dir() else upstream_hash),
                ("requires", src.requires or row.get("requires") or []),
                ("allowed_tools", src.allowed_tools or row.get("allowed_tools") or []),
                ("imported_at", row.get("imported_at") or now),
            ):
                if key in {"category", "tier", "publisher", "version", "source_path", "hash", "requires", "allowed_tools"}:
                    row[key] = value
                else:
                    row.setdefault(key, value)
        imported.append(src.skill_id)

    # Backfill ontology for pre-existing local skills (incl. ones not touched above).
    for skill_id, row in by_id.items():
        if not str(row.get("source") or "").strip():
            row["source"] = "local"
        if "editable" not in row:
            row["editable"] = True
        dest = skills_dir / skill_id
        if not dest.is_dir():
            continue
        meta = _metadata_for_skill(skill_id, dest)
        if row.get("autosync_description"):
            if meta.get("description"):
                row["description"] = meta["description"]
                row["name"] = meta.get("name") or row.get("name") or skill_id
            if not dry_run:
                row["hash"] = dir_hash(dest)
        row.setdefault("category", _category_for_local(skill_id, row))
        row.setdefault("tier", classify_tier(skill_id, meta))
        row.setdefault("publisher", "decisionsai")
        row.setdefault("version", meta["version"] or "1.0.0")
        row.setdefault("requires", [])
        row.setdefault("allowed_tools", meta["allowed_tools"])
        if "hash" not in row and not dry_run:
            row["hash"] = dir_hash(dest)
        if "source_path" not in row and not dry_run:
            row["source_path"] = f"skills/{skill_id}/SKILL.md"

    # Unregistered local skill folders → add rows so every folder is catalogued.
    if not dry_run and skills_dir.is_dir():
        for skill_dir in sorted(skills_dir.iterdir(), key=lambda p: p.name.lower()):
            if not skill_dir.is_dir() or skill_dir.name.startswith((".", "_")):
                continue
            if skill_dir.name in by_id:
                continue
            if not (skill_dir / "SKILL.md").is_file():
                continue
            meta = _metadata_for_skill(skill_dir.name, skill_dir)
            row = {
                "id": skill_dir.name,
                "name": meta["name"] or skill_dir.name,
                "description": meta["description"],
                "path": skill_dir.name,
                "source": "local",
                "editable": True,
                "tags": ["local"],
                "category": _category_for_local(skill_dir.name, {}),
                "tier": classify_tier(skill_dir.name, meta),
                "publisher": "decisionsai",
                "version": meta["version"] or "1.0.0",
                "requires": [],
                "allowed_tools": meta["allowed_tools"],
                "source_path": f"skills/{skill_dir.name}/SKILL.md",
                "hash": dir_hash(skill_dir),
                "autosync_description": True,
            }
            rows.append(row)
            by_id[skill_dir.name] = row

    report: dict[str, Any] = {
        "generatedAt": now,
        "dryRun": dry_run,
        "refsRoot": str(refs_root),
        "counts": counts,
        "by_repo": _count_by_source(discovered),
        "commits": commits,
        "overrides": overrides,
        "skipped": skipped,
        "imported": imported,
    }

    if not dry_run:
        rows.sort(key=lambda r: str(r.get("id") or "").lower())
        _write_json(registry_path, rows)
        lock["version"] = 2
        lock["updatedAt"] = now
        lock["skills"] = dict(sorted(lock_skills.items(), key=lambda kv: kv[0].lower()))
        _write_json(lock_path, lock)
        if report_path is not None:
            _write_json(Path(report_path), report)
    return report


def _count_by_source(discovered: Sequence[SourceSkill]) -> dict[str, int]:
    out: dict[str, int] = {}
    for src in discovered:
        out[src.repo] = out.get(src.repo, 0) + 1
    return dict(sorted(out.items()))


_LOCAL_CATEGORY_HINTS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("gemini-api", "gemini-", "agent-platform"), "ai"),
    (("google-cloud", "cloud-", "bigquery", "gke", "alloydb", "firebase"), "cloud"),
    (("ui-", "frontend", "design", "theme", "canvas", "brand", "motion"), "design"),
    (("ln-",), "audit"),
    (("decisions-", "harness"), "harness"),
    (("cutroom", "video", "audio", "pixazo", "yt-dlp", "media"), "media"),
    (("docx", "xlsx", "pptx", "pdf", "doc-"), "documents"),
    (("jev",), "routing"),
)


def _category_for_local(skill_id: str, row: dict[str, Any]) -> str:
    existing = str(row.get("category") or "").strip()
    if existing:
        return existing
    sid = skill_id.lower()
    for prefixes, category in _LOCAL_CATEGORY_HINTS:
        if sid.startswith(prefixes):
            return category
    return "general"


def main(argv: Iterable[str] | None = None) -> int:
    import argparse

    root = Path(__file__).resolve().parents[3]
    parser = argparse.ArgumentParser(description="Import reference skills into the DecisionsAI catalog")
    parser.add_argument("--refs", default=str(root / "references"))
    parser.add_argument("--skills-dir", default=str(root / "skills"))
    parser.add_argument("--registry", default=str(root / "skills" / "skills_registry.json"))
    parser.add_argument("--lock", default=str(root / "skills-lock.json"))
    parser.add_argument("--report", default=str(root / "references" / "_import-report.json"))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--json", dest="as_json", action="store_true")
    args = parser.parse_args(list(argv) if argv is not None else None)

    report = import_skills(
        refs_root=Path(args.refs),
        skills_dir=Path(args.skills_dir),
        registry_path=Path(args.registry),
        lock_path=Path(args.lock),
        report_path=Path(args.report),
        dry_run=args.dry_run,
    )
    if args.as_json:
        print(json.dumps({k: v for k, v in report.items() if k != "imported"}, indent=2))
    else:
        counts = report["counts"]
        print(
            f"import_skills: discovered={counts['discovered']} new={counts['imported_new']} "
            f"updated={counts['updated']} identical={counts['adopted_identical']} "
            f"local_overrides={counts['kept_local_override']} duplicates={counts['duplicates_skipped']} "
            f"repos_missing={counts['repos_missing']}"
        )
        for repo, n in report["by_repo"].items():
            print(f"  {repo:32s} {n}")
        if report["overrides"]:
            print(f"  local overrides kept ({len(report['overrides'])}):")
            for item in report["overrides"][:10]:
                print(f"    {item['skill_id']} ({item['source']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
