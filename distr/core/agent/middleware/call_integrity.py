"""Middleware: validate tool declaration + argument schema before execution."""

from __future__ import annotations

from typing import Any

from .base import CallContext, Middleware

_JSON_TYPES = {
    "string": str,
    "integer": int,
    "number": (int, float),
    "boolean": bool,
    "object": dict,
    "array": list,
}


def _validate_args(schema: dict[str, Any] | None, args: dict[str, Any]) -> list[str]:
    if not isinstance(schema, dict):
        return []
    problems: list[str] = []
    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    for required in schema.get("required") or []:
        if required not in args or args.get(required) is None:
            problems.append(f"missing required argument {required!r}")
    for key, value in args.items():
        spec = props.get(key)
        if not isinstance(spec, dict):
            continue
        expected = spec.get("type")
        if expected == "integer" and isinstance(value, bool):
            problems.append(f"argument {key!r} must be an integer")
            continue
        py_type = _JSON_TYPES.get(str(expected))
        if py_type and value is not None and not isinstance(value, py_type):
            problems.append(f"argument {key!r} must be {expected}")
    return problems


class CallIntegrity(Middleware):
    name = "call_integrity"

    def pre(self, ctx: CallContext) -> dict[str, Any] | None:
        if not ctx.tool or not isinstance(ctx.tool, str):
            return {"text": '{"error": "invalid_tool", "message": "tool name is required"}', "is_error": True}
        problems = _validate_args(ctx.schema, ctx.args or {})
        if problems:
            payload = {
                "error": "invalid_arguments",
                "tool": ctx.tool,
                "problems": problems,
                "hint": "fix the named arguments and call the tool again",
            }
            import json

            return {"text": json.dumps(payload), "is_error": True}
        return None
