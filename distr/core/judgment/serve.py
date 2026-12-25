"""Serve the local judgment router and evaluate it against the keyword router baseline."""

from __future__ import annotations

import math
from typing import Any

from .benchmark import CLEAN_BENCHMARK, NOISY_BENCHMARK
from .corpus import record_judgment
from .features import FEATURE_SPACE, extract_features
from .train import load_or_train_model, train_router_model

_MODEL_CACHE: dict[str, Any] = {"model": None}


def train_and_save() -> dict[str, Any]:
    model = train_router_model(save=True)
    _MODEL_CACHE["model"] = model
    return {"labels": len(model["labels"]), "docs": model["docs"], "gold_docs": model["gold_docs"],
            "model_path": model.get("model_path"), "trained_at": model["trained_at"]}


class LocalRouter:
    """Local TF-IDF hashed-feature centroid router (zero cloud tokens, ~zero marginal cost)."""

    def __init__(self, model: dict[str, Any] | None = None) -> None:
        if model is None:
            if _MODEL_CACHE["model"] is not None:
                model = _MODEL_CACHE["model"]
            else:
                model = load_or_train_model()
                _MODEL_CACHE["model"] = model
        self.model = model
        self.idf: dict[str, float] = model.get("idf") or {}
        self.centroids: dict[str, dict[str, float]] = model.get("labels") or {}

    def route(self, text: str, *, limit: int = 3) -> list[dict[str, Any]]:
        features = extract_features(text)
        q: dict[str, float] = {}
        for feature, count in features.items():
            q[feature] = (1.0 + math.log(float(count))) * self.idf.get(feature, 1.0)
        norm = math.sqrt(sum(w * w for w in q.values())) or 1.0
        q = {f: w / norm for f, w in q.items()}
        scored: list[tuple[float, str]] = []
        for label, centroid in self.centroids.items():
            score = 0.0
            for feature, weight in q.items():
                c = centroid.get(feature)
                if c:
                    score += weight * c
            scored.append((score, label))
        scored.sort(key=lambda kv: kv[0], reverse=True)
        return [{"id": label, "score": round(score, 4), "why": "local_centroid"}
                for score, label in scored[: max(1, int(limit))]]


def local_route_skills(query: str, *, limit: int = 3) -> list[dict[str, Any]]:
    return LocalRouter().route(query, limit=limit)


def _accuracy(cases: tuple[dict, ...], predictor, *, top_k: int | None = None) -> dict[str, Any]:
    hits = 0
    misses: list[dict[str, Any]] = []
    for case in cases:
        k = int(case.get("top_k") or top_k or 3)
        ids = predictor(case["prompt"], k)
        ok = any(expected in ids for expected in case["expect_any"])
        if ok:
            hits += 1
        else:
            misses.append({"prompt": case["prompt"], "expected": case["expect_any"], "top": ids[:k]})
    return {"cases": len(cases), "hits": hits,
            "accuracy": round(hits / len(cases), 4) if cases else 0.0, "misses": misses[:6]}


def _keyword_predictor(prompt: str, k: int) -> list[str]:
    from distr.core.skills.router import route_skills

    return [h.id for h in route_skills(prompt, limit=k, engine="keyword")]


def evaluate_local_router(
    *,
    clean: tuple[dict, ...] | None = None,
    noisy: tuple[dict, ...] | None = None,
    record_feedback: bool = False,
    refresh: bool = False,
) -> dict[str, Any]:
    """Compare keyword routing vs the local judgment model on clean and noisy benchmarks."""
    model = load_or_train_model(refresh=refresh)
    local = LocalRouter(model)

    def local_predictor(prompt: str, k: int) -> list[str]:
        return [h["id"] for h in local.route(prompt, limit=k)]

    clean_cases = clean or CLEAN_BENCHMARK
    noisy_cases = noisy or NOISY_BENCHMARK
    clean_kw = _accuracy(clean_cases, _keyword_predictor)
    clean_local = _accuracy(clean_cases, local_predictor)
    noisy_kw = _accuracy(noisy_cases, _keyword_predictor)
    noisy_local = _accuracy(noisy_cases, local_predictor)
    if record_feedback:
        for case in noisy_cases:
            preds = local_predictor(case["prompt"], 3)
            ok = any(expected in preds for expected in case["expect_any"])
            record_judgment(kind="skill_route", text_context=case["prompt"],
                            decision=preds[0] if preds else "none",
                            evidence={"source": "local_router_benchmark"},
                            outcome="correct" if ok else "incorrect", model="local_nb", cost_usd=0.0)
    delta = round(noisy_local["accuracy"] - noisy_kw["accuracy"], 4)
    clean_local_delta = round(clean_local["accuracy"] - clean_kw["accuracy"], 4)
    meets_target = bool(noisy_local["accuracy"] >= 0.9 and delta >= 0.10 and clean_local["accuracy"] >= 0.9)
    return {
        "model": {"labels": len(model["labels"]), "docs": model["docs"], "gold_docs": model["gold_docs"]},
        "clean": {"keyword": clean_kw, "local": clean_local, "local_delta": clean_local_delta},
        "noisy": {"keyword": noisy_kw, "local": noisy_local, "delta": delta},
        "meets_target": meets_target,
        "zero_cloud_tokens": True,
    }
