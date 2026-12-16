"""TypeSafe Jev / OpenRouter Decisions API fast decision backend.

Adapted from Freefall's `decide/jev.py` (MIT) to work with either a direct
TypeSafe API key or DecisionsAI's existing `openrouter_key` (`typesafe/jev-1.14`).
"""

from __future__ import annotations

import base64
import json
import os
import time
from typing import Any, Sequence
from uuid import uuid4

import httpx

from .base import Answer, MalformedDecision, Question


def _build_questions_payload(questions: list[Question]) -> dict[str, dict[str, Any]]:
    items: dict[str, dict[str, Any]] = {}
    for q in questions:
        entry: dict[str, Any] = {"instructions": q.instructions, "type": q.kind}
        if q.kind == "predicate":
            entry["type"] = "noul"
        elif q.kind == "choice":
            if not q.options:
                raise ValueError(f"Choice question {q.name!r} requires non-empty options")
            entry["criteria"] = {opt: opt for opt in q.options}
        else:
            levels = max(2, q.levels or 5)
            entry["criteria"] = {str(i): f"level {i} of {levels - 1}" for i in range(levels)}
        items[q.name] = entry
    return items


def _parse_systemone_reply(
    questions: list[Question],
    reply: Any,
    backend_name: str,
    started_at: float,
) -> list[Answer]:
    table = reply.get("answers") if isinstance(reply, dict) else None
    if not isinstance(table, dict):
        raise MalformedDecision("Decision backend returned no answers object")
    elapsed_ms = (time.perf_counter() - started_at) * 1000.0
    out: list[Answer] = []
    for q in questions:
        row = table.get(q.name)
        if not isinstance(row, dict):
            raise MalformedDecision(f"Missing answer for question {q.name!r}")
        if q.kind == "predicate":
            prob = row.get("noul", row.get("probability"))
            if not isinstance(prob, (int, float)) or not (0.0 <= float(prob) <= 1.0):
                raise MalformedDecision(f"Invalid predicate probability for {q.name!r}")
            out.append(
                Answer(
                    name=q.name,
                    kind="predicate",
                    probability=float(prob),
                    latency_ms=elapsed_ms,
                    backend=backend_name,
                )
            )
        elif q.kind == "choice":
            choice = row.get("choice")
            if not isinstance(choice, str) or (q.options and choice not in q.options):
                raise MalformedDecision(f"Invalid choice answer for {q.name!r}")
            conf = row.get("confidence")
            out.append(
                Answer(
                    name=q.name,
                    kind="choice",
                    choice=choice,
                    confidence=float(conf) if isinstance(conf, (int, float)) else None,
                    latency_ms=elapsed_ms,
                    backend=backend_name,
                )
            )
        else:
            max_score = float(max(2, q.levels or 5) - 1)
            raw_score = row.get("score")
            if not isinstance(raw_score, (int, float)) or not (0.0 <= float(raw_score) <= max_score):
                raise MalformedDecision(f"Invalid score answer for {q.name!r}")
            out.append(
                Answer(
                    name=q.name,
                    kind="score",
                    score=float(raw_score),
                    latency_ms=elapsed_ms,
                    backend=backend_name,
                )
            )
    return out


class JevDecider:
    """Fast typed decision client for TypeSafe System One or OpenRouter `/v1/decisions`."""

    def __init__(
        self,
        model: str = "typesafe/jev-1.14",
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        openrouter: bool = True,
        timeout_s: float = 5.0,
    ):
        self.model = model
        self.api_key = api_key
        self.openrouter = openrouter
        default_base = "https://openrouter.ai/api/v1" if openrouter else "https://api.typesafe.ai/v1"
        self.base_url = (base_url or default_base).rstrip("/")
        self.timeout_s = timeout_s
        self.name = f"openrouter:{model}" if openrouter else f"typesafe:{model}"

    def _resolve_key(self) -> str:
        if self.api_key:
            return self.api_key
        env_var = "OPENROUTER_API_KEY" if self.openrouter else "TYPESAFE_API_KEY"
        val = (os.environ.get(env_var) or "").strip()
        if not val:
            raise RuntimeError(f"Missing API key for {self.name} ({env_var})")
        return val

    async def decide(
        self,
        questions: list[Question],
        *,
        text: str = "",
        images: Sequence[bytes] = (),
        state: dict[str, Any] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> list[Answer]:
        if not questions:
            return []
        key = self._resolve_key()
        started = time.perf_counter()
        evidence: dict[str, Any] = {"text": text, "context": state or {}}
        body: dict[str, Any] = {
            "model": self.model,
            "state": evidence,
            "questions": _build_questions_payload(questions),
        }
        path = "decisions" if self.openrouter else "systemone"
        if self.openrouter:
            body["state"] = [json.dumps(evidence)] + [
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(img).decode("ascii")},
                }
                for img in images
            ]
        elif images:
            assets = {
                str(uuid4()): {
                    "type": "image",
                    "format": "jpg",
                    "data_base64": base64.b64encode(img).decode("ascii"),
                }
                for img in images
            }
            evidence["frames"] = list(assets)
            body["assets"] = assets

        headers = {"Authorization": f"Bearer {key}"}
        if images and not self.openrouter:
            headers["TypeSafe-Danger-Zone-Images"] = "true"

        async with httpx.AsyncClient(timeout=self.timeout_s, transport=transport) as client:
            resp = await client.post(f"{self.base_url}/{path}", json=body, headers=headers)
            if resp.status_code >= 400:
                raise MalformedDecision(f"Decision backend returned HTTP {resp.status_code}")
            try:
                payload = resp.json()
            except ValueError as exc:
                raise MalformedDecision("Decision backend returned non-JSON payload") from exc
            return _parse_systemone_reply(questions, payload, self.name, started)
