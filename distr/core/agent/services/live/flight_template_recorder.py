"""Zero-secret Flight Plan template recording and native-state-guarded replay.

Adapted from Opensky's `app/workflow-learning.js`, `app/workflows.js`, and
`app/controls/guard.js` (MIT) for DecisionsAI Basejump Flight Plans:
- Records normalized post-execution steps as parameterized templates (`click {{control}}`,
  `type {{text}}`, fixed shortcut vocabulary, bounded `scroll`, `open <app>`, `wait`).
- Never persists raw screen coordinates, screenshots, or typed secrets.
- Replays against live native AX control snapshots:
  * Validates all required template parameters before the first approval or click.
  * Resolves controls uniquely by live name/role (rejects duplicates or truncated scans).
  * Checks real native AX attributes (`checked`, `selected`, `enabled`), never label text.
  * Rejects superseded captures (even with identical pixels) and drift during approval
    (page change, duplicate control appearing, foreground app switch, decline/stop/takeover).
  * Verifies post-click acknowledgement so an ignored click halts replay even if unrelated
    pixels change.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from typing import Any, Callable, Literal, Mapping, Optional, Sequence

ALLOWED_SHORTCUTS: frozenset[str] = frozenset(
    {
        "find on page",
        "new tab",
        "next tab",
        "previous tab",
        "last tab",
        "address bar",
        "go back",
        "go forward",
        "zoom in",
        "zoom out",
        "reset zoom",
        "page up",
        "page down",
        "select all",
        "scroll to the top",
        "scroll to the bottom",
        "press tab",
        "press shift+tab",
        "press enter",
        "press escape",
        "press up",
        "press down",
        "press left",
        "press right",
    }
)

_PLACEHOLDER_RE = re.compile(r"\{\{([a-z]+[0-9]*)\}\}")
MAX_TEMPLATE_STEPS = 32


@dataclass(frozen=True)
class NativeControlSnapshot:
    """One native AX control observed on the current screen."""

    label: str
    role: str  # button | checkbox | switch | tab | radio | textfield
    x: int
    y: int
    checked: Optional[bool] = None
    selected: Optional[bool] = None
    enabled: bool = True
    window_id: str = ""
    app_owner: str = ""


@dataclass(frozen=True)
class NativeDesktopSnapshot:
    """Immutable observation of native controls and foreground identity."""

    generation: int
    app_owner: str
    window_id: str
    controls: tuple[NativeControlSnapshot, ...]
    truncated: bool = False
    frame_sha256: str = ""


@dataclass(frozen=True)
class NativeStateCondition:
    """Asserts a native AX control state (never inferred from label text)."""

    control_name: str
    state: Literal["checked", "unchecked", "selected", "unselected"]

    def check(self, snap: NativeDesktopSnapshot) -> tuple[Optional[bool], str]:
        """Returns `(True/False, '')` when state is determinable, or `(None, reason)` if missing/ambiguous."""
        if snap.truncated:
            return None, "ax_scan_truncated"
        matches = [c for c in snap.controls if c.label.strip().casefold() == self.control_name.strip().casefold()]
        if len(matches) == 0:
            return None, f"condition_control_missing:{self.control_name}"
        if len(matches) > 1:
            return None, f"condition_control_ambiguous:{self.control_name}"
        ctrl = matches[0]
        if self.state in ("checked", "unchecked"):
            if ctrl.role not in ("checkbox", "switch") or ctrl.checked is None:
                return None, f"missing_native_checked_state:{self.control_name}"
            expected = self.state == "checked"
            return (ctrl.checked is expected), ""
        if self.state in ("selected", "unselected"):
            if ctrl.role not in ("tab", "radio") or ctrl.selected is None:
                return None, f"missing_native_selected_state:{self.control_name}"
            expected = self.state == "selected"
            return (ctrl.selected is expected), ""
        return None, f"unsupported_condition:{self.state}"


@dataclass(frozen=True)
class FlightTemplateStep:
    action: Literal["click", "type", "press", "scroll", "open", "wait"]
    target: str = ""  # e.g. "{{control}}" or literal control name
    text: str = ""  # e.g. "{{text}}" or shortcut name
    dy: int = 0
    when: Optional[NativeStateCondition] = None  # skip step if already satisfied / require precondition
    skip_if: Optional[NativeStateCondition] = None  # idempotency guard (e.g. skip Next if Page 2 selected)
    expect_after: Optional[NativeStateCondition] = None  # post-action state verification


@dataclass(frozen=True)
class FlightTemplate:
    name: str
    steps: tuple[FlightTemplateStep, ...]

    def required_placeholders(self) -> tuple[str, ...]:
        seen: list[str] = []
        for st in self.steps:
            for field_val in (st.target, st.text):
                for m in _PLACEHOLDER_RE.finditer(field_val or ""):
                    key = m.group(1)
                    if key not in seen:
                        seen.append(key)
        return tuple(seen)


class FlightTemplateLesson:
    """Records normalized post-execution actions into a zero-secret FlightTemplate.

    Never stores raw coordinates, screenshots, or private typed values.
    """

    def __init__(self, name: str) -> None:
        clean = re.sub(r"[^a-z0-9-]+", "-", str(name or "").strip().lower()).strip("-")
        if not clean or len(clean) > 48:
            raise ValueError(f"Invalid template name: {name!r}")
        self.name = clean
        self._steps: list[FlightTemplateStep] = []
        self._counts: dict[str, int] = {"text": 0, "control": 0}
        self.failed: bool = False

    def _next_placeholder(self, kind: str) -> str:
        self._counts[kind] = self._counts.get(kind, 0) + 1
        n = self._counts[kind]
        return "{{" + kind + ("" if n == 1 else str(n)) + "}}"

    def record_step(self, step: Mapping[str, Any]) -> bool:
        if self.failed or len(self._steps) >= MAX_TEMPLATE_STEPS:
            self.failed = True
            self._steps.clear()
            return False
        act = str(step.get("verb") or step.get("action") or "").strip().lower()
        if act == "click":
            self._steps.append(FlightTemplateStep(action="click", target=self._next_placeholder("control")))
            return True
        if act in ("type", "type_text"):
            self._steps.append(FlightTemplateStep(action="type", text=self._next_placeholder("text")))
            return True
        if act in ("press", "press_keys"):
            phrase = str(step.get("phrase") or step.get("keys") or "").strip().lower()
            if phrase in ALLOWED_SHORTCUTS:
                self._steps.append(FlightTemplateStep(action="press", text=phrase))
                return True
        if act == "scroll":
            dy = int(step.get("dy") or 0)
            if dy != 0 and abs(dy) <= 3000:
                self._steps.append(FlightTemplateStep(action="scroll", dy=dy))
                return True
        if act in ("open", "launch_app"):
            app_name = str(step.get("app") or step.get("executable") or step.get("text") or "").strip()
            if app_name and re.fullmatch(r"[A-Za-z0-9 ._+-]{1,64}", app_name):
                self._steps.append(FlightTemplateStep(action="open", text=app_name))
                return True
        if act == "wait":
            self._steps.append(FlightTemplateStep(action="wait"))
            return True
        # Dropping one step could turn the next step into the wrong action -> fail closed.
        self.failed = True
        self._steps.clear()
        return False

    def build(self) -> Optional[FlightTemplate]:
        if self.failed or not any(s.action != "wait" for s in self._steps):
            return None
        return FlightTemplate(name=self.name, steps=tuple(self._steps))


@dataclass(frozen=True)
class ReplayResult:
    ok: bool
    status: Literal["completed", "paused", "refused"]
    reason: str
    clicks_sent: tuple[str, ...]
    approvals_requested: tuple[str, ...]
    steps_executed: int
    healed_steps: tuple[str, ...] = ()


def resolve_unique_control(snap: NativeDesktopSnapshot, label: str) -> tuple[Optional[NativeControlSnapshot], str]:
    """Resolve one unique native control by name; abort on ambiguity or truncated scan."""
    if snap.truncated:
        return None, "ax_scan_truncated"
    needle = str(label or "").strip().casefold()
    if not needle:
        return None, "empty_control_name"
    matches = [c for c in snap.controls if c.label.strip().casefold() == needle]
    if len(matches) == 0:
        return None, f"control_not_found:{label}"
    if len(matches) > 1:
        return None, f"control_ambiguous:{label}"
    return matches[0], ""


class FlightTemplateReplayer:
    """Deterministic, state-guarded replayer for zero-secret FlightTemplates."""

    def __init__(
        self,
        *,
        snapshot_fn: Callable[[], NativeDesktopSnapshot],
        latest_generation_fn: Callable[[], int],
        approve_fn: Callable[[str, NativeControlSnapshot], bool],
        dispatch_fn: Callable[[str, Optional[NativeControlSnapshot], str], bool],
        interrupted_fn: Callable[[], bool] = lambda: False,
        heal_step_fn: Optional[Callable[[str, NativeDesktopSnapshot], Optional[NativeControlSnapshot]]] = None,
    ) -> None:
        self._snapshot = snapshot_fn
        self._latest_gen = latest_generation_fn
        self._approve = approve_fn
        self._dispatch = dispatch_fn
        self._interrupted = interrupted_fn
        self._heal_step = heal_step_fn

    def _substitute(self, template_str: str, params: Mapping[str, str]) -> str:
        def _repl(m: re.Match[str]) -> str:
            return str(params[m.group(1)])

        return _PLACEHOLDER_RE.sub(_repl, template_str or "")

    def replay(
        self,
        template: FlightTemplate,
        params: Optional[Mapping[str, str]] = None,
    ) -> ReplayResult:
        p_map = dict(params or {})
        # Validate every required placeholder BEFORE the first approval or click.
        missing = [k for k in template.required_placeholders() if not str(p_map.get(k) or "").strip()]
        if missing:
            return ReplayResult(
                ok=False,
                status="refused",
                reason=f"missing_template_params:{','.join(missing)}",
                clicks_sent=(),
                approvals_requested=(),
                steps_executed=0,
            )

        clicks_sent: list[str] = []
        approvals_requested: list[str] = []
        healed_steps: list[str] = []
        steps_executed = 0

        for step in template.steps:
            if self._interrupted():
                return ReplayResult(
                    ok=False,
                    status="paused",
                    reason="interrupted_before_step",
                    clicks_sent=tuple(clicks_sent),
                    approvals_requested=tuple(approvals_requested),
                    steps_executed=steps_executed,
                )

            snap = self._snapshot()
            # Reject superseded capture even if pixels are identical
            if snap.generation < self._latest_gen():
                return ReplayResult(
                    ok=False,
                    status="paused",
                    reason="superseded_capture",
                    clicks_sent=tuple(clicks_sent),
                    approvals_requested=tuple(approvals_requested),
                    steps_executed=steps_executed,
                )

            if step.skip_if is not None:
                cond_ok, cond_err = step.skip_if.check(snap)
                if cond_ok is None:
                    return ReplayResult(
                        ok=False,
                        status="paused",
                        reason=cond_err,
                        clicks_sent=tuple(clicks_sent),
                        approvals_requested=tuple(approvals_requested),
                        steps_executed=steps_executed,
                    )
                if cond_ok is True:
                    # Target state already satisfied (e.g. already on Page 2) -> do NOT double-click
                    continue

            if step.when is not None:
                cond_ok, cond_err = step.when.check(snap)
                if cond_ok is None:
                    return ReplayResult(
                        ok=False,
                        status="paused",
                        reason=cond_err,
                        clicks_sent=tuple(clicks_sent),
                        approvals_requested=tuple(approvals_requested),
                        steps_executed=steps_executed,
                    )
                if cond_ok is False:
                    return ReplayResult(
                        ok=False,
                        status="paused",
                        reason=f"precondition_unmet:{step.when.control_name}:{step.when.state}",
                        clicks_sent=tuple(clicks_sent),
                        approvals_requested=tuple(approvals_requested),
                        steps_executed=steps_executed,
                    )

            if step.action == "click":
                ctrl_name = self._substitute(step.target, p_map)
                ctrl, err = resolve_unique_control(snap, ctrl_name)
                if ctrl is None and err.startswith("control_not_found:") and self._heal_step is not None:
                    # Single-step self-healing fallback: only when a control was renamed (never on ambiguity/truncation)
                    healed = self._heal_step(ctrl_name, snap)
                    if healed is not None:
                        ctrl = healed
                        ctrl_name = healed.label
                        healed_steps.append(f"{step.target}->{healed.label}")
                if ctrl is None:
                    return ReplayResult(
                        ok=False,
                        status="paused",
                        reason=err,
                        clicks_sent=tuple(clicks_sent),
                        approvals_requested=tuple(approvals_requested),
                        steps_executed=steps_executed,
                        healed_steps=tuple(healed_steps),
                    )
                approvals_requested.append(ctrl.label)
                approved = self._approve(ctrl.label, ctrl)
                if not approved or self._interrupted():
                    return ReplayResult(
                        ok=False,
                        status="paused",
                        reason="approval_declined_or_interrupted",
                        clicks_sent=tuple(clicks_sent),
                        approvals_requested=tuple(approvals_requested),
                        steps_executed=steps_executed,
                    )

                # Re-verify after approval: catch page change, duplicate label, missing state, or app switch
                post_approve_snap = self._snapshot()
                if post_approve_snap.generation < self._latest_gen():
                    return ReplayResult(
                        ok=False,
                        status="paused",
                        reason="superseded_capture_after_approval",
                        clicks_sent=tuple(clicks_sent),
                        approvals_requested=tuple(approvals_requested),
                        steps_executed=steps_executed,
                    )
                if post_approve_snap.app_owner != snap.app_owner or post_approve_snap.window_id != snap.window_id:
                    return ReplayResult(
                        ok=False,
                        status="paused",
                        reason="foreground_changed_during_approval",
                        clicks_sent=tuple(clicks_sent),
                        approvals_requested=tuple(approvals_requested),
                        steps_executed=steps_executed,
                    )
                if step.skip_if is not None:
                    re_skip, re_err = step.skip_if.check(post_approve_snap)
                    if re_skip is None or re_skip is True:
                        return ReplayResult(
                            ok=False,
                            status="paused",
                            reason=re_err or "state_changed_during_approval",
                            clicks_sent=tuple(clicks_sent),
                            approvals_requested=tuple(approvals_requested),
                            steps_executed=steps_executed,
                        )
                if step.when is not None:
                    re_when, re_err = step.when.check(post_approve_snap)
                    if re_when is not True:
                        return ReplayResult(
                            ok=False,
                            status="paused",
                            reason=re_err or "precondition_lost_during_approval",
                            clicks_sent=tuple(clicks_sent),
                            approvals_requested=tuple(approvals_requested),
                            steps_executed=steps_executed,
                        )
                re_ctrl, re_err = resolve_unique_control(post_approve_snap, ctrl_name)
                if re_ctrl is None:
                    return ReplayResult(
                        ok=False,
                        status="paused",
                        reason=f"target_drifted_during_approval:{re_err}",
                        clicks_sent=tuple(clicks_sent),
                        approvals_requested=tuple(approvals_requested),
                        steps_executed=steps_executed,
                    )

                acked = self._dispatch("click", re_ctrl, "")
                clicks_sent.append(re_ctrl.label)
                steps_executed += 1
                if not acked:
                    return ReplayResult(
                        ok=False,
                        status="paused",
                        reason=f"action_not_acknowledged:{re_ctrl.label}",
                        clicks_sent=tuple(clicks_sent),
                        approvals_requested=tuple(approvals_requested),
                        steps_executed=steps_executed,
                    )
                if step.expect_after is not None:
                    after_snap = self._snapshot()
                    after_ok, after_err = step.expect_after.check(after_snap)
                    if after_ok is not True:
                        return ReplayResult(
                            ok=False,
                            status="paused",
                            reason=after_err or f"post_state_unmet:{step.expect_after.control_name}:{step.expect_after.state}",
                            clicks_sent=tuple(clicks_sent),
                            approvals_requested=tuple(approvals_requested),
                            steps_executed=steps_executed,
                        )
            elif step.action == "type":
                val = self._substitute(step.text, p_map)
                acked = self._dispatch("type", None, val)
                steps_executed += 1
                if not acked:
                    return ReplayResult(
                        ok=False,
                        status="paused",
                        reason="type_not_acknowledged",
                        clicks_sent=tuple(clicks_sent),
                        approvals_requested=tuple(approvals_requested),
                        steps_executed=steps_executed,
                    )
            else:
                acked = self._dispatch(step.action, None, step.text)
                steps_executed += 1
                if not acked:
                    return ReplayResult(
                        ok=False,
                        status="paused",
                        reason=f"step_not_acknowledged:{step.action}",
                        clicks_sent=tuple(clicks_sent),
                        approvals_requested=tuple(approvals_requested),
                        steps_executed=steps_executed,
                    )

        return ReplayResult(
            ok=True,
            status="completed",
            reason="ok",
            clicks_sent=tuple(clicks_sent),
            approvals_requested=tuple(approvals_requested),
            steps_executed=steps_executed,
            healed_steps=tuple(healed_steps),
        )


class ShadowTemplateObserver:
    """Watches verified multi-step runs in memory and drafts zero-secret FlightTemplates automatically."""

    def __init__(self, *, min_mutating_steps: int = 2) -> None:
        self.min_mutating_steps = max(1, int(min_mutating_steps))
        self._lesson: Optional[FlightTemplateLesson] = None
        self._mutating_count: int = 0

    def begin_run(self, suggested_name: str) -> None:
        self._lesson = FlightTemplateLesson(suggested_name)
        self._mutating_count = 0

    def observe_verified_step(self, step: Mapping[str, Any]) -> None:
        if self._lesson is None:
            return
        act = str(step.get("verb") or step.get("action") or "").strip().lower()
        if self._lesson.record_step(step) and act != "wait":
            self._mutating_count += 1

    def finalize_candidate(self) -> Optional[FlightTemplate]:
        if self._lesson is None or self._mutating_count < self.min_mutating_steps:
            return None
        return self._lesson.build()


def save_template_json(template: FlightTemplate, directory: Path) -> Path:
    """Persist a zero-secret FlightTemplate as compact JSON (no coordinates, no secrets)."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{template.name}.json"
    payload = {
        "schema_version": "flight_template_v1",
        "name": template.name,
        "steps": [
            {
                "action": st.action,
                "target": st.target,
                "text": st.text,
                "dy": st.dy,
                "when": {"control_name": st.when.control_name, "state": st.when.state} if st.when else None,
                "skip_if": {"control_name": st.skip_if.control_name, "state": st.skip_if.state} if st.skip_if else None,
                "expect_after": (
                    {"control_name": st.expect_after.control_name, "state": st.expect_after.state}
                    if st.expect_after
                    else None
                ),
            }
            for st in template.steps
        ],
    }
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def load_template_json(path: Path) -> FlightTemplate:
    """Load a persisted zero-secret FlightTemplate JSON file."""
    raw = json.loads(path.read_text(encoding="utf-8"))

    def _cond(obj: Any) -> Optional[NativeStateCondition]:
        if not isinstance(obj, Mapping):
            return None
        return NativeStateCondition(control_name=str(obj["control_name"]), state=obj["state"])

    steps = tuple(
        FlightTemplateStep(
            action=st["action"],
            target=str(st.get("target") or ""),
            text=str(st.get("text") or ""),
            dy=int(st.get("dy") or 0),
            when=_cond(st.get("when")),
            skip_if=_cond(st.get("skip_if")),
            expect_after=_cond(st.get("expect_after")),
        )
        for st in (raw.get("steps") or [])
    )
    return FlightTemplate(name=str(raw["name"]), steps=steps)
