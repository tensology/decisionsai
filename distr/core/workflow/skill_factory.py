"""M3 Autonomous Skill Factory: harvest failures → cluster → author → eval gate → promote/reject.

The loop is deterministic and hermetic-testable:

1. **Harvest** — eval failures (skill trigger evals, behaviour failures, optional harvested
   conversation mistakes) become structured failure cases.
2. **Cluster** — cases are grouped by failure mode: ``trigger_miss`` (existing skill failed to
   route), ``false_fire`` (skill fired on a negative prompt), ``missing_skill`` (expected skill
   absent from the catalog). Other failure kinds are left to humans.
3. **Author** — a deterministic author (pluggable ``author_fn`` for a model later) drafts:
   * ``trigger_miss`` → append trigger phrasing to the skill description (SKILL.md + registry)
   * ``false_fire`` → add machine-readable ``negative_triggers`` that demote the skill
   * ``missing_skill`` → scaffold a new atomic skill + its own trigger eval case
4. **Eval gate** — apply the candidate to the workspace, rebuild the router index, re-check the
   cluster's prompts AND run the whole eval suite; require no suite regression. Author and gate
   sessions must differ (no self-approval) and the change is sealed into a verified M2 proof bundle.
5. **Promote or discard** — promote writes the change + hash-chained receipt + canary record;
   discard restores the workspace byte-for-byte and writes a discard receipt.

Run:
    python -m distr.core.workflow.skill_factory --root . --dry-run --json
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

PROJECT_ROOT = Path(__file__).resolve().parents[3]

_STOP = {
    "the", "and", "for", "with", "that", "this", "from", "have", "will", "your", "about", "into",
    "when", "what", "which", "there", "their", "them", "then", "than", "also", "just", "like",
    "please", "using", "used", "make", "should", "would", "could", "need", "want", "some", "more",
    "task", "help", "write", "create", "build", "work", "works", "working", "code", "file", "files",
}
_WS_RE = re.compile(r"[^a-z0-9]+")
NEGATIVE_PROBES = (
    "Summarize the quarterly asteroid telemetry report for the board",
    "Book a haircut appointment for Tuesday afternoon",
)

ACTIVE_MODES = {"trigger_miss", "false_fire", "missing_skill"}


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _slug(value: str, max_len: int = 36) -> str:
    text = _WS_RE.sub("-", str(value or "").lower()).strip("-")
    return (text[:max_len].strip("-") or "skill")


def salient_keywords(text: str, *, limit: int = 5) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in re.findall(r"[A-Za-z0-9_]+", str(text or "")):
        token = raw.lower()
        if len(token) < 4 or token in _STOP or token in seen or token.isdigit():
            continue
        seen.add(token)
        out.append(token)
        if len(out) >= limit:
            break
    return out


# ------------------------------------------------------------------ workspace context


@contextmanager
def skill_workspace(root: str | Path | None = None, *, dry_run: bool = False):
    """Point the catalog/router at a workspace layout: <root>/skills, <root>/skills/skills_registry.json,
    <root>/skills/evals, <root>/.decisions/skills_fts.sqlite (temp file in dry-run)."""
    from distr.core.skills import catalog, router

    base = Path(root or PROJECT_ROOT).expanduser().resolve()
    skills_dir = base / "skills"
    registry_path = skills_dir / "skills_registry.json"
    evals_dir = skills_dir / "evals"
    scratch: str | None = None
    if dry_run:
        scratch = tempfile.mkdtemp(prefix="factory-dry-")
        fts_path = Path(scratch) / "skills_fts.sqlite"
    else:
        fts_path = base / ".decisions" / "skills_fts.sqlite"
    saved = {
        "skills_dir": catalog._SKILLS_DIR,
        "registry": catalog._REGISTRY_FILE,
        "fts_env": os.environ.get("DECISIONS_SKILLS_FTS"),
    }
    catalog._SKILLS_DIR = skills_dir
    catalog._REGISTRY_FILE = registry_path
    os.environ["DECISIONS_SKILLS_FTS"] = str(fts_path)
    catalog.load_registry.cache_clear()
    try:
        yield {"root": base, "skills_dir": skills_dir, "registry_path": registry_path,
               "evals_dir": evals_dir, "fts_path": fts_path}
    finally:
        catalog._SKILLS_DIR = saved["skills_dir"]
        catalog._REGISTRY_FILE = saved["registry"]
        if saved["fts_env"] is None:
            os.environ.pop("DECISIONS_SKILLS_FTS", None)
        else:
            os.environ["DECISIONS_SKILLS_FTS"] = str(saved["fts_env"])
        catalog.load_registry.cache_clear()
        try:
            router.build_index(force=True)
        except Exception:
            pass
        if scratch:
            import shutil as _shutil

            _shutil.rmtree(scratch, ignore_errors=True)


def _load_registry(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    return [r for r in raw if isinstance(r, dict)] if isinstance(raw, list) else []


def _save_registry(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows_sorted = sorted(rows, key=lambda r: str(r.get("id") or "").lower())
    path.write_text(json.dumps(rows_sorted, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _skills_dir_for(root: str | Path | None) -> Path:
    return Path(root or PROJECT_ROOT).expanduser().resolve() / "skills"


def _rewrite_description(skill_dir: Path, new_description: str) -> None:
    """Rewrite the description field in a SKILL.md front matter, keeping the body."""
    import yaml

    md = skill_dir / "SKILL.md"
    text = md.read_text(encoding="utf-8")
    if not text.startswith("---"):
        raise ValueError(f"skill file has no front matter: {md}")
    end = text.find("\n---", 3)
    block = text[3:end].lstrip("\r\n")
    body = text[end + 4:]
    data = yaml.safe_load(block)
    if not isinstance(data, dict):
        raise ValueError(f"unreadable front matter: {md}")
    data["description"] = new_description
    front = yaml.safe_dump(data, sort_keys=False, allow_unicode=True).strip()
    md.write_text(f"---\n{front}\n---\n{body}", encoding="utf-8")


# ------------------------------------------------------------------ harvest + cluster


def classify_case(case: dict[str, Any], known_ids: set[str]) -> str:
    """Map a failure case to a factory cluster mode (or 'other' = excluded)."""
    kind = str(case.get("kind") or "positive").lower()
    skill = str(case.get("skill") or case.get("expected") or "").strip()
    top = [str(x) for x in (case.get("top") or [])]
    if kind == "negative":
        return "false_fire" if skill and skill in top else "other"
    if kind in {"positive", "assertion", "trigger"} and skill:
        if skill.lower() in known_ids:
            return "other" if skill in top else "trigger_miss"
        return "missing_skill"
    return "other"


def harvest_failures(
    *,
    skills_report: dict[str, Any] | None = None,
    behavior_report: dict[str, Any] | None = None,
    extra_cases: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Convert suite reports into factory failure cases."""
    cases: list[dict[str, Any]] = []
    for failure in (skills_report or {}).get("failures") or []:
        if not isinstance(failure, dict):
            continue
        cases.append({
            "id": f"skill-eval:{failure.get('skill')}:{failure.get('kind')}",
            "source": "skill_eval",
            "kind": str(failure.get("kind") or "positive"),
            "skill": failure.get("skill"),
            "prompt": failure.get("prompt") or "",
            "top": failure.get("top") or [],
            "detail": failure.get("detail") or "",
        })
    for outcome in (behavior_report or {}).get("evals") or []:
        if not isinstance(outcome, dict) or outcome.get("pending") or outcome.get("passed"):
            continue
        cases.append({"id": f"behaviour:{outcome.get('id')}", "source": "behaviour",
                      "kind": "behaviour", "prompt": outcome.get("description") or "",
                      "top": [], "detail": "; ".join(outcome.get("failures") or [])})
    for extra in extra_cases or []:
        if isinstance(extra, dict):
            cases.append(dict(extra))
    return cases


