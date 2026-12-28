"""Basejump Flight Plan lifecycle manager, reactive ECA runner, and unified stop bus.

Owns starting, pausing, resuming, and stopping long-running multi-step desktop
missions (e.g., "watch Antigravity/Codex, work through threads, and carry on").
Every emergency stop path -- Double-Escape (Esc x2), natural voice/chat stop
phrases ("stop doing what you're doing"), physical foreground takeover, or HUD
Stop -- converges on ``FlightPlanManager.stop_all(reason=...)``.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import logging
import re
import threading
import time
from typing import Any, Callable, Literal, Mapping, Optional, Sequence
import uuid

from distr.core.execution_router import TaskBudgetGuard
from distr.core.safety.acting_lease import desktop_acting_lease
from distr.core.safety.stop_intent import LifecycleIntent, match_stop_intent
from distr.core.agent.services.live.flight_template_recorder import (
    FlightTemplate,
    FlightTemplateLesson,
    FlightTemplateReplayer,
    ReplayResult,
)
from distr.core.agent.services.live.watchers import (
    AXWindowWatcher,
    BaseWatcher,
    IdleWatcher,
    TranscriptTailWatcher,
    WatchEvent,
)

logger = logging.getLogger(__name__)

AutonomyLevel = Literal["L1_watch", "L2_copilot", "L3_autopilot", "L4_shadow"]
FlightPlanState = Literal["armed", "running", "paused", "stopping", "stopped", "completed", "failed"]

ACTIVE_STATES: frozenset[str] = frozenset({"armed", "running", "paused"})


@dataclass
class FlightWatcherSpec:
    kind: Literal["transcript_tail", "idle_timeout", "ax_mutation"]
    source_id: str = ""
    paths: list[str] = field(default_factory=list)
    idle_seconds: float = 30.0
    pid: Optional[int] = None
    poll_interval_s: float = 0.25
    from_end: bool = True

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "FlightWatcherSpec":
        kind = str(raw.get("kind") or "idle_timeout").strip().lower()
        if kind not in ("transcript_tail", "idle_timeout", "ax_mutation"):
            raise ValueError(f"Unsupported watcher kind: {kind!r}")
        return cls(
            kind=kind,  # type: ignore[arg-type]
            source_id=str(raw.get("source_id") or f"{kind}-{uuid.uuid4().hex[:6]}"),
            paths=[str(p) for p in (raw.get("paths") or []) if str(p).strip()],
            idle_seconds=float(raw.get("idle_seconds") or 30.0),
            pid=int(raw["pid"]) if raw.get("pid") is not None else None,
            poll_interval_s=float(raw.get("poll_interval_s") or 0.25),
            from_end=bool(raw.get("from_end", True)),
        )


@dataclass
class FlightRuleSpec:
    rule_id: str
    on_event: str  # transcript_delta | ax_mutation | idle_timeout | any
    signal_match: str = ""  # e.g. "turn_complete", "approval_needed", "error"
    pattern: str = ""  # optional regex matched against event payload line/text
    steps: list[dict[str, Any]] = field(default_factory=list)
    escalate: bool = False
    note: str = ""

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any], *, idx: int = 0) -> "FlightRuleSpec":
        return cls(
            rule_id=str(raw.get("rule_id") or f"rule-{idx + 1}"),
            on_event=str(raw.get("on_event") or "any").strip().lower(),
            signal_match=str(raw.get("signal_match") or "").strip().lower(),
            pattern=str(raw.get("pattern") or ""),
            steps=[dict(s) for s in (raw.get("steps") or []) if isinstance(s, Mapping)],
            escalate=bool(raw.get("escalate", False)),
            note=str(raw.get("note") or ""),
        )

    def matches(self, event: WatchEvent) -> bool:
        if self.on_event not in ("any", "*", event.kind):
            return False
        if self.signal_match:
            ev_sig = str(event.payload.get("signal") or "").strip().lower()
            if ev_sig != self.signal_match:
                return False
        if self.pattern:
            haystack = str(event.payload.get("line") or event.payload.get("text") or event.payload)
            try:
                if not re.search(self.pattern, haystack, re.IGNORECASE):
                    return False
            except re.error:
                if self.pattern.lower() not in haystack.lower():
                    return False
        return True


@dataclass
class FlightPlanSpec:
    title: str
    goal: dict[str, Any]
    plan_id: str = field(default_factory=lambda: f"flight-{uuid.uuid4().hex[:8]}")
    autonomy_level: AutonomyLevel = "L2_copilot"
    background_only: bool = True
    watchers: list[FlightWatcherSpec] = field(default_factory=list)
    rules: list[FlightRuleSpec] = field(default_factory=list)
    max_steps: int = 50
    max_usd: float = 0.50
    max_duration_s: float = 1800.0
    prohibited_actions: list[str] = field(default_factory=list)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "FlightPlanSpec":
        title = str(raw.get("title") or "Untitled Flight Plan").strip()
        goal = dict(raw.get("goal") or {})
        if not goal:
            goal = {
                "verb": "collaborate",
                "target": title,
                "success_condition": f"Complete flight plan: {title}",
                "prohibited_actions": [str(x) for x in (raw.get("prohibited_actions") or [])],
            }
        level = str(raw.get("autonomy_level") or "L2_copilot").strip()
        if level not in ("L1_watch", "L2_copilot", "L3_autopilot", "L4_shadow"):
            level = "L2_copilot"
        watchers = [
            w if isinstance(w, FlightWatcherSpec) else FlightWatcherSpec.from_mapping(w)
            for w in (raw.get("watchers") or [])
        ]
        rules = [
            r if isinstance(r, FlightRuleSpec) else FlightRuleSpec.from_mapping(r, idx=i)
            for i, r in enumerate(raw.get("rules") or [])
        ]
        return cls(
            plan_id=str(raw.get("plan_id") or f"flight-{uuid.uuid4().hex[:8]}"),
            title=title,
            goal=goal,
            autonomy_level=level,  # type: ignore[arg-type]
            background_only=bool(raw.get("background_only", True)),
            watchers=watchers,
            rules=rules,
            max_steps=max(1, int(raw.get("max_steps") or 50)),
            max_usd=max(0.01, float(raw.get("max_usd") or 0.50)),
            max_duration_s=max(1.0, float(raw.get("max_duration_s") or 1800.0)),
            prohibited_actions=[str(x) for x in (raw.get("prohibited_actions") or [])],
        )


@dataclass
class _FlightPlanRuntime:
    spec: FlightPlanSpec
    state: FlightPlanState = "armed"
    started_at: float = field(default_factory=time.time)
    started_mono: float = field(default_factory=time.monotonic)
    stopped_at: Optional[float] = None
    stop_reason: str = ""
    budget: TaskBudgetGuard = field(default_factory=TaskBudgetGuard)
    events_seen: int = 0
    rules_fired: int = 0
    escalations: int = 0
    last_event_summary: str = ""
    watchers: list[BaseWatcher] = field(default_factory=list)
    actuator: Any = None
    on_escalate: Optional[Callable[[str, WatchEvent, FlightRuleSpec], None]] = None
    on_status: Optional[Callable[[dict[str, Any]], None]] = None

    def to_status_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.spec.plan_id,
            "title": self.spec.title,
            "state": self.state,
            "autonomy_level": self.spec.autonomy_level,
            "background_only": self.spec.background_only,
            "started_at": self.started_at,
            "stopped_at": self.stopped_at,
            "stop_reason": self.stop_reason,
            "events_seen": self.events_seen,
            "rules_fired": self.rules_fired,
            "escalations": self.escalations,
            "steps_used": self.budget.steps_used,
            "max_steps": self.budget.max_steps,
            "usd_spent": round(self.budget.usd_spent, 6),
            "max_usd": self.budget.max_usd,
            "active_watchers": sum(1 for w in self.watchers if w.is_running),
            "last_event_summary": self.last_event_summary,
        }


class FlightPlanManager:
    """Thread-safe lifecycle controller & unified emergency-stop bus for Flight Plans."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._plans: dict[str, _FlightPlanRuntime] = {}
        self._in_interrupt_cascade = False
        self._global_status_listeners: dict[str, Callable[[dict[str, Any]], None]] = {}

    def register_status_listener(self, key: str, callback: Callable[[dict[str, Any]], None]) -> None:
        """Register a global status listener (e.g. TelegramFlightTicker) invoked on every plan transition."""
        with self._lock:
            self._global_status_listeners[str(key)] = callback

    def unregister_status_listener(self, key: str) -> None:
        with self._lock:
            self._global_status_listeners.pop(str(key), None)

    def has_active_plan(self) -> bool:
        with self._lock:
            return any(rt.state in ACTIVE_STATES for rt in self._plans.values())

    def active_plan_ids(self) -> list[str]:
        with self._lock:
            return [pid for pid, rt in self._plans.items() if rt.state in ACTIVE_STATES]

    def _build_watchers(self, spec: FlightPlanSpec, actuator: Any) -> list[BaseWatcher]:
        built: list[BaseWatcher] = []
        scene_graph = getattr(actuator, "_scene_graph", None) if actuator is not None else None
        for wspec in spec.watchers:
            if wspec.kind == "transcript_tail":
                built.append(
                    TranscriptTailWatcher(
                        wspec.source_id,
                        wspec.paths,
                        poll_interval_s=wspec.poll_interval_s,
                        from_end=wspec.from_end,
                    )
                )
            elif wspec.kind == "idle_timeout":
                built.append(
                    IdleWatcher(
                        wspec.source_id,
                        idle_seconds=wspec.idle_seconds,
                        poll_interval_s=wspec.poll_interval_s,
                    )
                )
            elif wspec.kind == "ax_mutation" and scene_graph is not None:
                built.append(
                    AXWindowWatcher(
                        wspec.source_id,
                        scene_graph=scene_graph,
                        pid=wspec.pid,
                        poll_interval_s=wspec.poll_interval_s,
                    )
                )
        return built

    def start_plan(
        self,
        spec: FlightPlanSpec | Mapping[str, Any],
        *,
        actuator: Any = None,
        watchers: Optional[Sequence[BaseWatcher]] = None,
        on_escalate: Optional[Callable[[str, WatchEvent, FlightRuleSpec], None]] = None,
        on_status: Optional[Callable[[dict[str, Any]], None]] = None,
    ) -> dict[str, Any]:
        plan_spec = spec if isinstance(spec, FlightPlanSpec) else FlightPlanSpec.from_mapping(spec)
        rt = _FlightPlanRuntime(
            spec=plan_spec,
            state="running",
            budget=TaskBudgetGuard(max_steps=plan_spec.max_steps, max_usd=plan_spec.max_usd),
            actuator=actuator,
            on_escalate=on_escalate,
            on_status=on_status,
        )
        rt.watchers = list(watchers) if watchers is not None else self._build_watchers(plan_spec, actuator)

        with self._lock:
            self._plans[plan_spec.plan_id] = rt

        if actuator is not None and hasattr(actuator, "register_interrupt_listener"):
            actuator.register_interrupt_listener(
                f"flight:{plan_spec.plan_id}",
                lambda reason: self.stop_all(reason=reason or "actuator_interrupt"),
            )

        for w in rt.watchers:
            w.start(lambda ev, pid=plan_spec.plan_id: self._on_watch_event(pid, ev))

        status = rt.to_status_dict()
        self._emit_status(rt, status)
        return {"ok": True, "action": "started", "plan": status}

    def _emit_status(self, rt: _FlightPlanRuntime, payload: dict[str, Any]) -> None:
        if rt.on_status is not None:
            try:
                rt.on_status(payload)
            except Exception:
                pass
        with self._lock:
            listeners = list(self._global_status_listeners.values())
        for fn in listeners:
            try:
                fn(payload)
            except Exception:
                pass

    def _on_watch_event(self, plan_id: str, event: WatchEvent) -> None:
        with self._lock:
            rt = self._plans.get(plan_id)
            if rt is None or rt.state != "running":
                return
            # Enforce wall-clock and step/cost budgets
            if (time.monotonic() - rt.started_mono) >= rt.spec.max_duration_s:
                budget_reason = f"duration_budget_exceeded:{rt.spec.max_duration_s:.0f}s"
            else:
                budget_reason = rt.budget.check()
            if budget_reason:
                pass
            else:
                rt.events_seen += 1
                rt.last_event_summary = f"{event.kind}:{event.payload.get('signal') or event.source_id}"
                matched_rules = [r for r in rt.spec.rules if r.matches(event)]
                actuator = rt.actuator
                autonomy = rt.spec.autonomy_level
                goal = rt.spec.goal

        if budget_reason:
            self.stop_plan(plan_id, reason=budget_reason)
            return

        # Reset idle watchers on non-idle activity
        if event.kind != "idle_timeout":
            for w in rt.watchers:
                if isinstance(w, IdleWatcher):
                    w.note_activity()

        for rule in matched_rules:
            with self._lock:
                if rt.state != "running":
                    return
                rt.rules_fired += 1

            # L1_watch never executes mutating screen steps; it only escalates/notifies
            if rule.steps and autonomy != "L1_watch" and actuator is not None:
                try:
                    if hasattr(actuator, "act_batch_sync"):
                        res = actuator.act_batch_sync(
                            run_id=plan_id,
                            goal=goal,
                            steps=rule.steps,
                            stop_on_error=True,
                        )
                        executed = int(res.get("steps_executed") or 0)
                        with self._lock:
                            for _ in range(max(1, executed)):
                                rt.budget.record_step(note=rule.rule_id)
                        if res.get("status") == "interrupted_by_user":
                            self.stop_plan(plan_id, reason=str(res.get("interrupt_reason") or "interrupted_by_user"))
                            return
                except Exception as exc:
                    logger.warning("FlightPlan %s rule %s batch error: %s", plan_id, rule.rule_id, exc)

            if rule.escalate or (rule.steps and autonomy == "L1_watch"):
                with self._lock:
                    rt.escalations += 1
                if rt.on_escalate is not None:
                    try:
                        rt.on_escalate(plan_id, event, rule)
                    except Exception:
                        pass

    def pause_plan(self, plan_id: Optional[str] = None, *, reason: str = "user_pause") -> dict[str, Any]:
        paused: list[dict[str, Any]] = []
        with self._lock:
            targets = (
                [self._plans[plan_id]] if (plan_id and plan_id in self._plans)
                else [rt for rt in self._plans.values() if rt.state == "running"]
            )
            for rt in targets:
                if rt.state == "running":
                    rt.state = "paused"
                    rt.stop_reason = reason
                    paused.append(rt.to_status_dict())
        for rt_dict in paused:
            rt_obj = self._plans.get(rt_dict["plan_id"])
            if rt_obj is not None:
                self._emit_status(rt_obj, rt_dict)
        return {
            "ok": True,
            "action": "paused",
            "reason": reason,
            "plans": paused,
            "summary": f"Paused {len(paused)} flight plan(s) ({reason})." if paused else "No running flight plans to pause.",
        }

    def resume_plan(self, plan_id: Optional[str] = None, *, reason: str = "user_resume") -> dict[str, Any]:
        resumed: list[dict[str, Any]] = []
        with self._lock:
            targets = (
                [self._plans[plan_id]] if (plan_id and plan_id in self._plans)
                else [rt for rt in self._plans.values() if rt.state == "paused"]
            )
            for rt in targets:
                if rt.state == "paused":
                    rt.state = "running"
                    rt.stop_reason = ""
                    resumed.append(rt.to_status_dict())
        for rt_dict in resumed:
            rt_obj = self._plans.get(rt_dict["plan_id"])
            if rt_obj is not None:
                self._emit_status(rt_obj, rt_dict)
        return {
            "ok": True,
            "action": "resumed",
            "reason": reason,
            "plans": resumed,
            "summary": f"Resumed {len(resumed)} flight plan(s)." if resumed else "No paused flight plans to resume.",
        }

    def stop_plan(self, plan_id: str, *, reason: str = "user_stop") -> dict[str, Any]:
        with self._lock:
            rt = self._plans.get(plan_id)
            if rt is None:
                return {"ok": False, "action": "stop", "error": f"Unknown flight plan: {plan_id}"}
            if rt.state in ("stopped", "completed", "failed"):
                return {
                    "ok": True,
                    "action": "already_stopped",
                    "reason": rt.stop_reason or reason,
                    "plan": rt.to_status_dict(),
                }
            rt.state = "stopping"
            watchers = list(rt.watchers)
            actuator = rt.actuator

        for w in watchers:
            try:
                w.stop()
            except Exception:
                pass

        if actuator is not None:
            if hasattr(actuator, "unregister_interrupt_listener"):
                try:
                    actuator.unregister_interrupt_listener(f"flight:{plan_id}")
                except Exception:
                    pass
            if not self._in_interrupt_cascade and hasattr(actuator, "interrupt"):
                self._in_interrupt_cascade = True
                try:
                    actuator.interrupt(reason=reason)
                finally:
                    self._in_interrupt_cascade = False
            ann = getattr(actuator, "annotation_state", None)
            if ann is not None and hasattr(ann, "clear"):
                try:
                    ann.clear()
                except Exception:
                    pass

        desktop_acting_lease.force_release(reason=reason)

        with self._lock:
            rt.state = "stopped"
            rt.stop_reason = reason
            rt.stopped_at = time.time()
            status = rt.to_status_dict()

        self._emit_status(rt, status)
        return {
            "ok": True,
            "action": "stopped",
            "reason": reason,
            "plan": status,
            "summary": (
                f"Stopped Flight Plan '{rt.spec.title}' (reason: {reason}). "
                f"{rt.budget.steps_used} step(s) run, {rt.events_seen} event(s) seen."
            ),
        }

    def stop_all(self, *, reason: str = "emergency_stop") -> dict[str, Any]:
        """Idempotently stop every active Flight Plan, tear down watchers, and release leases."""
        with self._lock:
            active_ids = [pid for pid, rt in self._plans.items() if rt.state in ACTIVE_STATES]
        stopped: list[dict[str, Any]] = []
        for pid in active_ids:
            res = self.stop_plan(pid, reason=reason)
            if res.get("plan"):
                stopped.append(res["plan"])
        desktop_acting_lease.force_release(reason=reason)
        return {
            "ok": True,
            "action": "stopped_all",
            "reason": reason,
            "plans_stopped": len(stopped),
            "plans": stopped,
            "summary": (
                f"Stopped {len(stopped)} active flight plan(s) (reason: {reason})."
                if stopped
                else f"No active flight plans were running (reason: {reason})."
            ),
        }

    def status(self, plan_id: Optional[str] = None) -> dict[str, Any]:
        with self._lock:
            if plan_id:
                rt = self._plans.get(plan_id)
                if rt is None:
                    return {"ok": False, "error": f"Unknown flight plan: {plan_id}"}
                return {"ok": True, "plan": rt.to_status_dict()}
            all_plans = [rt.to_status_dict() for rt in self._plans.values()]
            active = [p for p in all_plans if p["state"] in ACTIVE_STATES]
            return {
                "ok": True,
                "active_count": len(active),
                "active": active,
                "plans": all_plans,
            }

    def handle_lifecycle_text(self, text: str) -> Optional[dict[str, Any]]:
        """Intercept natural voice/chat stop, pause, resume, or status phrases in <1ms."""
        intent: Optional[LifecycleIntent] = match_stop_intent(text)
        if intent is None:
            return None
        if intent.kind == "stop":
            return self.stop_all(reason=f"voice_or_text_stop:{intent.normalized}")
        if intent.kind == "pause":
            return self.pause_plan(reason=f"voice_or_text_pause:{intent.normalized}")
        if intent.kind == "resume":
            return self.resume_plan(reason=f"voice_or_text_resume:{intent.normalized}")
        if intent.kind == "status":
            return self.status()
        return None

    def save_template(self, template: FlightTemplate) -> dict[str, Any]:
        """Persist a zero-secret FlightTemplate in the manager's template registry."""
        with self._lock:
            if not hasattr(self, "_templates"):
                self._templates: dict[str, FlightTemplate] = {}
            self._templates[template.name] = template
        return {
            "ok": True,
            "name": template.name,
            "steps": len(template.steps),
            "required_params": list(template.required_placeholders()),
        }

    def get_template(self, name: str) -> Optional[FlightTemplate]:
        with self._lock:
            templates = getattr(self, "_templates", {})
            return templates.get(str(name or "").strip().lower())

    def list_templates(self) -> list[dict[str, Any]]:
        with self._lock:
            templates = getattr(self, "_templates", {})
            return [
                {
                    "name": t.name,
                    "steps": len(t.steps),
                    "required_params": list(t.required_placeholders()),
                }
                for t in templates.values()
            ]

    def replay_template(
        self,
        name: str,
        *,
        replayer: FlightTemplateReplayer,
        params: Optional[Mapping[str, str]] = None,
    ) -> ReplayResult:
        tpl = self.get_template(name)
        if tpl is None:
            return ReplayResult(
                ok=False,
                status="refused",
                reason=f"unknown_template:{name}",
                clicks_sent=(),
                approvals_requested=(),
                steps_executed=0,
            )
        return replayer.replay(tpl, params=params)


flight_plan_manager = FlightPlanManager()

__all__ = [
    "ACTIVE_STATES",
    "AutonomyLevel",
    "FlightPlanManager",
    "FlightPlanSpec",
    "FlightPlanState",
    "FlightRuleSpec",
    "FlightWatcherSpec",
    "flight_plan_manager",
]
