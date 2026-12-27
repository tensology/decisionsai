"""Bridge between Recorded Actions and Basejump Live / DesktopRoutines.

Allows any recorded Action to be:
  1. Compiled into a structured Context & Order Log (basejump_brief + semantic steps),
     respecting any user-edited/parameterized steps saved in its .steps.json sidecar.
  2. Parameterized with {{param}} values at execution time.
  3. Synced into Basejump Live's RoutineStore (~/.decisions/basejump/routines) and
     the web DesktopRoutines store so Basejump can match & replay it with SafetyGate.
  4. Handed off directly to Basejump Live / the orchestrator agent so Basejump can
     interpret the context, adapt if windows or displays changed, and carry out the
     steps safely instead of blindly clicking stale coordinates.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Mapping, Sequence

from distr.core.actions.compiler import (
    CompiledAction,
    SemanticStep,
    _quote,
    compile_recording_file,
)
from distr.core.actions.parameters import apply_params_to_compiled, extract_template_params
from distr.core.db import Action, get_session
from distr.core.desktop_routines import DesktopRoutine, RoutineStore
from distr.core.paths import DB_DIR, RECORDINGS_DIR

logger = logging.getLogger(__name__)


def default_basejump_routine_roots() -> list[Path]:
    """Return the canonical RoutineStore directories used by Basejump Live and Web UI."""
    return [
        Path.home() / ".decisions" / "basejump" / "routines",
        Path(DB_DIR) / "desktop_routines",
    ]


def steps_sidecar_path(recording_path: Path) -> Path:
    """Return the sidecar .steps.json path for a raw recording file."""
    return recording_path.with_suffix(".steps.json")


def _rebuild_brief_and_commands(
    steps: list[SemanticStep],
    *,
    title: str,
    action_id: int | None,
    raw_event_count: int,
    apps_used: list[str],
    risk_summary: dict[str, Any],
) -> tuple[list[str], str]:
    commands: list[str] = []
    for s in steps:
        if s.kind == "type" and isinstance(s.params.get("text"), str):
            s.basejump_command = f"type {_quote(s.params['text'])}"
            s.summary = f"Type {s.params['text']!r}"
        if s.basejump_command:
            commands.append(s.basejump_command)

    brief_lines = [
        f"Recorded Action: {title}" + (f" (id={action_id})" if action_id is not None else ""),
        f"Apps Observed: {', '.join(apps_used) if apps_used else 'Unknown (coordinate-only recording)'}",
        f"Compiled Steps ({len(steps)} from {raw_event_count} raw events):",
    ]
    for step in steps:
        flag = f" [RISK: {step.risk_flag}]" if step.risk_flag else ""
        brief_lines.append(f"  {step.index}. {step.summary}{flag}")
    if risk_summary.get("has_secret_redactions"):
        brief_lines.append("Note: Secret/password input was redacted during capture; prompt the user before continuing.")
    return commands, "\n".join(brief_lines)


def _load_compiled_from_sidecar(sidecar: Path, *, title: str, action_id: int) -> CompiledAction | None:
    if not sidecar.is_file():
        return None
    try:
        data = json.loads(sidecar.read_text(encoding="utf-8"))
        raw_steps = data.get("steps")
        if not isinstance(raw_steps, list):
            return None
        steps = [
            SemanticStep(
                index=idx + 1,
                kind=str(s.get("kind") or "click"),
                summary=str(s.get("summary") or ""),
                params=dict(s.get("params") or {}),
                context=dict(s.get("context") or {}),
                basejump_command=s.get("basejump_command"),
                risk_flag=s.get("risk_flag"),
            )
            for idx, s in enumerate(raw_steps)
            if isinstance(s, dict)
        ]
        apps_used = list(data.get("apps_used") or [])
        raw_count = int(data.get("raw_event_count") or len(steps))
        risk_summary = dict(data.get("risk_summary") or {})
        commands, brief = _rebuild_brief_and_commands(
            steps,
            title=title or str(data.get("title") or "Recorded Action"),
            action_id=action_id,
            raw_event_count=raw_count,
            apps_used=apps_used,
            risk_summary=risk_summary,
        )
        return CompiledAction(
            schema_version=2,
            action_id=action_id,
            title=title or str(data.get("title") or "Recorded Action"),
            inferred_title=str(data.get("inferred_title") or title or "Recorded Action"),
            raw_event_count=raw_count,
            step_count=len(steps),
            apps_used=apps_used,
            steps=steps,
            basejump_commands=commands,
            basejump_brief=brief,
            risk_summary=risk_summary,
        )
    except Exception as exc:
        logger.warning("Failed to load steps sidecar %s: %s", sidecar, exc)
        return None


def _load_action_and_compile(
    action_id: int,
    *,
    recordings_dir: str | Path = RECORDINGS_DIR,
) -> tuple[dict[str, Any], CompiledAction, Path]:
    with get_session() as session:
        action = session.query(Action).filter(Action.id == int(action_id)).first()
        if not action:
            raise FileNotFoundError(f"Action {action_id} not found")
        if action.is_instruction:
            raise ValueError(f"Action '{action.title}' is an instruction action, not a recorded action")
        if not action.recording_filename:
            raise FileNotFoundError(f"Action '{action.title}' has no recording file")

        rec_path = (Path(recordings_dir) / action.recording_filename).resolve()
        if not rec_path.exists():
            raise FileNotFoundError(f"Recording file not found: {rec_path}")

        triggers: list[str] = []
        if action.title:
            triggers.append(action.title.strip())
        if action.additional_trigger_words:
            try:
                parsed = json.loads(action.additional_trigger_words)
                if isinstance(parsed, list):
                    for w in parsed:
                        ws = str(w or "").strip()
                        if ws and ws not in triggers:
                            triggers.append(ws)
            except (json.JSONDecodeError, TypeError):
                pass

        meta = {
            "action_id": action.id,
            "title": (action.title or "").strip(),
            "description": (action.description or "").strip(),
            "triggers": triggers,
            "recording_filename": action.recording_filename,
        }

    sidecar = steps_sidecar_path(rec_path)
    compiled = _load_compiled_from_sidecar(sidecar, title=meta["title"], action_id=meta["action_id"])
    if compiled is None:
        compiled = compile_recording_file(rec_path, title=meta["title"], action_id=meta["action_id"])
    return meta, compiled, rec_path


def save_edited_steps(
    action_id: int,
    steps: Sequence[Mapping[str, Any]],
    *,
    recordings_dir: str | Path = RECORDINGS_DIR,
) -> dict[str, Any]:
    """Persist user-edited/reordered/parameterized semantic steps to the action's .steps.json sidecar."""
    meta, base_compiled, rec_path = _load_action_and_compile(action_id, recordings_dir=recordings_dir)
    cleaned_steps: list[SemanticStep] = []
    for idx, raw in enumerate(steps):
        if not isinstance(raw, Mapping):
            continue
        cleaned_steps.append(
            SemanticStep(
                index=idx + 1,
                kind=str(raw.get("kind") or "click"),
                summary=str(raw.get("summary") or ""),
                params=dict(raw.get("params") or {}),
                context=dict(raw.get("context") or {}),
                basejump_command=raw.get("basejump_command"),
                risk_flag=raw.get("risk_flag"),
            )
        )

    commands, brief = _rebuild_brief_and_commands(
        cleaned_steps,
        title=meta["title"] or base_compiled.inferred_title,
        action_id=action_id,
        raw_event_count=base_compiled.raw_event_count,
        apps_used=base_compiled.apps_used,
        risk_summary=base_compiled.risk_summary,
    )
    updated = CompiledAction(
        schema_version=2,
        action_id=action_id,
        title=meta["title"] or base_compiled.inferred_title,
        inferred_title=base_compiled.inferred_title,
        raw_event_count=base_compiled.raw_event_count,
        step_count=len(cleaned_steps),
        apps_used=base_compiled.apps_used,
        steps=cleaned_steps,
        basejump_commands=commands,
        basejump_brief=brief,
        risk_summary=base_compiled.risk_summary,
    )
    sidecar = steps_sidecar_path(rec_path)
    sidecar.write_text(json.dumps(updated.to_dict(), indent=2), encoding="utf-8")
    return {
        **meta,
        **updated.to_dict(),
        "template_params": extract_template_params(updated.steps),
    }