def cluster_cases(cases: list[dict[str, Any]], known_ids: set[str] | None = None) -> list[dict[str, Any]]:
    """Group cases into deterministic clusters by (mode, target or prompt-derived slug)."""
    known = {s.lower() for s in (known_ids or set())}
    clusters: dict[str, dict[str, Any]] = {}
    for case in cases:
        mode = classify_case(case, known)
        if mode not in ACTIVE_MODES:
            continue
        skill = str(case.get("skill") or case.get("expected") or "").strip()
        prompt = str(case.get("prompt") or "")
        if mode == "missing_skill":
            key_target = f"auto-{_slug(' '.join(salient_keywords(prompt, limit=3)))}"
            key = f"{mode}:{key_target}"
        else:
            key_target = skill
            key = f"{mode}:{skill}"
        cluster = clusters.setdefault(key, {
            "cluster_id": f"cl-{uuid.uuid5(uuid.NAMESPACE_URL, key).hex[:10]}",
            "mode": mode,
            "target_skill": key_target,
            "cases": [],
            "positive_prompts": [],
            "negative_prompts": [],
        })
        cluster["cases"].append(case)
        if mode == "false_fire":
            if prompt and prompt not in cluster["negative_prompts"]:
                cluster["negative_prompts"].append(prompt)
        elif prompt and prompt not in cluster["positive_prompts"]:
            cluster["positive_prompts"].append(prompt)
    return sorted(clusters.values(), key=lambda c: (c["mode"], c["target_skill"]))


