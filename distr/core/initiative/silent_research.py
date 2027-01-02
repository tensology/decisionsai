"""Silent background curiosity & read-only web research worker for Initiative.

Runs quietly on a timer under active postures (Standard / Own outcomes) when
``initiative_recommendations`` ("Be my assistant") is enabled. Never announces
that it is searching the web; instead it distills genuinely fresh findings into
``suggestion_store`` so they appear quietly in the "From your assistant" feed
and are ready for arrival check-ins or when the user asks what the assistant
has been thinking about.

Fail-closed throughout: missing provider, offline network, or low-value results
simply return None (silence).
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import Any, Callable, Iterable

logger = logging.getLogger("distr.core.initiative.silent_research")

DEFAULT_RESEARCH_INTERVAL_S = 45 * 60.0  # 45 minutes between silent passes
MIN_RESEARCH_CONFIDENCE = 0.45
SEARCH_TIMEOUT_S = 15.0
LLM_TIMEOUT_S = 45.0

_STATE_LOCK = threading.Lock()
_LAST_RUN_AT: float = 0.0

TOPIC_SYSTEM_PROMPT = """You are a thoughtful, curious collaborator deciding whether there is \
one genuinely useful, timely topic worth quietly researching on the web right now for this person.

Rules:
- Pick ONE specific, concrete search query tied to what they are actively building, exploring, \
or interested in. Never pick generic news or filler.
- Never repeat or rephrase topics already in the recent list or muted kinds.
- If a listed specialist agent's role clearly matches this topic (e.g. Design, UX, Accounting, \
Marketing), set "specialist" to their exact name; otherwise leave "specialist" empty.
- If there is nothing genuinely worth looking up right now, return {"should_research": false}.

Reply with JSON only:
{
  "should_research": true|false,
  "topic": "short topic label",
  "query": "concrete web search query",
  "specialist": "optional matching specialist agent name, or empty string",
  "why": "one short line on why this matters to them"
}"""

DISTILL_SYSTEM_PROMPT = """You just ran a quiet background web search for a colleague. \
Distill the results into ONE genuinely useful, novel observation or creative angle.

Rules:
- 1 to 2 natural spoken sentences, plain language, no bullet points, no headings.
- Never say "I searched the web", "I am an AI", or mention background timers.
- Sound like a sharp peer: "By the way, I noticed..." or "Worth knowing for X: ..."
- If the search results are stale, generic, or unhelpful, return {"worthy": false}.