def build_basejump_handoff(
    action_id: int,
    *,
    recordings_dir: str | Path = RECORDINGS_DIR,
    params: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Compile an action into a full Basejump-interpretable handoff packet."""
    meta, compiled, _rec_path = _load_action_and_compile(action_id, recordings_dir=recordings_dir)
    template_params = extract_template_params(compiled.steps)
    if params:
        compiled = apply_params_to_compiled(compiled, params)

    execution_prompt = (
        "Interpret and carry out the following recorded desktop action using your live screen "
        "awareness and Accessibility/vision targeting. Do NOT blindly click stale coordinates "
        "if the target window or UI moved; locate each semantic target on the current screen "
        "first, respect SafetyGate confirmations on any risky step, and pause to ask the user "
        "if a redacted secret field is encountered.\n\n"
        f"{compiled.basejump_brief}"
    )
    return {
        **meta,
        **compiled.to_dict(),
        "template_params": template_params,
        "execution_prompt": execution_prompt,
    }


def sync_action_to_basejump_routines(
    action_id: int,
    *,
    recordings_dir: str | Path = RECORDINGS_DIR,
    routine_roots: Sequence[Path] | None = None,
    params: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Compile an action and save it as a DesktopRoutine in Basejump's RoutineStore(s)."""
    packet = build_basejump_handoff(action_id, recordings_dir=recordings_dir, params=params)
    commands = packet.get("basejump_commands") or []
    if not commands:
        raise ValueError(f"Action '{packet['title']}' compiled to zero executable Basejump commands")

    roots = list(routine_roots) if routine_roots is not None else default_basejump_routine_roots()
    saved_paths: list[str] = []
    routine_slug = ""
    primary_app = packet["apps_used"][0] if packet.get("apps_used") else ""

    for root in roots:
        store = RoutineStore(root)
        routine: DesktopRoutine = store.save(
            packet["title"] or packet["inferred_title"],
            commands,
            app=primary_app,
            description=packet["description"] or f"Compiled from recorded action #{action_id}",
            triggers=packet["triggers"],
        )
        routine_slug = routine.slug
        saved_paths.append(str(root / f"{routine.slug}.json"))

    packet["routine_slug"] = routine_slug
    packet["synced_paths"] = saved_paths
    return packet


def handoff_action_to_basejump(
    action_id: int,
    *,
    event_queue: Any = None,
    execute: bool = False,
    params: Mapping[str, str] | None = None,
    recordings_dir: str | Path = RECORDINGS_DIR,
    routine_roots: Sequence[Path] | None = None,
) -> dict[str, Any]:
    """Sync action into Basejump RoutineStore and optionally dispatch its Context & Order Log for live execution."""
    packet = build_basejump_handoff(action_id, recordings_dir=recordings_dir, params=params)
    if packet.get("basejump_commands"):
        try:
            synced = sync_action_to_basejump_routines(
                action_id,
                recordings_dir=recordings_dir,
                routine_roots=routine_roots,
                params=params,
            )
            packet["routine_slug"] = synced.get("routine_slug")
            packet["synced_paths"] = synced.get("synced_paths", [])
        except Exception as exc:
            logger.warning("Could not sync action %s to Basejump RoutineStore: %s", action_id, exc)
            packet["synced_paths"] = []

    dispatched = False
    if execute:
        prompt = packet["execution_prompt"]
        if event_queue is not None:
            event_queue.put(("send_text_input", {"text": prompt}), block=False)
            dispatched = True
        else:
            from distr.core.signals import signal_manager
            signal_manager.send_text_input.emit(prompt, False, None, None)
            dispatched = True

    packet["dispatched_to_basejump"] = dispatched
    return packet