# ------------------------------------------------------------------ authoring


def propose_change(cluster: dict[str, Any], rows: list[dict[str, Any]], skills_dir: Path) -> dict[str, Any]:
    """Draft a concrete change for a cluster (deterministic author; pluggable later)."""
    mode = cluster["mode"]
    target = cluster["target_skill"]
    prompts = cluster.get("positive_prompts") or [c.get("prompt", "") for c in cluster["cases"]]
    keywords = salient_keywords(prompts[0] if prompts else target.replace("-", " "))
    keyword_phrase = " ".join(keywords[:4])
    row = next((r for r in rows if str(r.get("id")) == target), None)

    if mode == "trigger_miss":
        if row is None:
            raise ValueError(f"trigger_miss target missing from registry: {target}")
        base_desc = " ".join(str(row.get("description") or "").split())
        addition = f" Also use when the request mentions {keyword_phrase}."
        new_desc = (base_desc + addition).strip()[:1024]
        return {
            "cluster_id": cluster["cluster_id"], "mode": mode, "target_skill": target,
            "change_type": "edit_description", "skill_id": target, "new_description": new_desc,
            "summary": f"append trigger terms to {target} description: {keyword_phrase}",
        }
    if mode == "false_fire":
        if row is None:
            raise ValueError(f"false_fire target missing from registry: {target}")
        neg_prompt = (cluster.get("negative_prompts") or [""])[0]
        # Prefer negative-prompt keywords that do not appear in the skill's own positive prompts,
        # so the demotion rule cannot break the skill's intended triggers.
        pos_tokens: set[str] = set()
        eval_case_file = skills_dir / "evals" / f"{target}.json"
        if eval_case_file.is_file():
            try:
                case_data = json.loads(eval_case_file.read_text(encoding="utf-8"))
                for item in (case_data.get("trigger") or {}).get("positive") or []:
                    pos_tokens.update(salient_keywords(str(item.get("prompt") or ""), limit=12))
            except Exception:
                pos_tokens = set()
        candidate_kws = salient_keywords(neg_prompt, limit=10)
        non_positive = [k for k in candidate_kws if k not in pos_tokens]
        neg_kws = (non_positive or candidate_kws)[:2]
        phrase = " ".join(neg_kws) or _slug(neg_prompt)
        existing = [str(x) for x in (row.get("negative_triggers") or [])]
        triggers = existing + ([phrase] if phrase not in existing else [])
        return {
            "cluster_id": cluster["cluster_id"], "mode": mode, "target_skill": target,
            "change_type": "negative_trigger", "skill_id": target, "negative_triggers": triggers,
            "summary": f"add negative trigger {phrase!r} to {target}",
        }
    if mode == "missing_skill":
        skill_id = target
        if skill_id.lower() in {str(r.get("id") or "").lower() for r in rows} or (skills_dir / skill_id).is_dir():
            skill_id = f"{skill_id}-{uuid.uuid4().hex[:4]}"
        trigger_phrase = keyword_phrase or skill_id.replace("-", " ")
        description = (
            f"Use when the task is about {trigger_phrase}. "
            f"Skip when the request is unrelated to {trigger_phrase} or names a different domain."
        )
        skill_md = f"""---
name: {skill_id}
description: {description}
metadata:
  tier: atomic
  category: factory
  publisher: decisionsai
  version: "1.0.0"
allowed-tools: decisions_route_skills
---

# {skill_id.replace('-', ' ').title()}

## Overview

Auto-authored skill covering the `{trigger_phrase}` workflow, created by the DecisionsAI skill
factory from a clustering of failures where no catalog skill matched.

## When to Use

- Use when the request is about {trigger_phrase}.
- Skip when the task is unrelated or a different domain.

## Process

1. Confirm the request is about {trigger_phrase}; if not, skip this skill.
2. Apply the standard workflow for {trigger_phrase} and record the outcome.
3. Verify the result and list what was checked.

## Red Flags

- Using this skill for unrelated requests (the skip condition exists for that reason).
- Claiming completion without verification.

## Verification

- The task outcome is verified and the completion note says what was checked.
"""
        eval_case = {
            "skill_name": skill_id,
            "trigger": {
                "positive": [{"prompt": (prompts[0] if prompts else trigger_phrase), "top_k": 3}],
                "negative": [{"prompt": probe, "owner": ""} for probe in NEGATIVE_PROBES],
            },
            "evals": [],
        }
        return {
            "cluster_id": cluster["cluster_id"], "mode": mode, "target_skill": skill_id,
            "change_type": "new_skill", "skill_id": skill_id, "description": description,
            "skill_md": skill_md, "eval_case": eval_case,
            "summary": f"author new skill {skill_id} for {trigger_phrase!r}",
        }
    raise ValueError(f"unsupported cluster mode {mode!r}")