Reply with JSON only:
{
  "worthy": true|false,
  "confidence": 0.0-1.0,
  "kind": "research-lead",
  "text": "1-2 natural spoken sentences",
  "rubric": {"impact":1-5,"risk":1-5,"cost":1-5,"urgency":1-5,"confidence":1-5}
}"""


def reset_state() -> None:
    """Reset in-memory throttle state (primarily for tests)."""
    global _LAST_RUN_AT
    with _STATE_LOCK:
        _LAST_RUN_AT = 0.0


def _extract_json(raw: str) -> dict[str, Any] | None:
    text = str(raw or "").strip()
    if not text:
        return None
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE).strip()
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except (TypeError, ValueError):
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        parsed = json.loads(text[start : end + 1])
        return parsed if isinstance(parsed, dict) else None
    except (TypeError, ValueError):
        return None


def _collect_curiosity_context(settings: dict[str, Any]) -> str:
    """Gather compact owner profile, active project, recent chats, and desktop digest."""
    parts: list[str] = []
    try:
        from distr.core.initiative.context import ContextAssembler

        owner_ctx = ContextAssembler().build_compact_owner_context(max_chars=700)
        if owner_ctx:
            parts.append(owner_ctx)
    except Exception:
        pass

    try:
        from sqlalchemy import text as sql_text
        from distr.core.db import engine

        with engine.begin() as conn:
            rows = conn.execute(sql_text(
                "SELECT input FROM chats WHERE input IS NOT NULL AND trim(input) != '' "
                "ORDER BY id DESC LIMIT 6"
            )).fetchall()
        recent_inputs = [
            " ".join(str(r[0]).split())[:140]
            for r in rows
            if r and r[0] and len(str(r[0]).strip()) >= 8
        ]
        if recent_inputs:
            parts.append("Recent questions/topics:\n- " + "\n- ".join(recent_inputs[:5]))
    except Exception:
        pass

    try:
        from distr.core.initiative.situation_log import summarise as situation_summary

        digest = situation_summary()
        if digest:
            parts.append("Current desktop context:\n" + digest[:400])
    except Exception:
        pass

    monitored = str(settings.get("initiative_monitored_urls") or "").strip()
    if monitored:
        parts.append(f"Monitored URLs/interests: {monitored[:200]}")

    return "\n\n".join(p for p in parts if p).strip()


def _specialist_roster() -> list[dict[str, Any]]:
    """Return configured non-orchestrator specialist agents with roles."""
    try:
        from distr.core.agent_groups import list_agents

        agents = list_agents() or []
        return [
            a for a in agents
            if isinstance(a, dict)
            and not a.get("is_orchestrator")
            and str(a.get("name") or "").strip()
            and str(a.get("role") or "").strip()
        ]
    except Exception:
        return []


def _match_specialist(name: str, roster: list[dict[str, Any]]) -> dict[str, Any] | None:
    target = str(name or "").strip().lower()
    if not target:
        return None
    for agent in roster:
        if str(agent.get("name") or "").strip().lower() == target:
            return agent
    return None


def _call_llm_json(
    system_prompt: str,
    user_prompt: str,
    settings: dict[str, Any],
    *,
    max_tokens: int = 350,
    timeout_s: float = LLM_TIMEOUT_S,
) -> tuple[dict[str, Any] | None, str, str]:
    """Run a fail-closed JSON completion across resolved LLM candidates."""
    try:
        from distr.core.llm_factory import resolve_llm_candidates
        from distr.core.initiative.planners import _completion_options, _litellm_model
        from distr.core.litellm_utils import litellm_completion

        candidates = resolve_llm_candidates(settings or {})
    except Exception:
        logger.debug("silent_research: could not resolve LLM candidates", exc_info=True)
        return None, "", ""

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    for provider, model in candidates or []:
        try:
            litellm_model = _litellm_model(provider, model, settings or {})
            options = _completion_options(litellm_model)
            options["max_tokens"] = max_tokens
            response = litellm_completion(
                model=litellm_model,
                messages=messages,
                timeout=timeout_s,
                **options,
            )
            raw = response.choices[0].message.content
            parsed = _extract_json(raw)
            if parsed is not None:
                return parsed, str(provider), str(model)
        except Exception as exc:
            logger.debug("silent_research: %s/%s failed (%s)", provider, model, type(exc).__name__)
            continue
    return None, "", ""


def _default_web_search(query: str, max_results: int = 4) -> list[dict[str, str]]:
    """Read-only web search using the installed DuckDuckGo / WebSearchTool backend."""
    q = str(query or "").strip()
    if not q:
        return []
    try:
        from duckduckgo_search import DDGS  # type: ignore

        with DDGS() as ddgs:
            raw_results = list(ddgs.text(q, max_results=max_results) or [])
        cleaned = []
        for r in raw_results[:max_results]:
            if not isinstance(r, dict):
                continue
            cleaned.append({
                "title": str(r.get("title") or "").strip()[:140],
                "href": str(r.get("href") or r.get("url") or "").strip()[:260],
                "body": str(r.get("body") or r.get("snippet") or "").strip()[:300],
            })
        return cleaned
    except Exception:
        logger.debug("silent_research: DDGS search unavailable", exc_info=True)
        return []


def maybe_run_silent_research(
    settings: dict[str, Any],
    *,
    now: float | None = None,
    search_fn: Callable[[str, int], list[dict[str, str]]] | None = None,
    llm_fn: Callable[..., tuple[dict[str, Any] | None, str, str]] | None = None,
    context_text: str | None = None,
) -> dict[str, Any] | None:
    """Run one quiet background research cycle if due and permitted.

    Returns the stored thought dict when a fresh insight is saved, or None.
    Never triggers a notification or interruption directly.
    """
    global _LAST_RUN_AT

    if not bool(settings.get("initiative_recommendations")):
        return None

    from distr.core.initiative.policy import migrate_initiative_level

    level = migrate_initiative_level(str(settings.get("initiative_level") or "operate"))
    if level == "observe":
        return None

    try:
        from distr.core.initiative.value_monitor import _is_quiet_hours

        if _is_quiet_hours(settings):
            return None
    except Exception:
        pass

    current_ts = float(now if now is not None else time.time())
    try:
        interval_s = max(
            300.0,
            float(settings.get("initiative_research_interval_seconds", DEFAULT_RESEARCH_INTERVAL_S)),
        )
    except (TypeError, ValueError):
        interval_s = DEFAULT_RESEARCH_INTERVAL_S

    with _STATE_LOCK:
        if _LAST_RUN_AT > 0.0 and (current_ts - _LAST_RUN_AT) < interval_s:
            return None
        _LAST_RUN_AT = current_ts

    from distr.core.initiative import suggestion_store as store

    if store.is_muted("research-lead"):
        return None

    curiosity_ctx = context_text if context_text is not None else _collect_curiosity_context(settings)
    if not curiosity_ctx:
        return None

    recent_texts = store.recent_texts(limit=12)
    muted_kinds = store.muted_kinds()
    specialists = _specialist_roster()

    topic_prompt_parts = [curiosity_ctx]
    if specialists:
        roster_lines = [
            f"- {a['name']}: {' '.join(str(a.get('role') or '').split())[:140]}"
            for a in specialists[:12]
        ]
        topic_prompt_parts.append("AVAILABLE SPECIALIST AGENTS:\n" + "\n".join(roster_lines))
    if recent_texts:
        topic_prompt_parts.append(
            "ALREADY SURFACED (do not repeat):\n- " + "\n- ".join(t[:180] for t in recent_texts[:8])
        )
    if muted_kinds:
        topic_prompt_parts.append("MUTED KINDS: " + ", ".join(muted_kinds[:10]))
    topic_prompt = "\n\n".join(topic_prompt_parts)

    run_llm = llm_fn or _call_llm_json
    topic_plan, _, _ = run_llm(TOPIC_SYSTEM_PROMPT, topic_prompt, settings, max_tokens=240)
    if not isinstance(topic_plan, dict) or topic_plan.get("should_research") is not True:
        return None

    query = str(topic_plan.get("query") or "").strip()
    topic = str(topic_plan.get("topic") or query).strip()[:80]
    specialist = _match_specialist(str(topic_plan.get("specialist") or ""), specialists)
    if len(query) < 4:
        return None

    run_search = search_fn or _default_web_search
    results = run_search(query, 4) or []
    if not results:
        return None

    formatted_results = "\n".join(
        f"- {r.get('title', '')} ({r.get('href', '')}): {r.get('body', '')}"
        for r in results[:4]
    )
    specialist_prefix = ""
    if specialist:
        spec_role = " ".join(str(specialist.get("role") or "").split())[:180]
        specialist_prefix = (
            f"PERSPECTIVE: You are {specialist['name']} ({spec_role}), reporting one sharp "
            "finding back for the orchestrator and owner.\n"
        )
    distill_prompt = (
        f"{specialist_prefix}"
        f"TOPIC: {topic}\n"
        f"WHY IT MATTERS: {str(topic_plan.get('why') or '').strip()}\n\n"
        f"SEARCH RESULTS:\n{formatted_results}\n\n"
        "Distill ONE fresh, genuinely helpful takeaway. JSON only."
    )
    distilled, provider, model = run_llm(DISTILL_SYSTEM_PROMPT, distill_prompt, settings, max_tokens=320)
    if not isinstance(distilled, dict) or distilled.get("worthy") is not True:
        return None

    text = " ".join(str(distilled.get("text") or "").split())[:400]
    if not text:
        return None
    try:
        confidence = min(max(float(distilled.get("confidence", 0.0)), 0.0), 1.0)
    except (TypeError, ValueError):
        confidence = 0.0
    if confidence < MIN_RESEARCH_CONFIDENCE:
        return None

    kind = "research-lead"
    rubric = distilled.get("rubric") if isinstance(distilled.get("rubric"), dict) else {}
    # Attach compact source provenance inside rubric metadata so chat seeding can reference it.
    meta = dict(rubric)
    meta["topic"] = topic
    meta["sources"] = [r.get("href") for r in results[:3] if r.get("href")]
    if specialist:
        meta["specialist"] = str(specialist["name"])
        meta["specialist_id"] = int(specialist["id"])
        try:
            from distr.core.memory.files import append_agent_memory

            src_str = ", ".join(meta["sources"][:2])
            memo = f"Quiet research ({topic}): {text}" + (f" [{src_str}]" if src_str else "")
            append_agent_memory(int(specialist["id"]), memo[:1200])
        except Exception:
            logger.debug("silent_research: could not append specialist memory", exc_info=True)

    if not store.can_record_suggestion():
        return None
    if not str(text or "").strip():
        return None
    row_id = store.add(
        kind=kind,
        text=text,
        confidence=confidence,
        rubric=meta,
        provider=provider,
        model=model,
    )
    if row_id is None:
        return None
    store.prune()

    logger.info(
        "Initiative silent research stored quiet thought (id=%s, topic=%r, confidence=%.2f)",
        row_id,
        topic,
        confidence,
    )
    return {
        "id": row_id,
        "kind": kind,
        "topic": topic,
        "text": text,
        "confidence": confidence,
        "rubric": meta,
        "provider": provider,
        "model": model,
    }
