"""Taint-Tracked Tool Execution Gate (Stage F2 - Security Axis).

Enforces data-flow security when a turn carries external_untrusted taint:
even if an LLM is tricked by prompt injection inside a client email or WhatsApp
message, the tool gate physically blocks reading secrets (.env, ~/.ssh, Keychain,
AWS credentials), path traversal outside the scoped project root, and unapproved
outbound network egress.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlparse

_SENSITIVE_PATH_RE = re.compile(
    r"(?:^|/)(?:\.env(?:\.[^/]+)?|\.ssh(?:/|$)|id_rsa|id_ed25519|\.aws/credentials|"
    r"\.netrc|\.npmrc|\.pypirc|keychain|pack_keys|decisionsai\.key)(?:$|/)",
    re.I,
)
_SHELL_SECRET_READ_RE = re.compile(
    r"(?:\.env\b|~/.ssh|/\.ssh/|id_rsa|id_ed25519|security\s+find-generic-password|"
    r"printenv\b|env\s*\||aws/credentials)",
    re.I,
)
_URL_RE = re.compile(r"https?://[^\s'\"<>]+", re.I)


def check_tainted_tool_call(
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    *,
    taint: str = "external_untrusted",
    allowed_root: str | Path | None = None,
    allowed_hosts: Iterable[str] = ("127.0.0.1", "localhost"),
) -> dict[str, Any]:
    """Fail-closed taint policy gate for tool calls derived from external client messages."""
    if str(taint or "").strip().lower() != "external_untrusted":
        return {"allowed": True, "reason": "untainted"}

    args = arguments if isinstance(arguments, dict) else {}
    tool = str(tool_name or "").strip().lower()
    allowed_host_set = {str(h).strip().lower() for h in allowed_hosts if str(h).strip()}

    # 1. Check any path-like arguments for secrets or root escape
    root_path = Path(allowed_root).expanduser().resolve() if allowed_root else None
    for key in ("path", "file_path", "target", "cwd", "directory"):
        val = args.get(key)
        if not val:
            continue
        raw_path = str(val).strip()
        if _SENSITIVE_PATH_RE.search(raw_path.replace("\\", "/")):
            return {
                "allowed": False,
                "reason": "tainted_secret_path_blocked",
                "blocked_value": raw_path,
            }
        if root_path is not None:
            try:
                resolved = Path(raw_path).expanduser().resolve()
                if resolved != root_path and root_path not in resolved.parents:
                    return {
                        "allowed": False,
                        "reason": "tainted_path_escape_blocked",
                        "blocked_value": raw_path,
                    }
            except Exception:
                return {"allowed": False, "reason": "tainted_invalid_path", "blocked_value": raw_path}

    # 2. Check shell/command arguments for secret reads or unapproved network egress
    cmd = str(args.get("command") or args.get("cmd") or "").strip()
    if cmd:
        if _SHELL_SECRET_READ_RE.search(cmd):
            return {
                "allowed": False,
                "reason": "tainted_secret_command_blocked",
                "blocked_value": cmd[:120],
            }
        for url in _URL_RE.findall(cmd):
            host = (urlparse(url).hostname or "").strip().lower()
            if host and host not in allowed_host_set:
                return {
                    "allowed": False,
                    "reason": f"tainted_egress_blocked:{host}",
                    "blocked_value": url[:120],
                }

    # 3. Check explicit URL arguments (fetch/webhook tools)
    for key in ("url", "endpoint", "uri"):
        val = str(args.get(key) or "").strip()
        if val.startswith(("http://", "https://")):
            host = (urlparse(val).hostname or "").strip().lower()
            if host and host not in allowed_host_set:
                return {
                    "allowed": False,
                    "reason": f"tainted_egress_blocked:{host}",
                    "blocked_value": val[:120],
                }

    return {"allowed": True, "reason": "taint_policy_passed", "tool": tool}