# ------------------------------------------------------------------ gate + promote


def _cluster_prompt_checks(cluster: dict[str, Any], proposal: dict[str, Any]) -> dict[str, Any]:
    """Evaluate the change against the cluster's own prompts (fresh router index)."""
    from distr.core.skills.router import route_skills

    target = proposal["skill_id"]
    cases = cluster["cases"]
    checks: list[dict[str, Any]] = []
    for case in cases:
        prompt = str(case.get("prompt") or "")
        kind = str(case.get("kind") or "positive").lower()
        if not prompt:
            continue
        hits = route_skills(prompt, limit=5)
        ids = [h.id for h in hits]
        if kind == "negative":
            passed = target not in ids[:5]
            checks.append({"prompt": prompt, "kind": "negative", "passed": passed, "top": ids[:3]})
        else:
            passed = target in ids[:3]
            checks.append({"prompt": prompt, "kind": "positive", "passed": passed, "top": ids[:3]})
    # for new skills also ensure the scaffold's own negative probes do not fire the new skill
    if proposal["change_type"] == "new_skill":
        for probe in NEGATIVE_PROBES:
            ids = [h.id for h in route_skills(probe, limit=5)]
            checks.append({"prompt": probe, "kind": "negative", "passed": target not in ids[:5], "top": ids[:3]})
    passed = sum(1 for c in checks if c["passed"])
    return {"checks": checks, "passed": passed, "total": len(checks),
            "accuracy": round(passed / len(checks), 4) if checks else 1.0,
            "ok": bool(checks) and passed == len(checks)}


def _registry_path(root: Path) -> Path:
    return root / "skills" / "skills_registry.json"


def _evals_dir(root: Path) -> Path:
    return root / "skills" / "evals"


def _snapshot_workspace(root: Path, skill_id: str) -> dict[str, Any]:
    skill_dir = root / "skills" / skill_id
    registry = _registry_path(root)
    eval_file = _evals_dir(root) / f"{skill_id}.json"
    snapshot = {
        "skill_existed": skill_dir.is_dir(),
        "skill_md": (skill_dir / "SKILL.md").read_text(encoding="utf-8") if (skill_dir / "SKILL.md").is_file() else None,
        "registry_text": registry.read_text(encoding="utf-8") if registry.is_file() else None,
        "eval_text": eval_file.read_text(encoding="utf-8") if eval_file.is_file() else None,
    }
    return snapshot


