"""Hybrid Invisible-First, GUI-Fallback Execution Router for DecisionsAI.

Routes user requests across a 4-tier waterfall so DecisionsAI beats pixel-only
desktop agents (OpenAI Skydive, Freefall) on speed and zero-focus-stealing:
1. ``instant`` (<1 ms): deterministic single-step shortcut/scroll/open matcher.
2. ``headless`` (20-150 ms, invisible): native CLI, local API, or MCP tool call
   that accomplishes the task without touching the user's cursor or focus.
3. ``ax_element``: Accessibility ``#N`` element action with stale-target check.
4. ``live_vision``: full-duplex live vision/pixel co-pilot fallback.

Includes a per-task step & USD budget guard so runaway vision loops stop safely.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Any, Literal, Mapping, Sequence

from distr.core.instant_commands import Intent, match_instant
from distr.core.safety.stop_intent import LifecycleIntent, match_stop_intent

ExecutionTier = Literal["instant", "headless", "ax_element", "live_vision"]

_HEADLESS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("git_cli", re.compile(r"\b(git\s+(status|diff|log|pull|push|commit|branch)|pull\s+the\s+(latest\s+)?repo)\b", re.I)),
    ("mail_mcp", re.compile(r"\b(check|search|read|send|draft|list)\s+(my\s+)?(email|emails|gmail|inbox|mail)\b", re.I)),
    ("calendar_mcp", re.compile(r"\b(check|list|create|schedule|add)\s+(a\s+)?(meeting|event|calendar)\b", re.I)),
    ("ticket_api", re.compile(r"\b(create|update|move|list|check)\s+(a\s+)?(ticket|jira|linear|kanban|issue|board)\b", re.I)),
    ("file_cli", re.compile(r"\b(find|grep|search|list|read|edit|run\s+pytest|run\s+tests)\s+", re.I)),
)


@dataclass(frozen=True)
class RouteDecision:
    tier: ExecutionTier
    reason: str
    steals_focus: bool
    instant_intent: Intent | None = None
    headless_capability: str | None = None
    matched_element_id: int | None = None
    lifecycle_intent: LifecycleIntent | None = None


@dataclass
class TaskBudgetGuard:
    """Stops runaway vision/desktop loops before they waste tokens or money."""

    max_steps: int = 25
    max_usd: float = 0.25
    steps_used: int = 0
    usd_spent: float = 0.0
    notes: list[str] = field(default_factory=list)

    def record_step(self, *, cost_usd: float = 0.0, note: str = "") -> None:
        self.steps_used += 1
        self.usd_spent += max(0.0, float(cost_usd))
        if note:
            self.notes.append(note)

    def check(self) -> str | None:
        """Return a stop reason if budget is exhausted, else None."""
        if self.steps_used >= self.max_steps:
            return f"step_budget_exceeded:{self.steps_used}/{self.max_steps}"
        if self.usd_spent >= self.max_usd:
            return f"usd_budget_exceeded:${self.usd_spent:.4f}/${self.max_usd:.2f}"
        return None


def _match_ax_element(text: str, ax_elements: Mapping[int, Mapping[str, Any]] | None) -> int | None:
    if not ax_elements:
        return None
    low = text.strip().lower()
    m = re.match(r"^(?:click|press|tap|select|focus)\s+(?:on\s+)?(?:the\s+)?[\"']?([^\"']+)[\"']?$", low)
    if not m:
        return None
    target = m.group(1).strip()
    if len(target) < 2:
        return None
    for elem_id, el in ax_elements.items():
        for k in ("title", "label", "name", "placeholder"):
            val = str(el.get(k) or "").strip().lower()
            if val and (val == target or target in val):
                return int(elem_id)
    return None


def route_request(
    text: str,
    *,
    app: str | None = None,
    platform: str | None = None,
    available_headless: Sequence[str] | None = None,
    ax_elements: Mapping[int, Mapping[str, Any]] | None = None,
    active_flight_plan: bool = False,
) -> RouteDecision:
    """Choose the fastest, least-disruptive execution tier for ``text``."""
    raw = (text or "").strip()
    if not raw:
        return RouteDecision("live_vision", "empty_request", steals_focus=False)

    # 0. Pre-LLM Flight Plan lifecycle intercept (stop / pause / resume / status in <1ms)
    if active_flight_plan:
        lc = match_stop_intent(raw)
        if lc is not None:
            return RouteDecision(
                tier="instant",
                reason=f"instant_flight_{lc.kind}",
                steals_focus=False,
                lifecycle_intent=lc,
            )

    # 1. Sub-millisecond instant command
    intent = match_instant(raw, app=app, platform=platform)
    if intent is not None:
        return RouteDecision(
            tier="instant",
            reason=f"instant_{intent.kind}",
            steals_focus=intent.kind not in ("open",),
            instant_intent=intent,
        )

    # 2. Invisible headless CLI / MCP / API path (zero cursor or focus stealing)
    allowed_caps = set(available_headless) if available_headless is not None else None
    for cap, rx in _HEADLESS_PATTERNS:
        if allowed_caps is not None and cap not in allowed_caps:
            continue
        if rx.search(raw):
            return RouteDecision(
                tier="headless",
                reason=f"headless_{cap}",
                steals_focus=False,
                headless_capability=cap,
            )

    # 3. Accessibility #N element action
    elem_id = _match_ax_element(raw, ax_elements)
    if elem_id is not None:
        return RouteDecision(
            tier="ax_element",
            reason="ax_direct_element_match",
            steals_focus=False,
            matched_element_id=elem_id,
        )

    # 4. Full-duplex live vision / pixel co-pilot fallback
    return RouteDecision(
        tier="live_vision",
        reason="requires_visual_reasoning",
        steals_focus=True,
    )
