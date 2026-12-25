"""Policy hook for harnesses with PreToolUse hooks (Claude Code convention).

Reads a hook payload from stdin (or a dict), maps host tool calls to DecisionsAI policy
tools and returns a `permissionDecision` (allow / deny / ask) with the lint-code reasons.
"""

from __future__ import annotations

import json
import re
import sys
from typing import Any

# Read-only/dev commands the hook treats as read-only shell (no approval prompt).
SAFE_SHELL_RE = re.compile(
    r"^\s*(?:pytest|python3? -m pytest|python3? -m unittest|node --check|npm (?:test|run (?:test|lint|typecheck|build))|"
    r"pnpm test|yarn test|git (?:status|diff|log|show|branch|rev-parse|ls-files)|ls|cat|head|tail|rg|grep|find|"
    r"make test|ruff check|mypy|tsc)\b")

TOOL_MAP = {
    "bash": "shell.exec", "shell": "shell.exec", "execute": "shell.exec",
    "write": "files.write", "edit": "files.write", "multiedit": "files.write", "notebookedit": "files.write",
    "read": "files.read", "glob": "files.read", "grep": "files.read", "ls": "files.read",
    "webfetch": "web.fetch", "websearch": "web.fetch",
}


def _map_payload(payload: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    if isinstance(payload.get("tool"), str):
        return str(payload["tool"]), dict(payload.get("args") or {})
    raw_name = str(payload.get("tool_name") or "").strip().lower()
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    mapped = TOOL_MAP.get(raw_name, raw_name or "unknown.tool")
    if mapped == "shell.exec":
        command = str(tool_input.get("command") or "")
        if SAFE_SHELL_RE.match(command):
            return "shell.read", {"command": command}
        return mapped, {"command": command}
    args = dict(tool_input)
    return mapped, args


def decide_hook(payload: dict[str, Any], *, mode: str | None = None, interactive: bool | None = None) -> dict[str, Any]:
    """Evaluate one host hook payload against the tiered policy engine."""
    from distr.core.trust.policy_engine import authorize_tool_action

    tool, args = _map_payload(payload or {})
    meta = {"shell.exec": False, "shell.read": True, "files.write": False, "files.read": True,
            "web.fetch": True, "decisions_route_skills": True, "decisions_explore": True}
    result = authorize_tool_action(tool, args, mode=mode or "default", interactive=interactive, tool_meta=meta)
    decision = result["decision"]
    permission = {"allow": "allow", "ask_user": "ask", "deny": "deny"}[decision]
    return {
        "tool": tool,
        "args": args,
        "policy_decision": decision,
        "permissionDecision": permission,
        "permissionDecisionReason": "; ".join(result.get("reasons") or []) or "allowed",
        "matched_rule": (result.get("matched_rule") or {}).get("name"),
        "checker_hits": [h["name"] for h in result.get("checker_hits") or []],
    }


def handle_pre_tool_use(payload: dict[str, Any]) -> dict[str, Any]:
    """Claude Code PreToolUse hook output envelope."""
    decided = decide_hook(payload)
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": decided["permissionDecision"],
            "permissionDecisionReason": decided["permissionDecisionReason"],
        }
    }


def main(argv: list[str] | None = None) -> int:
    raw = sys.stdin.read() if not argv else " ".join(argv)
    try:
        payload = json.loads(raw or "{}")
    except Exception:
        payload = {}
    output = handle_pre_tool_use(payload if isinstance(payload, dict) else {})
    print(json.dumps(output))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