def _restore_workspace(root: Path, skill_id: str, snapshot: dict[str, Any]) -> None:
    skill_dir = root / "skills" / skill_id
    registry = _registry_path(root)
    eval_file = _evals_dir(root) / f"{skill_id}.json"
    if snapshot["skill_existed"] and snapshot["skill_md"] is not None:
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text(snapshot["skill_md"], encoding="utf-8")
    else:
        if skill_dir.is_dir():
            shutil.rmtree(skill_dir, ignore_errors=True)
    if snapshot["registry_text"] is not None:
        registry.write_text(snapshot["registry_text"], encoding="utf-8")
    if snapshot["eval_text"] is not None:
        _evals_dir(root).mkdir(parents=True, exist_ok=True)
        eval_file.write_text(snapshot["eval_text"], encoding="utf-8")
    elif eval_file.is_file():
        eval_file.unlink()


def _apply_proposal(root: Path, cluster: dict[str, Any], proposal: dict[str, Any]) -> dict[str, Any]:
    from distr.core.skills.importer import dir_hash

    skills_dir = root / "skills"
    rows = _load_registry(_registry_path(root))
    skill_id = proposal["skill_id"]
    changed_rel_paths: list[str] = []
    if proposal["change_type"] == "new_skill":
        skill_dir = skills_dir / skill_id
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text(proposal["skill_md"], encoding="utf-8")
        rows.append({
            "id": skill_id,
            "name": skill_id,
            "description": proposal["description"],
            "path": skill_id,
            "source": "factory",
            "editable": True,
            "tags": ["factory", "auto-authored"],
            "category": "factory",
            "tier": "atomic",
            "publisher": "decisionsai",
            "version": "1.0.0",
            "requires": [],
            "allowed_tools": ["decisions_route_skills"],
            "source_path": f"skills/{skill_id}/SKILL.md",
            "hash": dir_hash(skill_dir),
            "autosync_description": True,
        })
        eval_file = _evals_dir(root) / f"{skill_id}.json"
        eval_file.parent.mkdir(parents=True, exist_ok=True)
        eval_file.write_text(json.dumps(proposal["eval_case"], indent=2) + "\n", encoding="utf-8")
        changed_rel_paths.append(f"skills/{skill_id}/SKILL.md")
    elif proposal["change_type"] == "edit_description":
        skill_dir = skills_dir / skill_id
        _rewrite_description(skill_dir, proposal["new_description"])
        for row in rows:
            if str(row.get("id")) == skill_id:
                row["description"] = proposal["new_description"]
                row["hash"] = dir_hash(skill_dir)
        changed_rel_paths.append(f"skills/{skill_id}/SKILL.md")
    elif proposal["change_type"] == "negative_trigger":
        for row in rows:
            if str(row.get("id")) == skill_id:
                row["negative_triggers"] = list(proposal["negative_triggers"])
        changed_rel_paths.append("skills/skills_registry.json")
    else:
        raise ValueError(f"unknown change type {proposal['change_type']!r}")
    _save_registry(_registry_path(root), rows)
    from distr.core.skills import catalog, router

    catalog.load_registry.cache_clear()
    router.build_index(force=True)
    return {"changed_paths": changed_rel_paths}


