"""Train the local judgment model (hashed-feature Naive Bayes skill router).

Local-only: trains from the judgment corpus (gold labels) + weak supervision from the
routable catalog descriptions. Writes ``db/judgment/local_router_model.json``.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .corpus import judgment_dir, load_corpus
from .features import FEATURE_SPACE, extract_features

MODEL_SCHEMA = 1


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def model_path() -> Path:
    return judgment_dir() / "local_router_model.json"


def training_docs(*, evals_dir: Path | None = None) -> list[dict[str, Any]]:
    """Return weighted training documents: {label, features, weight, source}."""
    docs: list[dict[str, Any]] = []
    # 1. catalog weak supervision (name + description) for every routable skill
    try:
        from distr.core.skills.federation import federated_catalog, routable_ids

        allowed = routable_ids()
        for row in federated_catalog():
            sid = str(row.get("id") or "")
            if sid.lower() not in allowed:
                continue
            text = " ".join(str(part) for part in (
                sid.replace("-", " "), row.get("name") or "", " ".join(str(row.get("description") or "").split()[:80]),
                " ".join(str(t) for t in (row.get("tags") or []) if t),
            ) if part).strip()
            if not text:
                continue
            docs.append({"label": sid, "features": extract_features(text), "weight": 1.0,
                         "source": "weak_description"})
    except Exception:
        pass
    # 2. gold labels from the corpus
    for row in load_corpus(kind="skill_route"):
        decision = row.get("decision")
        outcome = str(row.get("outcome") or "")
        if not decision or outcome in {"incorrect", "rejected"}:
            continue
        features = row.get("features") if isinstance(row.get("features"), dict) else {}
        if not features:
            continue
        weight = 3.0 if outcome in {"gold_label", "correct", "accepted"} else 1.5
        docs.append({"label": str(decision), "features": features, "weight": weight,
                     "source": str(row.get("evidence") or {})})
    return docs


def train_router_model(*, save: bool = True) -> dict[str, Any]:
    """Train a TF-IDF hashed-feature centroid router (cosine similarity per skill label)."""
    import math

    docs = training_docs()
    # feature document-frequency across labels (for idf)
    label_features: dict[str, dict[str, float]] = {}
    for doc in docs:
        label = doc["label"]
        weight = float(doc.get("weight") or 1.0)
        counts = label_features.setdefault(label, {})
        for feature, count in (doc["features"] or {}).items():
            counts[feature] = counts.get(feature, 0.0) + float(count) * weight
    n_labels = max(1, len(label_features))
    df: dict[str, int] = {}
    for counts in label_features.values():
        for feature in counts:
            df[feature] = df.get(feature, 0) + 1
    idf = {feature: round(math.log((1.0 + n_labels) / (1.0 + count)) + 1.0, 4) for feature, count in df.items()}
    centroids: dict[str, dict[str, float]] = {}
    for label, counts in label_features.items():
        weighted = {feature: round(idf.get(feature, 1.0) * (1.0 + math.log(value)) if value > 0 else 0.0, 4)
                    for feature, value in counts.items()}
        norm = math.sqrt(sum(w * w for w in weighted.values())) or 1.0
        centroids[label] = {feature: round(w / norm, 5) for feature, w in weighted.items() if w > 0}
    model = {
        "schema": 2,
        "trained_at": _now(),
        "feature_space": FEATURE_SPACE,
        "idf": idf,
        "labels": dict(sorted(centroids.items())),
        "docs": len(docs),
        "gold_docs": sum(1 for d in docs if d.get("source") != "weak_description"),
    }
    if save:
        path = model_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(model, separators=(",", ":"), sort_keys=True) + "\n", encoding="utf-8")
        model["model_path"] = str(path)
    return model


def load_or_train_model(*, refresh: bool = False) -> dict[str, Any]:
    path = model_path()
    if not refresh and path.is_file():
        try:
            model = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(model, dict) and model.get("schema") == 2:
                model["model_path"] = str(path)
                return model
        except Exception:
            pass
    return train_router_model(save=False)
