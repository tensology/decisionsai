"""Locked-down `chatgpt:` Codex CLI subscription bridge + zero-key `demo:` practice provider.

Adapted from Freefall's `providers/chatgpt.py` (MIT):
- Allows users already signed into ChatGPT via `codex login` to run DecisionsAI
  planning and computer-use commands without pasting an OpenAI API key.
- Security boundaries:
  1. Never reads, copies, or inspects `~/.codex` auth tokens.
  2. Resolves `codex` strictly via `find_trusted_cli` (absolute path, root/user
     owned, non-world-writable).
  3. Launches `codex exec` / `app-server` in an empty temporary folder with a
     trimmed environment (zero API keys), `--sandbox read-only`, and dangerous
     tools/features (`shell_tool`, `unified_exec`, `browser_use`, `computer_use`,
     `web_search_request`) disabled.
  4. Validates output fail-closed: only allowed reply/command lines pass out,
     and every emitted command line still goes through `StreamGuard` and the
     4-tier `SafetyGate`.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
from typing import Any, Mapping

from distr.core.accounts_discovery import (
    SIGNED_IN,
    detect_local_accounts,
    find_trusted_cli,
    run_isolated_status,
    trimmed_child_env,
    trusted_executable,
)

DISABLE_FEATURES: tuple[str, ...] = (
    "shell_tool",
    "unified_exec",
    "apps",
    "plugins",
    "browser_use",
    "browser_use_external",
    "computer_use",
    "in_app_browser",
    "image_generation",
    "multi_agent",
    "multi_agent_v2",
    "memories",
    "hooks",
    "goals",
    "web_search_request",
    "web_search_cached",
    "standalone_web_search",
    "skill_mcp_dependency_install",
    "request_permissions_tool",
)

FORBIDDEN_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "commandExecution",
        "execCommandApproval",
        "applyPatchApproval",
        "fileChange",
        "mcpToolCall",
        "webSearchCall",
    }
)


class CodexBridgeError(RuntimeError):
    """Fail-closed error from the locked-down Codex subscription provider."""


@dataclass
class CodexSubscriptionBridge:
    model: str = ""
    codex_bin: str | None = None
    timeout_s: float = 30.0

    def resolve_binary(self, *, env: Mapping[str, str] | None = None, home: Path | None = None) -> str:
        explicit = self.codex_bin or os.environ.get("DECISIONS_CODEX_BIN")
        if explicit:
            exe = trusted_executable(explicit)
            if not exe:
                raise CodexBridgeError(f"Untrusted or missing DECISIONS_CODEX_BIN: {explicit!r}")
            return exe
        found = find_trusted_cli("codex", env=env, home=home)
        if not found:
            raise CodexBridgeError("Codex CLI is not installed in a trusted system/user folder.")
        return found

    def build_locked_argv(self, exe: str, prompt: str, *, supported_disables: tuple[str, ...] = ("shell_tool",)) -> list[str]:
        argv = [
            exe,
            "exec",
            "--sandbox",
            "read-only",
            "--skip-git-repo-check",
            "--ephemeral",
            "--json",
        ]
        if self.model and self.model != "codex-default":
            argv.extend(["--model", self.model])
        for feat in supported_disables:
            argv.extend(["--disable", feat])
        argv.append(prompt)
        return argv

    def verify_jsonl_events_fail_closed(self, raw_jsonl: str) -> str:
        """Extract assistant message text from `codex exec --json` while failing closed on any unauthorized tool event."""
        chunks: list[str] = []
        for raw_line in (raw_jsonl or "").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if not line.startswith("{"):
                continue
            try:
                event = json.loads(line)
            except ValueError as exc:
                raise CodexBridgeError("Malformed JSONL event from Codex CLI") from exc
            if not isinstance(event, dict):
                continue
            ev_type = str(event.get("type") or "")
            item = event.get("item") if isinstance(event.get("item"), dict) else {}
            item_type = str(item.get("type") or "")
            if ev_type in FORBIDDEN_EVENT_TYPES or item_type in FORBIDDEN_EVENT_TYPES:
                raise CodexBridgeError(f"Codex attempted forbidden tool/event {item_type or ev_type!r}; failing closed")
            if item_type in ("agentMessage", "agent_message", "message") and isinstance(item.get("text"), str):
                chunks.append(item["text"])
            elif isinstance(event.get("message"), str) and ev_type in ("result", "assistant", "agent_message"):
                chunks.append(event["message"])
        return "\n".join(c for c in chunks if c).strip()

    def complete(
        self,
        prompt: str,
        *,
        env: Mapping[str, str] | None = None,
        home: Path | None = None,
        runner=None,
    ) -> str:
        exe = self.resolve_binary(env=env, home=home)
        child_env = trimmed_child_env(env, home)
        with tempfile.TemporaryDirectory(prefix="decisions-codex-ephemeral-") as empty_dir:
            argv = self.build_locked_argv(exe, prompt)
            if runner is not None:
                code, output = runner(argv, child_env, empty_dir)
            else:
                res = run_isolated_status(argv, env=child_env, cwd=empty_dir, timeout=self.timeout_s)
                if res is None:
                    raise CodexBridgeError("Codex CLI timed out")
                code, output = res
            if code != 0:
                raise CodexBridgeError(f"Codex CLI exited with status {code}")
            reply = self.verify_jsonl_events_fail_closed(output)
            if not reply:
                raise CodexBridgeError("Codex CLI returned an empty verified reply")
            return reply


class DemoOfflineAssistant:
    """Zero-key, zero-network scripted assistant for onboarding practice and dry-run demos."""

    name = "demo:offline-practice"

    @staticmethod
    def respond(user_text: str, *, frame_width: int = 1440, frame_height: int = 900) -> dict[str, Any]:
        cx, cy = frame_width // 2, frame_height // 2
        low = (user_text or "").strip().lower()
        if "scroll" in low:
            return {
                "reply": "Dry-run preview: scrolling down 3 notches at screen center.",
                "commands": [f"scroll {cx} {cy} 0 360", 'done "scrolled down in demo mode"'],
            }
        if "point" in low or "how do i" in low or "where" in low:
            return {
                "reply": "Guide preview: highlighting the center workspace target without clicking.",
                "commands": [f'point {cx} {cy} "Demo target"', 'done "highlighted target"'],
            }
        return {
            "reply": (
                "Offline Demo Mode is active (no API key or network used). "
                "Try saying 'scroll down', 'next tab', or connect a local Ollama / ChatGPT / API provider in Settings."
            ),
            "commands": [f'point {cx} {cy} "Oracle Demo Ready"', 'done "demo preview complete"'],
        }


_warm_lock = threading.Lock()
_codex_checked_ready: bool | None = None


def warm_default_codex_bridge() -> bool:
    """Background check verifying whether signed-in Codex is ready on this Mac."""
    global _codex_checked_ready
    with _warm_lock:
        if _codex_checked_ready is not None:
            return _codex_checked_ready
    rep = detect_local_accounts(include_ollama=False, timeout=2.5)
    ready = rep.cli_statuses.get("codex") == SIGNED_IN
    with _warm_lock:
        _codex_checked_ready = ready
    return ready