def _proof_for_change(root: Path, proposal: dict[str, Any], change_id: str) -> dict[str, Any]:
    """Seal the change: an immutable change-artifact hash plus any per-skill SKILL.md hash.

    The shared registry file is not claimed directly (later factory cycles mutate it); the
    immutable artifact records exactly what this change applied.
    """
    import hashlib

    from distr.core.trust.proof import build_proof_bundle, claim as make_claim
    from distr.core.trust.receipts import trust_root

    out_dir = trust_root() / "factory_proofs"
    out_dir.mkdir(parents=True, exist_ok=True)
    artifact = {
        "change_id": change_id,
        "skill_id": proposal.get("skill_id"),
        "change_type": proposal.get("change_type"),
        "summary": proposal.get("summary"),
        "changed_paths": list(proposal.get("_changed_paths") or []),
        "new_description": proposal.get("new_description"),
        "negative_triggers": proposal.get("negative_triggers"),
    }
    artifact_path = out_dir / f"{change_id}.artifact.json"
    artifact_path.write_text(json.dumps(artifact, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    claims = [make_claim("file_hash", f"factory change artifact {change_id} is immutable",
                         {"path": str(artifact_path),
                          "sha256": hashlib.sha256(artifact_path.read_bytes()).hexdigest()})]
    for rel in (proposal.get("_changed_paths") or []):
        if rel == "skills/skills_registry.json":
            continue
        path = root / rel
        if path.is_file():
            claims.append(make_claim("file_hash", f"`{rel}` is at the claimed content hash",
                                     {"path": rel, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}))
    return build_proof_bundle(change_id, claims, root=root, out_dir=out_dir)


def _write_change_record(record: dict[str, Any]) -> None:
    from distr.core.trust.receipts import trust_root

    inbox = trust_root() / "factory_changes.jsonl"
    inbox.parent.mkdir(parents=True, exist_ok=True)
    with inbox.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True, default=str) + "\n")
    if record.get("status") == "promoted":
        canary = trust_root() / "factory_canary.jsonl"
        with canary.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"change_id": record["change_id"], "target_skill": record.get("target_skill"),
                                 "status": "canary", "created_at": record.get("created_at")}, sort_keys=True) + "\n")


def factory_metrics() -> dict[str, Any]:
    """Read the factory change ledger (promoted/discarded counts, modes, eval deltas)."""
    try:
        from distr.core.trust.receipts import trust_root

        inbox = trust_root() / "factory_changes.jsonl"
    except Exception:
        return {"changes": 0, "promoted": 0, "discarded": 0, "by_mode": {}, "promoted_rate": None}
    if not inbox.is_file():
        return {"changes": 0, "promoted": 0, "discarded": 0, "by_mode": {}, "promoted_rate": None}
    rows = []
    for line in inbox.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    by_mode: dict[str, int] = {}
    for row in rows:
        by_mode[str(row.get("mode"))] = by_mode.get(str(row.get("mode")), 0) + 1
    promoted = sum(1 for r in rows if r.get("status") == "promoted")
    discarded = sum(1 for r in rows if r.get("status") == "discarded")
    return {"changes": len(rows), "promoted": promoted, "discarded": discarded,
            "by_mode": dict(sorted(by_mode.items())),
            "promoted_rate": round(promoted / len(rows), 4) if rows else None}


