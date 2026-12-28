"""Sub-150ms Zero-Cloud Speculative Voice-to-Action Router for BaseJump Live.

Intercepts 80%+ of everyday desktop voice/text requests locally at $0.00 before waking
Gemini Live or any cloud LLM, while preserving SafetyGate and WindowOnlyGuard invariants:

- Tier 0 (<1 ms): Stop/pause/resume lifecycle intents + ActionRewindStack voice undo.
- Tier 1 (<5 ms): Built-in scroll/navigation shortcuts + AXMenuBarReflex commands.
- Tier 2 (<15 ms): Saved FlightTemplate voice triggers (`run flight <name>`) +
  PointerIntentTracker deictic targeting ("click this", "open here").
- Tier 3 (<40 ms): Speculative pre-resolution + LiveSceneGraph / ScreenIndex unique-target
  matching boosted by CorrectionMemory.
- Escalation: Unresolved or multi-step reasoning requests escalate cleanly to cloud with
  `suggested_media_resolution="MEDIA_RESOLUTION_HIGH"` for active targeting accuracy.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
import statistics
import time
from typing import Any, Callable, Mapping, Optional, Sequence

from distr.core.agent.services.live.pointer_intent import CorrectionMemory, is_deictic_utterance
from distr.core.agent.services.live.scene_graph import ActionRewindStack
from distr.core.safety.stop_intent import match_stop_intent

_POLITE_PREFIX_RE = re.compile(
    r"^(?:(?:please|ok|okay|hey|just|can\s+you|could\s+you|go\s+ahead\s+and)\s+)+",
    re.I,
)
_REWIND_RE = re.compile(
    r"^(?:undo(?:\s+that|\s+last)?|rewind(?:\s+that)?|revert(?:\s+that)?|take\s+that\s+back)[\.\!\?\s]*$",
    re.I,
)
_SCROLL_RE = re.compile(r"^scroll\s+(down|up|left|right)(?:\s+(\d+))?[\.\!\?\s]*$", re.I)
_RUN_FLIGHT_RE = re.compile(r"^(?:run|replay)\s+(?:flight|workflow|template)\s+([a-z0-9 _-]+?)[\.\!\?\s]*$", re.I)
_CLICK_RE = re.compile(
    r"^(?:click|press|tap|select|open|hit)\s+(?:on\s+)?(?:the\s+)?(.+?)[\.\!\?\s]*$",
    re.I,
)

# Typical saved cloud turn cost when handled locally instead of waking Gemini Live / Vision LLM
_ESTIMATED_CLOUD_TURN_USD = 0.015


@dataclass(frozen=True)
class RouteDecision:
    handled_locally: bool
    tier: str  # tier0_lifecycle | tier0_rewind | tier1_instant | tier1_menubar | tier2_flight | tier2_deictic | tier3_scene_graph | cloud_escalate
    step: Optional[dict[str, Any]] = None
    template_name: str = ""
    lifecycle_kind: str = ""
    escalate_to_cloud: bool = False
    suggested_media_resolution: str = ""
    speculative_hit: bool = False
    route_ms: float = 0.0
    reason: str = ""
    confidence: float = 0.0


@dataclass
class _SpeculativeSlot:
    query_norm: str
    scene_revision: int
    target_label: str
    target_role: str
    x: int
    y: int
    created_mono: float


class ZeroCloudRouter:
    """Ordered local fast-path router + speculative pre-resolver for BaseJump Live."""

    def __init__(
        self,
        *,
        rewind_stack: Optional[ActionRewindStack] = None,
        correction_memory: Optional[CorrectionMemory] = None,
        menubar_matcher: Optional[Callable[[str], Optional[dict[str, Any]]]] = None,
        template_lookup: Optional[Callable[[str], Any]] = None,
        pointer_target_provider: Optional[Callable[[], Optional[Mapping[str, Any]]]] = None,
        scene_elements_provider: Optional[Callable[[], Sequence[Mapping[str, Any]]]] = None,
        scene_revision_provider: Optional[Callable[[], int]] = None,
        app_owner_provider: Optional[Callable[[], str]] = None,
    ) -> None:
        self._rewind = rewind_stack or ActionRewindStack()
        self._corrections = correction_memory or CorrectionMemory()
        self._menubar_matcher = menubar_matcher
        self._template_lookup = template_lookup
        self._pointer_target = pointer_target_provider
        self._scene_elements = scene_elements_provider
        self._scene_revision = scene_revision_provider or (lambda: 0)
        self._app_owner = app_owner_provider or (lambda: "")
        self._speculative: Optional[_SpeculativeSlot] = None

        self.total_turns: int = 0
        self.zero_cloud_turns: int = 0
        self.speculative_hits: int = 0
        self._route_latencies_ms: list[float] = []

    @staticmethod
    def _clean(text: str) -> str:
        s = _POLITE_PREFIX_RE.sub("", str(text or "").strip())
        return s.strip()

    def _match_unique_scene_target(self, target_query: str) -> Optional[Mapping[str, Any]]:
        if self._scene_elements is None:
            return None
        elements = list(self._scene_elements() or ())
        if not elements:
            return None
        q_norm = re.sub(r"\s+", " ", target_query.strip().casefold())
        q_stripped = re.sub(r"\s+(?:button|tab|link|item|icon)$", "", q_norm).strip()
        if len(q_stripped) < 2:
            return None

        app_owner = str(self._app_owner() or "")
        exact: list[tuple[float, Mapping[str, Any]]] = []
        partial: list[tuple[float, Mapping[str, Any]]] = []

        for el in elements:
            lbl = str(el.get("label") or el.get("title") or "").strip()
            if not lbl:
                continue
            l_norm = re.sub(r"\s+", " ", lbl.casefold())
            boost = 0.0
            try:
                boost = float(self._corrections.boost_for(app_owner, q_norm, lbl))
            except Exception:
                boost = 0.0
            if l_norm in (q_norm, q_stripped):
                exact.append((1.0 + boost, el))
            elif q_stripped in l_norm:
                partial.append((0.6 + boost, el))

        if len(exact) == 1:
            return exact[0][1]
        if len(exact) > 1:
            exact.sort(key=lambda pair: pair[0], reverse=True)
            if exact[0][0] > exact[1][0] + 0.05:
                return exact[0][1]
            return None  # genuinely ambiguous -> escalate

        if len(partial) == 1:
            return partial[0][1]
        if len(partial) > 1:
            partial.sort(key=lambda pair: pair[0], reverse=True)
            if partial[0][0] > partial[1][0] + 0.15:
                return partial[0][1]
        return None

    def pre_resolve_partial(self, partial_text: str) -> Optional[dict[str, Any]]:
        """Speculatively resolve a target while the user is still speaking (validated by scene_revision)."""
        cleaned = self._clean(partial_text)
        m = _CLICK_RE.match(cleaned)
        if not m:
            return None
        q = m.group(1).strip()
        hit = self._match_unique_scene_target(q)
        if hit is None:
            return None
        rev = int(self._scene_revision())
        slot = _SpeculativeSlot(
            query_norm=q.casefold(),
            scene_revision=rev,
            target_label=str(hit.get("label") or hit.get("title") or q),
            target_role=str(hit.get("role") or "AXButton"),
            x=int(hit.get("x") or 0),
            y=int(hit.get("y") or 0),
            created_mono=time.monotonic(),
        )
        self._speculative = slot
        return {
            "target_label": slot.target_label,
            "scene_revision": slot.scene_revision,
            "x": slot.x,
            "y": slot.y,
        }

    def route(self, text: str) -> RouteDecision:
        """Route a finalized voice or text utterance locally (<150ms, $0) or escalate to cloud."""
        t0 = time.perf_counter()
        self.total_turns += 1
        raw = str(text or "").strip()
        cleaned = self._clean(raw)

        def _done(decision: RouteDecision) -> RouteDecision:
            elapsed = round((time.perf_counter() - t0) * 1000.0, 3)
            self._route_latencies_ms.append(elapsed)
            if decision.handled_locally:
                self.zero_cloud_turns += 1
            if decision.speculative_hit:
                self.speculative_hits += 1
            return RouteDecision(
                handled_locally=decision.handled_locally,
                tier=decision.tier,
                step=decision.step,
                template_name=decision.template_name,
                lifecycle_kind=decision.lifecycle_kind,
                escalate_to_cloud=decision.escalate_to_cloud,
                suggested_media_resolution=decision.suggested_media_resolution,
                speculative_hit=decision.speculative_hit,
                route_ms=elapsed,
                reason=decision.reason,
                confidence=decision.confidence,
            )

        # Tier 0a: Stop / pause / resume / status lifecycle intents
        intent = match_stop_intent(raw)
        if intent is not None:
            return _done(
                RouteDecision(
                    handled_locally=True,
                    tier="tier0_lifecycle",
                    lifecycle_kind=intent.kind,
                    reason=f"lifecycle:{intent.kind}",
                    confidence=1.0,
                )
            )

        # Tier 0b: Instant voice undo / rewind
        if _REWIND_RE.match(cleaned):
            inv = self._rewind.pop_inverse() if hasattr(self._rewind, "pop_inverse") else None
            return _done(
                RouteDecision(
                    handled_locally=True,
                    tier="tier0_rewind",
                    step=inv or {"verb": "press_keys", "keys": "cmd+z"},
                    reason="voice_rewind",
                    confidence=1.0,
                )
            )

        # Tier 1a: Built-in directional scroll
        m_scroll = _SCROLL_RE.match(cleaned)
        if m_scroll:
            direction = m_scroll.group(1).lower()
            amount = int(m_scroll.group(2)) if m_scroll.group(2) else 3
            return _done(
                RouteDecision(
                    handled_locally=True,
                    tier="tier1_instant",
                    step={"verb": "scroll", "direction": direction, "amount": amount},
                    reason=f"instant_scroll:{direction}",
                    confidence=1.0,
                )
            )

        # Tier 1b: AXMenuBar reflex command
        if self._menubar_matcher is not None:
            menu_hit = self._menubar_matcher(cleaned)
            if menu_hit is not None:
                return _done(
                    RouteDecision(
                        handled_locally=True,
                        tier="tier1_menubar",
                        step=dict(menu_hit),
                        reason="menubar_reflex",
                        confidence=0.95,
                    )
                )

        # Tier 2a: Saved zero-secret FlightTemplate voice trigger
        m_flight = _RUN_FLIGHT_RE.match(cleaned)
        if m_flight and self._template_lookup is not None:
            slug = re.sub(r"[^a-z0-9-]+", "-", m_flight.group(1).strip().lower()).strip("-")
            if self._template_lookup(slug) is not None:
                return _done(
                    RouteDecision(
                        handled_locally=True,
                        tier="tier2_flight",
                        template_name=slug,
                        reason=f"saved_flight_template:{slug}",
                        confidence=1.0,
                    )
                )

        # Tier 2b: Deictic pointer targeting ("click this", "open here")
        if is_deictic_utterance(cleaned) and self._pointer_target is not None:
            p_hit = self._pointer_target()
            if p_hit and p_hit.get("label"):
                return _done(
                    RouteDecision(
                        handled_locally=True,
                        tier="tier2_deictic",
                        step={
                            "verb": "click",
                            "target_query": str(p_hit["label"]),
                            "x": int(p_hit.get("x") or 0),
                            "y": int(p_hit.get("y") or 0),
                        },
                        reason=f"deictic_pointer_target:{p_hit['label']}",
                        confidence=0.95,
                    )
                )

        # Tier 3: Speculative cache hit (validated by scene_revision) or live SceneGraph unique hit
        m_click = _CLICK_RE.match(cleaned)
        if m_click:
            q = m_click.group(1).strip()
            q_norm = q.casefold()
            cur_rev = int(self._scene_revision())
            slot = self._speculative
            self._speculative = None
            if (
                slot is not None
                and slot.query_norm == q_norm
                and slot.scene_revision == cur_rev
                and (time.monotonic() - slot.created_mono) <= 5.0
            ):
                return _done(
                    RouteDecision(
                        handled_locally=True,
                        tier="tier3_scene_graph",
                        step={
                            "verb": "click",
                            "target_query": slot.target_label,
                            "x": slot.x,
                            "y": slot.y,
                        },
                        speculative_hit=True,
                        reason=f"speculative_scene_hit:{slot.target_label}",
                        confidence=0.96,
                    )
                )
            hit = self._match_unique_scene_target(q)
            if hit is not None:
                lbl = str(hit.get("label") or hit.get("title") or q)
                return _done(
                    RouteDecision(
                        handled_locally=True,
                        tier="tier3_scene_graph",
                        step={
                            "verb": "click",
                            "target_query": lbl,
                            "x": int(hit.get("x") or 0),
                            "y": int(hit.get("y") or 0),
                        },
                        reason=f"scene_graph_unique:{lbl}",
                        confidence=0.92,
                    )
                )

        # Cloud escalation with active high-resolution targeting hint
        return _done(
            RouteDecision(
                handled_locally=False,
                tier="cloud_escalate",
                escalate_to_cloud=True,
                suggested_media_resolution="MEDIA_RESOLUTION_HIGH",
                reason="requires_cloud_reasoning_or_visual_grounding",
                confidence=0.0,
            )
        )

    def telemetry(self) -> dict[str, Any]:
        pct = round((100.0 * self.zero_cloud_turns) / max(1, self.total_turns), 1)
        med = round(statistics.median(self._route_latencies_ms), 3) if self._route_latencies_ms else 0.0
        return {
            "total_turns": self.total_turns,
            "zero_cloud_turns": self.zero_cloud_turns,
            "zero_cloud_pct": pct,
            "speculative_hits": self.speculative_hits,
            "median_route_ms": med,
            "estimated_saved_usd": round(self.zero_cloud_turns * _ESTIMATED_CLOUD_TURN_USD, 4),
        }
