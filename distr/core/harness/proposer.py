"""Model-backed harness proposer using DecisionsAI's product LLM runtime.

This is the default proposer for `decisions harness run` and the MCP/app harness action. It calls
the same `distr.core.llm_factory` provider stack (settings + overrides + multi-provider streaming)
as the rest of the product, records cost/token metadata, and appends a receipt for every model
call. Deterministic edits exist only in test doubles at the `llm_factory` boundary.

Proposal contract: strict JSON `{"accept": bool, "edits": {dotted_component_path: value},
"why": str}` with edits limited to safe harness tree paths; grader/verdict wording is rejected by
the contamination tripwire.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

from . import contamination

ALLOWED_EDIT_PATHS = {
    "tool_guidance.normalize_queries": ("bool",),
    "tool_guidance.router_engine": ("keyword", "local", "hybrid"),
    "memory.context_index": ("bool",),
    "skills.negative_triggers": ("bool",),
    "tool_guidance.graph_first": ("bool",),
    "tool_guidance.design_gate": ("bool",),
    "guardrails.proof_check": ("bool",),
}

SYSTEM_PROMPT = """You improve a coding-agent harness by proposing at most one small invariant edit and
one domain-specific edit to its editable component tree. You see only the task prompt, the current
harness tree subset, and observed execution traces (never expected answers or scoring criteria).
Reply with ONE JSON object and nothing else:
{"accept": true|false, "edits": {"<component.path>": <value>}, "why": "short reason"}
Allowed edit paths and values:
- "tool_guidance.normalize_queries": true|false
- "tool_guidance.router_engine": "keyword"|"local"|"hybrid"
- "memory.context_index": true|false
- "skills.negative_triggers": true|false
- "tool_guidance.graph_first": true|false
- "tool_guidance.design_gate": true|false
- "guardrails.proof_check": true|false
Describe only behavioural reasons observed in the traces; never reference hidden test metadata. If no edit is justified, use accept=false."""


def _json_object(text: str) -> dict[str, Any]:
    """Extract the first JSON object from a model reply (handles code fences / prose)."""
    raw = str(text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z0-9_-]*\n?", "", raw)
        raw = re.sub(r"\n?```$", "", raw).strip()
    try:
        data = json.loads(raw)
    except Exception:
        start = raw.find("{")
        end = raw.rfind("}")
        if start < 0 or end <= start:
            raise ValueError("model reply did not contain a JSON object")
        data = json.loads(raw[start:end + 1])
    if not isinstance(data, dict):
        raise ValueError("model reply JSON must be an object")
    return data


def _validate_edits(edits: Any) -> dict[str, Any]:
    if edits is None:
        return {}
    if not isinstance(edits, dict):
        raise ValueError("edits must be an object")
    clean: dict[str, Any] = {}
    for path, value in edits.items():
        if path not in ALLOWED_EDIT_PATHS:
            raise ValueError(f"edit path {path!r} is not an editable harness path")
        allowed = ALLOWED_EDIT_PATHS[path]
        if path == "tool_guidance.router_engine":
            if value not in allowed:
                raise ValueError(f"router_engine must be one of {allowed}")
        elif not isinstance(value, bool):
            raise ValueError(f"{path} must be a boolean")
        clean[path] = value
    return clean


def _approx_tokens(text: str) -> int:
    return max(1, len(str(text or "")) // 4)


class ModelProposer:
    """Product-integrated proposer: llm_factory stream -> validated JSON -> cost/receipt metadata."""

    def __init__(self, *, settings: dict[str, Any] | None = None,
                 candidates: list[tuple[str, str]] | None = None):
        self._settings = settings
        self._candidates = candidates
        self.calls: list[dict[str, Any]] = []

    def _resolve(self) -> tuple[dict[str, Any], list[tuple[str, str]]]:
        settings = self._settings
        if settings is None:
            from distr.core.settings import load_settings_from_db

            settings = load_settings_from_db()
        candidates = self._candidates
        if candidates is None:
            from distr.core.llm_factory import resolve_llm_candidates

            candidates = resolve_llm_candidates(settings)
        if not candidates:
            raise RuntimeError("no LLM provider/model configured for harness proposer")
        return settings, candidates

    def _stream_text(self, messages: list[dict[str, str]]) -> tuple[str, str, str]:
        from distr.core import llm_factory

        settings, candidates = self._resolve()
        errors: list[str] = []
        for provider, model in candidates:
            try:
                chunks = list(llm_factory.create_stream(provider, model, messages, settings))
                text = "".join(str(c or "") for c in chunks)
                if text.strip():
                    return text, provider, model
                errors.append(f"{provider}/{model}: empty response")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{provider}/{model}: {type(exc).__name__}: {str(exc)[:160]}")
                continue
        raise RuntimeError("all configured providers failed for harness proposer: " + "; ".join(errors))

    def build_messages(self, role: str, task: Any, tree: dict[str, Any],
                       traces: list[dict[str, Any]]) -> list[dict[str, str]]:
        visible_tree = {k: tree.get(k) for k in ("tool_guidance", "memory", "skills")}
        visible_traces = [{k: t.get(k) for k in ("prompt", "query", "engine", "normalize_queries",
                                                 "hits", "top_scores")}
                          for t in (traces or [])]
        user = json.dumps({
            "role": role,
            "task": {"domain": getattr(task, "domain", ""), "prompt": getattr(task, "prompt", "")},
            "current_tree": visible_tree,
            "observed_traces": visible_traces,
        }, sort_keys=True)
        return [{"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user}]

    def propose(self, role: str, task: Any, base: dict[str, Any],
                traces: list[dict[str, Any]]) -> dict[str, Any]:
        messages = self.build_messages(role, task, base, traces)
        t0 = time.time()
        reply, provider, model = self._stream_text(messages)
        latency = round(time.time() - t0, 3)
        data = _json_object(reply)
        accept = bool(data.get("accept", False))
        edits = _validate_edits(data.get("edits") or {})
        why = str(data.get("why") or "").strip()[:500]
        contamination.assert_no_verdict_text(
            json.dumps({"why": why, "edits": edits, "reply": reply}), where=f"{role} model proposal")
        tokens_in = _approx_tokens(json.dumps(messages))
        tokens_out = _approx_tokens(reply)
        cost = 0.0
        try:
            from distr.core.cost_ledger.pricing import estimate_provider_cost_usd

            cost = float(estimate_provider_cost_usd(
                provider=provider, model=model, tokens_in=tokens_in, tokens_out=tokens_out))
        except Exception:
            cost = 0.0
        meta: dict[str, Any] = {
            "provider": provider, "model": model, "role": role,
            "tokens_in": tokens_in, "tokens_out": tokens_out,
            "cost_usd": round(cost, 6), "latency_s": latency,
        }
        try:
            from distr.core.trust.receipts import append_receipt

            row = append_receipt("harness_model_proposal", {
                "provider": provider, "model": model, "role": role,
                "task_id": getattr(task, "task_id", ""), "cost_usd": meta["cost_usd"],
                "tokens_in": tokens_in, "tokens_out": tokens_out})
            meta["receipt_id"] = str((row or {}).get("receipt_id") or "")
        except Exception:
            meta["receipt_id"] = ""
        self.calls.append({**meta, "accept": accept, "edits": edits})
        return {"accept": accept, "edits": edits, "why": why, "_meta": meta}