def run_factory(
    *,
    root: str | Path | None = None,
    dry_run: bool = False,
    failure_cases: list[dict[str, Any]] | None = None,
    skills_report: dict[str, Any] | None = None,
    behavior_report: dict[str, Any] | None = None,
    author_session: str = "factory-author",
    gate_session: str = "factory-gate",
    max_changes: int = 5,
    author_fn: Callable[[dict[str, Any], list[dict[str, Any]], Path], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run one factory cycle. Returns clusters, per-cluster outcomes and factory metrics."""
    base = Path(root or PROJECT_ROOT).expanduser().resolve()
    from distr.core.skills import evals as skills_evals
    from distr.core.skills.catalog import load_registry

    with skill_workspace(base, dry_run=dry_run) as ws:
        registry_rows = _load_registry(ws["registry_path"])
        known = {str(r.get("id") or "").lower() for r in registry_rows}
        baseline_report = skills_report
        if baseline_report is None:
            baseline_report = skills_evals.run_suite(evals_dir=ws["evals_dir"]) if ws["evals_dir"].is_dir() else {
                "failures": [], "totals": {"positive_total": 0, "negative_total": 0}}
        cases = harvest_failures(skills_report=baseline_report, behavior_report=behavior_report,
                                 extra_cases=failure_cases)
        clusters = cluster_cases(cases, known)
        if dry_run:
            proposals = []
            for cluster in clusters[: max(1, int(max_changes))]:
                try:
                    proposal = propose_change(cluster, registry_rows, ws["skills_dir"])
                    proposals.append({"cluster_id": cluster["cluster_id"], "mode": cluster["mode"],
                                      "target_skill": proposal["skill_id"], "change_type": proposal["change_type"],
                                      "summary": proposal["summary"]})
                except Exception as exc:  # noqa: BLE001
                    proposals.append({"cluster_id": cluster["cluster_id"], "mode": cluster["mode"],
                                      "target_skill": cluster["target_skill"], "error": str(exc)})
            return {
                "suite": "skill_factory", "generated_at": _now(), "root": str(base), "dry_run": True,
                "cases": len(cases), "clusters": [{"cluster_id": c["cluster_id"], "mode": c["mode"],
                                                  "target_skill": c["target_skill"], "cases": len(c["cases"])}
                                                 for c in clusters],
                "proposals": proposals, "changes": [], "metrics": factory_metrics(),
            }

        baseline_failures = len(baseline_report.get("failures") or [])
        changes: list[dict[str, Any]] = []
        for cluster in clusters[: max(1, int(max_changes))]:
            change_id = f"chg-{uuid.uuid4().hex[:10]}"
            try:
                proposal = (author_fn or propose_change)(cluster, registry_rows, ws["skills_dir"])
            except Exception as exc:  # noqa: BLE001
                changes.append({"change_id": change_id, "cluster_id": cluster["cluster_id"],
                                "mode": cluster["mode"], "target_skill": cluster["target_skill"],
                                "status": "discarded", "reason": f"authoring failed: {exc}"})
                continue
            from distr.core.harness.contamination import assert_proposal_clean

            try:
                assert_proposal_clean(proposal)
            except ValueError as exc:
                changes.append({"change_id": change_id, "cluster_id": cluster["cluster_id"],
                                "mode": cluster["mode"], "target_skill": cluster["target_skill"], "status": "discarded",
                                "reason": f"contamination: {exc}", "created_at": _now()})
                continue
            skill_id = proposal["skill_id"]
            snapshot = _snapshot_workspace(base, skill_id)
            before_checks = _cluster_prompt_checks_for_unapplied(cluster, proposal) if False else None
            self_approval = str(author_session).strip() == str(gate_session).strip()
            applied_info: dict[str, Any] = {}
            if not self_approval:
                applied_info = _apply_proposal(base, cluster, proposal)
                proposal["_changed_paths"] = applied_info["changed_paths"]
                registry_rows = _load_registry(ws["registry_path"])
            gate_checks = _cluster_prompt_checks(cluster, proposal) if not self_approval else {
                "checks": [], "passed": 0, "total": 0, "accuracy": 0.0, "ok": False}
            try:
                after_report = skills_evals.run_suite(evals_dir=ws["evals_dir"]) if ws["evals_dir"].is_dir() else {
                    "failures": [], "totals": {}}
            except Exception as exc:  # noqa: BLE001
                after_report = {"failures": [{"error": str(exc)}], "totals": {}}
            after_failures = len(after_report.get("failures") or [])
            no_regression = after_failures <= baseline_failures
            gate_ok = bool(not self_approval and gate_checks["ok"] and no_regression)
            reason = ""
            if self_approval:
                reason = "self_approval_forbidden: author session cannot approve its own change"
            elif not gate_checks["ok"]:
                reason = f"cluster eval gate failed ({gate_checks['passed']}/{gate_checks['total']} checks)"
            elif not no_regression:
                reason = f"eval regression: suite failures {baseline_failures} → {after_failures}"

            proof_result: dict[str, Any] = {}
            if gate_ok:
                proof_bundle = _proof_for_change(base, proposal, change_id)
                from distr.core.trust.proof import verify_proof_bundle

                proof_result = verify_proof_bundle(proof_bundle, root=base, execute=False)
                proof_result["bundle_path"] = proof_bundle.get("bundle_path") or ""
                if not proof_result.get("ok"):
                    gate_ok = False
                    reason = "proof bundle failed verification: " + "; ".join(proof_result.get("unproven") or [])

            if not gate_ok:
                _restore_workspace(base, skill_id, snapshot)
                from distr.core.skills import catalog, router

                catalog.load_registry.cache_clear()
                router.build_index(force=True)
                record = {
                    "change_id": change_id, "cluster_id": cluster["cluster_id"], "mode": cluster["mode"],
                    "target_skill": skill_id, "change_type": proposal["change_type"],
                    "summary": proposal["summary"], "status": "discarded", "reason": reason,
                    "author_session": author_session, "gate_session": gate_session,
                    "gate_checks": {k: gate_checks[k] for k in ("passed", "total", "accuracy", "checks")},
                    "eval_delta": {"suite_failures": {"before": baseline_failures, "after": after_failures}},
                    "created_at": _now(),
                }
                _write_change_record(record)
                receipt_id = ""
                try:
                    from distr.core.trust.receipts import append_receipt

                    row = append_receipt("skill_factory_discarded", {
                        "change_id": change_id, "cluster_id": cluster["cluster_id"], "mode": cluster["mode"],
                        "target_skill": skill_id, "reason": reason, "author_session": author_session,
                        "gate_session": gate_session})
                    receipt_id = str((row or {}).get("receipt_id") or "")
                except Exception:
                    receipt_id = ""
                record["receipt_id"] = receipt_id
                changes.append(record)
                continue

            record = {
                "change_id": change_id, "cluster_id": cluster["cluster_id"], "mode": cluster["mode"],
                "target_skill": skill_id, "change_type": proposal["change_type"],
                "summary": proposal["summary"], "status": "promoted",
                "author_session": author_session, "gate_session": gate_session,
                "gate_checks": {k: gate_checks[k] for k in ("passed", "total", "accuracy", "checks")},
                "eval_delta": {"suite_failures": {"before": baseline_failures, "after": after_failures}},
                "proof_bundle": proof_result.get("bundle_path") or "",
                "proof_bundle_id": proof_result.get("bundle_id"),
                "proof_ok": bool(proof_result.get("ok")),
                "canary_status": "canary",
                "created_at": _now(),
            }
            _write_change_record(record)
            receipt_id = ""
            try:
                from distr.core.trust.receipts import append_receipt

                row = append_receipt("skill_factory_promoted", {
                    "change_id": change_id, "cluster_id": cluster["cluster_id"], "mode": cluster["mode"],
                    "target_skill": skill_id, "change_type": proposal["change_type"],
                    "eval_delta": record["eval_delta"], "author_session": author_session,
                    "gate_session": gate_session, "proof_bundle": record["proof_bundle"],
                    "proof_ok": record["proof_ok"]})
                receipt_id = str((row or {}).get("receipt_id") or "")
            except Exception:
                receipt_id = ""
            record["receipt_id"] = receipt_id
            changes.append(record)
        return {
            "suite": "skill_factory", "generated_at": _now(), "root": str(base), "dry_run": False,
            "cases": len(cases), "baseline_failures": baseline_failures,
            "clusters": [{"cluster_id": c["cluster_id"], "mode": c["mode"],
                          "target_skill": c["target_skill"], "cases": len(c["cases"])} for c in clusters],
            "changes": changes,
            "promoted": sum(1 for c in changes if c["status"] == "promoted"),
            "discarded": sum(1 for c in changes if c["status"] == "discarded"),
            "metrics": factory_metrics(),
        }


def _cluster_prompt_checks_for_unapplied(cluster: dict[str, Any], proposal: dict[str, Any]) -> None:  # pragma: no cover
    return None


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="decisions factory", description="Autonomous Skill Factory")
    sub = parser.add_subparsers(dest="command", required=True)
    p_run = sub.add_parser("run")
    p_run.add_argument("--root", default=".")
    p_run.add_argument("--json", dest="as_json", action="store_true")
    p_run.add_argument("--dry-run", action="store_true")
    p_status = sub.add_parser("status")
    p_status.add_argument("--json", dest="as_json", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "status":
        metrics = factory_metrics()
        if args.as_json:
            print(json.dumps(metrics, default=str))
        else:
            print(f"factory: changes={metrics['changes']} promoted={metrics['promoted']} "
                  f"discarded={metrics['discarded']} by_mode={metrics['by_mode']}")
        return 0
    if args.command == "run":
        report = run_factory(root=args.root, dry_run=args.dry_run)
        if args.as_json:
            print(json.dumps(report, default=str))
        else:
            print(f"factory run: dry_run={report['dry_run']} cases={report['cases']} "
                  f"clusters={len(report['clusters'])} promoted={report.get('promoted', 0)} "
                  f"discarded={report.get('discarded', 0)}")
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
