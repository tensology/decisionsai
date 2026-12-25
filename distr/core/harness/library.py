"""Per-domain experience library (Harness² experience-library analogue).

    <root>/<domain>/INDEX.md
    <root>/<domain>/harnesses/<task>/harness.json       full adopted harness tree
    <root>/<domain>/harnesses/<task>/EXPERIENCE.md      cue / lesson / evidence / confidence

Retrieval is by construction: a domain directory only holds same-domain entries; the full tree is
stored, never a summary. Entries require a complete lesson and are checked for verdict leakage.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import contamination, tree as harness_tree

REQUIRED_LESSON = ("cue", "lesson", "evidence")
MAX_ENTRIES_PER_DOMAIN = 200
CONFIDENCE_RANK = {"high": 3, "medium": 2, "low": 1}


def slug(task_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "__", str(task_id)).strip("_") or "task"


def domain_dir(domain: str) -> str:
    return re.sub(r"\s*[/\\]\s*", "__", str(domain)).strip() or "unknown"


def has_experience(lesson: dict[str, Any] | None) -> bool:
    return isinstance(lesson, dict) and all(
        isinstance(lesson.get(key), str) and lesson[key].strip() for key in REQUIRED_LESSON
    )


def library_root_for(root: str | Path) -> Path | None:
    """Resolve the shared per-domain library root for a project; None when the kill switch is off."""
    if str(os.environ.get("DECISIONS_HARNESS_LIBRARY") or "").strip() == "0":
        return None
    explicit = (os.environ.get("DECISIONS_HARNESS_LIBRARY_DIR") or "").strip()
    if explicit:
        return Path(explicit).expanduser().resolve()
    return Path(root).expanduser().resolve() / ".decisions" / "harness" / "library"


def library_enabled() -> bool:
    return str(os.environ.get("DECISIONS_HARNESS_LIBRARY") or "").strip() != "0"


def entry_hash(tree: dict[str, Any], lesson: dict[str, Any]) -> str:
    payload = json.dumps({"tree": tree, "lesson": lesson}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]


class Library:
    def __init__(self, root: str | Path, domain: str):
        self.root = Path(root)
        self.domain = domain
        self.dir = self.root / domain_dir(domain)

    @property
    def index(self) -> Path:
        return self.dir / "INDEX.md"

    def entry_dir(self, task_id: str) -> Path:
        return self.dir / "harnesses" / slug(task_id)

    def exists(self) -> bool:
        return self.index.is_file()

    def entries(self) -> list[str]:
        d = self.dir / "harnesses"
        return sorted(p.name for p in d.iterdir() if p.is_dir()) if d.is_dir() else []

    def read_entry(self, task_id: str) -> dict[str, Any]:
        d = self.entry_dir(task_id)
        return {"dir": str(d), "experience": (d / "EXPERIENCE.md").read_text(encoding="utf-8")
                if (d / "EXPERIENCE.md").is_file() else ""}

    def add(self, task_id: str, harness: dict[str, Any], *, why: str = "",
            label: str = "", run_id: str = "", lesson: dict[str, Any] | None = None) -> Path | None:
        if not has_experience(lesson):
            return None
        contamination.assert_tree_has_no_verdicts(harness, where="library harness")
        contamination.assert_no_verdict_text(str(lesson) + why, where="library experience")
        harness_tree.validate(harness)
        d = self.entry_dir(task_id)
        shutil.rmtree(d, ignore_errors=True)
        d.mkdir(parents=True, exist_ok=True)
        (d / "harness.json").write_text(
            __import__("json").dumps(harness, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        lines = [
            f"# {task_id}", "",
            f"- adopted: `{label}`" + (f"  (run `{run_id}`)" if run_id else ""),
            f"- harness fingerprint: `{harness_tree.fingerprint(harness)}`", "",
        ]
        if why.strip():
            lines += ["## Why this was chosen", why.strip(), ""]
        lines += ["## Transferable lesson"]
        lines += [f"- **{f}**: {str(lesson.get(f)).strip()}" for f in
                  ("cue", "lesson", "evidence", "confidence") if lesson.get(f)]
        (d / "EXPERIENCE.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        manifest = {
            "schema": 1, "task_id": task_id, "domain": self.domain,
            "content_hash": entry_hash(harness, lesson),
            "harness_fingerprint": harness_tree.fingerprint(harness),
            "confidence": str(lesson.get("confidence") or "medium"),
            "label": label, "run_id": run_id,
            "lesson": dict(lesson),
            "adopted_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        }
        (d / "entry.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n",
                                      encoding="utf-8")
        self._enforce_cap()
        self.rebuild_index()
        return d

    def _read_manifest(self, name: str) -> dict[str, Any]:
        try:
            return json.loads((self.dir / "harnesses" / name / "entry.json").read_text(encoding="utf-8"))
        except Exception:
            return {}

    def content_hashes(self) -> set[str]:
        return {m.get("content_hash") for m in (self._read_manifest(n) for n in self.entries())
                if m.get("content_hash")}

    def _enforce_cap(self, max_entries: int | None = None) -> list[str]:
        cap = int(max_entries if max_entries is not None else MAX_ENTRIES_PER_DOMAIN)
        names = self.entries()
        if len(names) <= cap:
            return []
        def rank(name: str):
            m = self._read_manifest(name)
            conf = CONFIDENCE_RANK.get(str(m.get("confidence") or "medium"), 2)
            return (conf, str(m.get("adopted_at") or ""), name)
        ordered = sorted(names, key=rank)
        removed = ordered[: len(names) - cap]
        self.forget(removed)
        return removed


    def rebuild_index(self) -> Path:
        rows = ["# Library — " + self.domain, "",
                "Entries are earlier tasks in this domain whose harness was adopted, with the full "
                "component tree and transferable lesson.", ""]
        names = self.entries()
        if not names:
            rows.append("_(empty — first task in this domain)_")
        for name in names:
            ed = self.dir / "harnesses" / name
            exp = (ed / "EXPERIENCE.md").read_text(encoding="utf-8") if (ed / "EXPERIENCE.md").is_file() else ""
            cue = ""
            for line in exp.splitlines():
                if line.strip().startswith("- **cue**:"):
                    cue = line.split(":", 1)[1].strip()
                    break
            rows += [f"## `harnesses/{name}/`", f"- lesson: `harnesses/{name}/EXPERIENCE.md`"]
            if cue:
                rows.append(f"- cue: {cue}")
            rows.append("")
        self.dir.mkdir(parents=True, exist_ok=True)
        self.index.write_text("\n".join(rows) + "\n", encoding="utf-8")
        return self.index

    def forget(self, task_ids: list[str]) -> None:
        removed = False
        for tid in task_ids:
            d = self.entry_dir(tid)
            if d.is_dir():
                shutil.rmtree(d, ignore_errors=True)
                removed = True
        if removed:
            self.rebuild_index()

    def retain(self, task_ids: list[str]) -> None:
        keep = {slug(tid) for tid in task_ids}
        self.forget([e for e in self.entries() if e not in keep])

    def export_bundle(self, out: str | Path, *, dry_run: bool = False) -> dict[str, Any]:
        entries = []
        for name in self.entries():
            d = self.dir / "harnesses" / name
            try:
                tree = json.loads((d / "harness.json").read_text(encoding="utf-8"))
            except Exception:
                continue
            exp = (d / "EXPERIENCE.md").read_text(encoding="utf-8") if (d / "EXPERIENCE.md").is_file() else ""
            lesson = self._read_manifest(name)
            entries.append({"name": name, "tree": tree, "experience_md": exp,
                            "manifest": lesson})
        bundle = {"schema": 1, "domain": self.domain, "entries": entries}
        target = Path(out)
        if not dry_run:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(bundle, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return {"domain": self.domain, "entries": len(entries), "out": str(target), "dry_run": dry_run}


def export_library(root: str | Path, out: str | Path, *, domain: str | None = None,
                   dry_run: bool = False) -> dict[str, Any]:
    base = Path(root)
    domains = [domain] if domain else sorted(
        p.name for p in base.iterdir() if p.is_dir()) if base.is_dir() else []
    count = sum(len(Library(base, d).entries()) for d in domains)
    target = Path(out)
    if not dry_run:
        target.parent.mkdir(parents=True, exist_ok=True)
        if len(domains) == 1:
            Library(base, domains[0]).export_bundle(target, dry_run=False)
        else:
            payload = {"schema": 1, "domains": {}}
            for d in domains:
                lib = Library(base, d)
                entries = []
                for name in lib.entries():
                    ed = lib.dir / "harnesses" / name
                    try:
                        tree_data = json.loads((ed / "harness.json").read_text(encoding="utf-8"))
                    except Exception:
                        continue
                    exp = (ed / "EXPERIENCE.md").read_text(encoding="utf-8") if (ed / "EXPERIENCE.md").is_file() else ""
                    entries.append({"name": name, "tree": tree_data, "experience_md": exp,
                                    "manifest": lib._read_manifest(name)})
                payload["domains"][d] = {"schema": 1, "domain": d, "entries": entries}
            target.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return {"domains": domains, "entries": count, "out": str(target), "dry_run": dry_run}


def merge_library(source: str | Path, root: str | Path, *, dry_run: bool = False) -> dict[str, Any]:
    """Merge a library bundle (single or multi-domain) or directory into root.

    Identical entries are deduped by content hash; any contaminated entry rejects the whole merge.
    """
    src = Path(source)
    base = Path(root)
    stats = {"added": 0, "duplicates": 0, "rejected": 0, "domains": [], "dry_run": dry_run,
             "source": str(src), "root": str(base)}
    bundles: list[tuple[str, list[dict[str, Any]]]] = []
    if src.is_dir():
        for domain in sorted(p.name for p in src.iterdir() if p.is_dir()):
            lib = Library(src, domain)
            for name in lib.entries():
                d = lib.dir / "harnesses" / name
                try:
                    tree_data = json.loads((d / "harness.json").read_text(encoding="utf-8"))
                except Exception:
                    continue
                exp = (d / "EXPERIENCE.md").read_text(encoding="utf-8") if (d / "EXPERIENCE.md").is_file() else ""
                manifest = lib._read_manifest(name)
                bundles.append((domain, [{"name": name, "tree": tree_data,
                                          "experience_md": exp, "manifest": manifest}]))
    elif src.is_file():
        data = json.loads(src.read_text(encoding="utf-8"))
        if "domains" in data:
            for domain, bundle in (data.get("domains") or {}).items():
                bundles.append((domain, list((bundle or {}).get("entries") or [])))
        else:
            bundles.append((str(data.get("domain") or "unknown"), list(data.get("entries") or [])))
    else:
        raise ValueError(f"merge source not found: {src}")

    # validate contamination before writing anything
    for domain, entries in bundles:
        for e in entries:
            contamination.assert_tree_has_no_verdicts(e.get("tree") or {}, where="merged harness")
            contamination.assert_no_verdict_text(str(e.get("experience_md") or ""),
                                                 where="merged experience")
    for domain, entries in bundles:
        if domain not in stats["domains"]:
            stats["domains"].append(domain)
        lib = Library(base, domain)
        existing = lib.content_hashes()
        for e in entries:
            tree = e.get("tree") or {}
            manifest = e.get("manifest") or {}
            lesson = manifest.get("lesson") if isinstance(manifest.get("lesson"), dict) else {
                "cue": manifest.get("cue") or manifest.get("task_id") or domain,
                "lesson": manifest.get("label") or "merged lesson",
                "evidence": manifest.get("run_id") or manifest.get("domain") or domain,
                "confidence": manifest.get("confidence") or "medium"}
            ch = entry_hash(tree, lesson)
            # also dedupe by manifest content hash
            ch_manifest = manifest.get("content_hash")
            if ch in existing or (ch_manifest and ch_manifest in existing):
                stats["duplicates"] += 1
                continue
            if not dry_run:
                lib.add(str(manifest.get("task_id") or e.get("name") or "merged"), tree,
                        why="merged from library bundle", label=str(manifest.get("label") or "merged"),
                        run_id=str(manifest.get("run_id") or ""), lesson=lesson)
            existing.add(ch)
            stats["added"] += 1
    return stats

