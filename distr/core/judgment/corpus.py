"""Local judgment corpus: structured records of decisions, outcomes and evidence.

Privacy contract (enforced by construction):
  * no raw prompts or documents are stored — only a context digest + hashed features;
  * text is redacted (secrets + emails/phones/ids/paths) before features are extracted;
  * records carry an explicit ``consent`` flag (default ``local_only``);
  * export refuses ``local_only`` records unless explicitly opted in.
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .features import context_digest, extract_features, redact_text

SCHEMA = 1
CONSENT = ("local_only", "export_allowed")
RECORD_KEYS = ("schema", "record_id", "created_at", "kind", "context_digest", "features", "decision",
               "evidence", "outcome", "model", "cost_usd", "consent")
_FORBIDDEN_RAW_KEYS = {"text", "prompt", "query", "document", "message", "content", "args", "body"}


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def judgment_dir() -> Path:
    explicit = (os.environ.get("DECISIONS_JUDGMENT_DIR") or "").strip()
    if explicit:
        return Path(explicit)
    try:
        from distr.core.paths import DB_DIR

        return Path(DB_DIR) / "judgment"
    except Exception:
        return Path(__file__).resolve().parents[3] / "db" / "judgment"


def corpus_path() -> Path:
    return judgment_dir() / "corpus.jsonl"


def _clean_evidence(evidence: Any) -> dict[str, Any]:
    """Evidence metadata only: no raw context keys; strings are redacted and capped."""
    out: dict[str, Any] = {}
    if not isinstance(evidence, dict):
        return out
    forbidden_fragments = ("prompt", "text", "query", "document", "message", "content", "raw", "body", "args")
    for key, value in evidence.items():
        low_key = str(key).lower()
        if low_key in _FORBIDDEN_RAW_KEYS or any(frag in low_key for frag in forbidden_fragments):
            continue
        if isinstance(value, (str, int, float, bool)) or value is None:
            out[str(key)] = redact_text(str(value))[:160] if isinstance(value, str) else value
        elif isinstance(value, (list, tuple)):
            out[str(key)] = [redact_text(str(v))[:80] if isinstance(v, str) else v for v in list(value)[:10]]
        elif isinstance(value, dict):
            out[str(key)] = {"keys": sorted(str(k) for k in value)[:10]}
        else:
            out[str(key)] = redact_text(str(value))[:120]
    return out


def record_judgment(
    *,
    kind: str,
    text_context: str | None = None,
    features: dict[str, int] | None = None,
    decision: Any,
    evidence: dict[str, Any] | None = None,
    outcome: str = "unknown",
    model: str = "local",
    cost_usd: float = 0.0,
    consent: str = "local_only",
) -> dict[str, Any]:
    """Append one judgment record. Raw text is never stored (digest + features only)."""
    if not str(kind or "").strip():
        raise ValueError("judgment kind is required")
    if consent not in CONSENT:
        raise ValueError(f"consent must be one of {CONSENT}")
    if features is None:
        features = extract_features(text_context or "")
    digest = context_digest(kind, features)
    record = {
        "schema": SCHEMA,
        "record_id": f"j-{uuid.uuid4().hex[:12]}",
        "created_at": _now(),
        "kind": str(kind),
        "context_digest": digest,
        "features": features,
        "decision": decision if not isinstance(decision, str) else redact_text(decision)[:160],
        "evidence": _clean_evidence(evidence or {}),
        "outcome": str(outcome or "unknown"),
        "model": str(model or "local"),
        "cost_usd": round(max(0.0, float(cost_usd or 0.0)), 6),
        "consent": consent,
    }
    if any(k in record for k in _FORBIDDEN_RAW_KEYS):
        raise ValueError("raw context keys are forbidden in judgment records")
    path = corpus_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True, separators=(",", ":"), default=str) + "\n")
    return record


def load_corpus(*, kind: str | None = None) -> list[dict[str, Any]]:
    path = corpus_path()
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        if kind and str(row.get("kind")) != kind:
            continue
        rows.append(row)
    return rows


def corpus_stats() -> dict[str, Any]:
    rows = load_corpus()
    by_kind: dict[str, int] = {}
    by_outcome: dict[str, int] = {}
    consent_counts: dict[str, int] = {}
    total_cost = 0.0
    for row in rows:
        by_kind[str(row.get("kind"))] = by_kind.get(str(row.get("kind")), 0) + 1
        by_outcome[str(row.get("outcome"))] = by_outcome.get(str(row.get("outcome")), 0) + 1
        consent_counts[str(row.get("consent"))] = consent_counts.get(str(row.get("consent")), 0) + 1
        total_cost += float(row.get("cost_usd") or 0.0)
    return {
        "path": str(corpus_path()),
        "records": len(rows),
        "by_kind": dict(sorted(by_kind.items())),
        "by_outcome": dict(sorted(by_outcome.items())),
        "consent": dict(sorted(consent_counts.items())),
        "unique_contexts": len({str(r.get("context_digest")) for r in rows}),
        "total_model_cost_usd": round(total_cost, 6),
    }


def export_corpus(dest: str | Path, *, include_local_only: bool = False) -> dict[str, Any]:
    """Export corpus records with explicit consent; ``local_only`` needs an explicit opt-in."""
    rows = load_corpus()
    if not include_local_only:
        rows = [r for r in rows if r.get("consent") == "export_allowed"]
    target = Path(dest)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("".join(json.dumps(r, sort_keys=True, default=str) + "\n" for r in rows), encoding="utf-8")
    return {"exported": len(rows), "path": str(target), "include_local_only": bool(include_local_only)}


# ------------------------------------------------------------------ harvest


def _skill_eval_records(evals_dir: Path | None = None) -> list[dict[str, Any]]:
    from distr.core.skills.evals import EVALS_DIR

    base = Path(evals_dir or EVALS_DIR)
    out: list[dict[str, Any]] = []
    if not base.is_dir():
        return out
    for path in sorted(base.glob("*.json")):
        try:
            case = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        skill = str(case.get("skill_name") or path.stem)
        for item in (case.get("trigger") or {}).get("positive") or []:
            prompt = str(item.get("prompt") or "")
            if prompt:
                out.append({"kind": "skill_route", "text": prompt, "decision": skill,
                            "evidence": {"source": f"skill_eval:{path.stem}", "label_kind": "eval_positive"},
                            "outcome": "gold_label", "model": "human"})
        for item in (case.get("trigger") or {}).get("negative") or []:
            prompt = str(item.get("prompt") or "")
            owner = str(item.get("owner") or "")
            if prompt and owner:
                out.append({"kind": "skill_route", "text": prompt, "decision": owner,
                            "evidence": {"source": f"skill_eval:{path.stem}", "label_kind": "eval_negative_owner"},
                            "outcome": "gold_label", "model": "human"})
    return out


def _weak_skill_label_records(limit_per_skill: int = 1) -> list[dict[str, Any]]:
    from distr.core.skills.federation import federated_catalog, routable_ids

    allowed = routable_ids()
    out: list[dict[str, Any]] = []
    for row in federated_catalog():
        sid = str(row.get("id") or "")
        if sid.lower() not in allowed:
            continue
        desc = " ".join(str(row.get("description") or "").split()[:45])
        text = f"{sid.replace('-', ' ')} {row.get('name') or ''} {desc}".strip()
        if not text:
            continue
        out.append({"kind": "skill_route", "text": text, "decision": sid,
                    "evidence": {"source": "catalog_description", "label_kind": "weak_label"},
                    "outcome": "weak_label", "model": "catalog"})
        if limit_per_skill <= 0:
            break
    return out


def _triage_records(limit: int = 12) -> list[dict[str, Any]]:
    from distr.core.evals.scenarios import TRIAGE_SCENARIOS
    from distr.core.evals.triage import classify_orchestrator_lane

    out: list[dict[str, Any]] = []
    for scenario in TRIAGE_SCENARIOS[:limit]:
        text = str(getattr(scenario, "user_text", "") or "")
        if not text:
            continue
        decision = classify_orchestrator_lane(text)
        expected = str(getattr(scenario, "expected_lane", "") or "")
        out.append({"kind": "triage_lane", "text": text, "decision": decision.lane,
                    "evidence": {"source": f"triage:{getattr(scenario, 'id', '')}"},
                    "outcome": "correct" if not expected or decision.lane == expected else "incorrect",
                    "model": "rules"})
    return out


def harvest_judgments(
    *,
    evals_dir: Path | None = None,
    include_weak_labels: bool = True,
    include_triage: bool = True,
) -> dict[str, Any]:
    """Harvest available judgment sources into the corpus (deduped by kind+digest)."""
    rows = _skill_eval_records(evals_dir)
    if include_weak_labels:
        rows.extend(_weak_skill_label_records())
    if include_triage:
        rows.extend(_triage_records())
    existing = {str(r.get("context_digest")) for r in load_corpus()}
    recorded = 0
    skipped = 0
    for spec in rows:
        features = extract_features(spec["text"])
        digest = context_digest(spec["kind"], features)
        if digest in existing:
            skipped += 1
            continue
        record_judgment(kind=spec["kind"], features=features, decision=spec["decision"],
                        evidence=spec["evidence"], outcome=spec.get("outcome", "unknown"),
                        model=spec.get("model", "local"), consent="local_only")
        existing.add(digest)
        recorded += 1
    return {"candidates": len(rows), "recorded": recorded, "skipped": skipped,
            "stats": corpus_stats()}
