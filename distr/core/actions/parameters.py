"""Parameter extraction, template substitution, and voice invocation parsing for Actions."""

from __future__ import annotations

import re
from typing import Any, Mapping, Sequence

from distr.core.actions.compiler import CompiledAction, SemanticStep

_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")
_VIA_BASEJUMP_RE = re.compile(
    r"\b(?:via|using|with|through|in)\s+base\s*jump\b|\bhave\s+base\s*jump\s+(?:run|play|execute)\b",
    re.IGNORECASE,
)
_WITH_PARAMS_RE = re.compile(r"\s+\b(?:with|for)\s+(.+)$", re.IGNORECASE)
_KV_PAIR_RE = re.compile(r"([a-zA-Z_][a-zA-Z0-9_]*)\s*(?:=|:)\s*([^,;]+)")


def extract_template_params(steps: Sequence[SemanticStep | Mapping[str, Any]]) -> list[str]:
    """Return ordered unique {{param}} names referenced across a list of semantic steps."""
    found: list[str] = []
    for step in steps:
        params = step.params if isinstance(step, SemanticStep) else (step.get("params") or {})
        text_val = str(params.get("text") or "")
        for m in _PLACEHOLDER_RE.finditer(text_val):
            name = m.group(1)
            if name not in found:
                found.append(name)
        cmd = step.basejump_command if isinstance(step, SemanticStep) else step.get("basejump_command")
        if cmd:
            for m in _PLACEHOLDER_RE.finditer(str(cmd)):
                name = m.group(1)
                if name not in found:
                    found.append(name)
    return found


def _substitute_str(text: str, mapping: Mapping[str, str]) -> str:
    def _repl(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in mapping and mapping[key] is not None:
            return str(mapping[key])
        return match.group(0)
    return _PLACEHOLDER_RE.sub(_repl, text)


def apply_params_to_compiled(compiled: CompiledAction, raw_params: Mapping[str, str]) -> CompiledAction:
    """Return a new CompiledAction with {{param}} placeholders substituted."""
    if not raw_params:
        return compiled

    param_names = extract_template_params(compiled.steps)
    resolved: dict[str, str] = {k: str(v) for k, v in raw_params.items() if not k.startswith("_positional_")}

    # Bind positional values (e.g., "run action send report with Sarah") to unbound template params
    pos_idx = 0
    for name in param_names:
        if name in resolved:
            continue
        pos_key = f"_positional_{pos_idx}"
        if pos_key in raw_params:
            resolved[name] = str(raw_params[pos_key])
            pos_idx += 1

    new_steps: list[SemanticStep] = []
    for step in compiled.steps:
        new_params = dict(step.params)
        if "text" in new_params and isinstance(new_params["text"], str):
            new_params["text"] = _substitute_str(new_params["text"], resolved)
        new_summary = _substitute_str(step.summary, resolved)
        new_cmd = _substitute_str(step.basejump_command, resolved) if step.basejump_command else None
        new_steps.append(
            SemanticStep(
                index=step.index,
                kind=step.kind,
                summary=new_summary,
                params=new_params,
                context=dict(step.context),
                basejump_command=new_cmd,
                risk_flag=step.risk_flag,
            )
        )

    return CompiledAction(
        schema_version=compiled.schema_version,
        action_id=compiled.action_id,
        title=compiled.title,
        inferred_title=compiled.inferred_title,
        raw_event_count=compiled.raw_event_count,
        step_count=len(new_steps),
        apps_used=list(compiled.apps_used),
        steps=new_steps,
        basejump_commands=[s.basejump_command for s in new_steps if s.basejump_command],
        basejump_brief=_substitute_str(compiled.basejump_brief, resolved),
        risk_summary=dict(compiled.risk_summary),
    )


def parse_action_invocation(raw_target: str, full_text: str = "") -> tuple[str, dict[str, str], bool]:
    """Parse an action name/utterance into (clean_action_name, params_dict, via_basejump).

    Examples:
      "send report with recipient=Sarah" -> ("send report", {"recipient": "Sarah"}, False)
      "send report with Sarah"           -> ("send report", {"_positional_0": "Sarah"}, False)
      "open slack via basejump"          -> ("open slack", {}, True)
    """
    combined = f"{full_text} {raw_target}".strip()
    via_basejump = bool(_VIA_BASEJUMP_RE.search(combined))

    cleaned = _VIA_BASEJUMP_RE.sub("", str(raw_target or "")).strip(" ,.;:!?")
    params: dict[str, str] = {}

    m = _WITH_PARAMS_RE.search(cleaned)
    if m:
        tail = m.group(1).strip(" ,.;:!?")
        head = cleaned[:m.start()].strip(" ,.;:!?")
        if head:
            cleaned = head
            kv_matches = list(_KV_PAIR_RE.finditer(tail))
            if kv_matches:
                for km in kv_matches:
                    params[km.group(1).strip()] = km.group(2).strip(" '\".,;!?")
            elif tail:
                params["_positional_0"] = tail.strip(" '\".,;!?")

    return cleaned, params, via_basejump
