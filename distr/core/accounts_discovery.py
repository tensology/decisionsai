"""Parallel, zero-credential-read discovery of signed-in agent CLIs and local Ollama models.

Adapted from Freefall's `accounts.py` (MIT):
- Probes `codex login status`, `claude auth status`, `agy login --status`, and
  `ollama list` concurrently (5-second per-process-group deadline).
- Never reads, copies, or opens any CLI's token or credential files; runs only
  trusted absolute executables owned by root or the current user with a trimmed
  environment stripped of API keys, classifies output into status categories,
  and discards raw stdout (which could contain an email address or masked token).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import threading
from typing import Callable, Mapping

TIMEOUT_S = 5.0
OUTPUT_LIMIT = 64 * 1024

SIGNED_IN = "signed-in"
API_KEY_ONLY = "api-key-only"
SIGNED_OUT = "signed-out"
UNKNOWN = "unknown"
TIMED_OUT = "timed-out"
MISSING = "missing"

_SECRET_SUFFIXES = ("_API_KEY", "_KEY", "_TOKEN", "_SECRET", "_PASSWORD")
_SAFE_ENV_KEYS = (
    "HOME",
    "USER",
    "LOGNAME",
    "PATH",
    "LANG",
    "LC_ALL",
    "TERM",
    "TMPDIR",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
    "CLAUDE_CONFIG_DIR",
    "CODEX_HOME",
)


def is_safe_owner(path: Path) -> bool:
    """Ensure `path` is owned by root or current UID and is not group/world writable."""
    try:
        st = path.stat()
    except OSError:
        return False
    if hasattr(os, "getuid"):
        if st.st_uid not in (0, os.getuid()):
            return False
        if bool(st.st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
            return False
    return True


def trusted_executable(candidate: str | Path) -> str | None:
    """Return resolved executable path only if absolute, regular file, executable, and safely owned."""
    p = Path(candidate)
    if not p.is_absolute():
        return None
    try:
        resolved = p.resolve(strict=True)
    except OSError:
        return None
    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        return None
    if not is_safe_owner(resolved) or not is_safe_owner(resolved.parent):
        return None
    return str(resolved)


def _candidate_dirs(home: Path, env: Mapping[str, str]) -> list[Path]:
    standard = [
        home / ".local" / "bin",
        home / ".cargo" / "bin",
        home / "bin",
        Path("/opt/homebrew/bin"),
        Path("/usr/local/bin"),
        Path("/usr/bin"),
    ]
    for entry in (env.get("PATH") or "").split(os.pathsep):
        entry = entry.strip()
        if entry and os.path.isabs(entry):
            standard.append(Path(entry))
    seen: set[str] = set()
    unique: list[Path] = []
    for d in standard:
        key = str(d)
        if key not in seen:
            seen.add(key)
            unique.append(d)
    return unique


def find_trusted_cli(binary: str, *, env: Mapping[str, str] | None = None, home: Path | None = None) -> str | None:
    env_map = os.environ if env is None else env
    home_dir = home or Path.home()
    for folder in _candidate_dirs(home_dir, env_map):
        if not is_safe_owner(folder):
            continue
        exe = trusted_executable(folder / binary)
        if exe:
            return exe
    return None


def trimmed_child_env(env: Mapping[str, str] | None = None, home: Path | None = None) -> dict[str, str]:
    src = os.environ if env is None else env
    home_dir = str(home or Path.home())
    child: dict[str, str] = {"HOME": home_dir, "NO_COLOR": "1"}
    for key in _SAFE_ENV_KEYS:
        val = src.get(key)
        if val and not key.upper().endswith(_SECRET_SUFFIXES):
            child[key] = val
    return child


def run_isolated_status(
    argv: list[str],
    *,
    env: dict[str, str],
    cwd: str,
    timeout: float = TIMEOUT_S,
) -> tuple[int, str] | None:
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            cwd=cwd,
            start_new_session=True,
        )
    except OSError:
        return None
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            if hasattr(os, "killpg") and hasattr(signal, "SIGKILL"):
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except OSError:
            proc.kill()
        try:
            proc.communicate(timeout=1.0)
        except subprocess.TimeoutExpired:
            pass
        return None
    return proc.returncode, out[:OUTPUT_LIMIT].decode("utf-8", "replace")


def _classify_codex(code: int, text: str) -> str:
    low = text.lower()
    if code != 0 or "not logged in" in low:
        return SIGNED_OUT
    if "chatgpt" in low:
        return SIGNED_IN
    if "api key" in low:
        return API_KEY_ONLY
    return UNKNOWN


def _classify_claude(code: int, text: str) -> str:
    if code != 0:
        return SIGNED_OUT
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        try:
            data = json.loads(text[start : end + 1])
            if isinstance(data, dict) and isinstance(data.get("loggedIn"), bool):
                return SIGNED_IN if data["loggedIn"] else SIGNED_OUT
        except ValueError:
            pass
    low = text.lower()
    if "not logged in" in low or "logged out" in low:
        return SIGNED_OUT
    return SIGNED_IN if "logged in" in low else UNKNOWN


def _classify_exit(code: int, _text: str) -> str:
    return SIGNED_IN if code == 0 else SIGNED_OUT


@dataclass(frozen=True)
class AgentCLISpec:
    id: str
    binary: str
    args: tuple[str, ...]
    account_label: str
    route_hint: str
    classify: Callable[[int, str], str]


DEFAULT_CLIS: tuple[AgentCLISpec, ...] = (
    AgentCLISpec(
        "codex",
        "codex",
        ("login", "status"),
        "ChatGPT (Codex CLI)",
        "Zero-key chatgpt: subscription route available",
        _classify_codex,
    ),
    AgentCLISpec(
        "claude",
        "claude",
        ("auth", "status"),
        "Claude Code",
        "Available for Development threads (chat API uses Anthropic key)",
        _classify_claude,
    ),
    AgentCLISpec(
        "antigravity",
        "agy",
        ("login", "--status"),
        "Antigravity",
        "Available for Development threads (chat API uses Gemini key)",
        _classify_exit,
    ),
)


@dataclass
class LocalAccountsReport:
    cli_statuses: dict[str, str] = field(default_factory=dict)
    cli_paths: dict[str, str] = field(default_factory=dict)
    ollama_models: list[str] = field(default_factory=list)

    @property
    def codex_chatgpt_ready(self) -> bool:
        return self.cli_statuses.get("codex") == SIGNED_IN

    def recommend_zero_key_route(self) -> tuple[str, str, str]:
        """Return `(provider, model, explanation)` requiring zero pasted API keys."""
        if self.codex_chatgpt_ready:
            return (
                "chatgpt",
                "codex-default",
                "Using your signed-in ChatGPT plan via locked-down Codex CLI (no API key required).",
            )
        if self.ollama_models:
            first = self.ollama_models[0]
            return (
                "ollama",
                first,
                f"Using installed local Ollama model {first!r} on this Mac (100% offline, no API key).",
            )
        return (
            "demo",
            "offline-practice",
            "Using offline Demo mode so you can test Oracle and dry-run desktop commands without an API key.",
        )

    def summary_lines(self) -> list[str]:
        status_words = {
            SIGNED_IN: "signed in",
            API_KEY_ONLY: "signed in via API key",
            SIGNED_OUT: "installed (not signed in)",
            UNKNOWN: "installed (status unknown)",
            TIMED_OUT: "timed out checking status",
            MISSING: "not installed",
        }
        lines: list[str] = []
        for spec in DEFAULT_CLIS:
            st = self.cli_statuses.get(spec.id, MISSING)
            word = status_words.get(st, st)
            line = f"{spec.account_label}: {word}"
            if st == SIGNED_IN:
                line += f" -> {spec.route_hint}"
            lines.append(line)
        if self.ollama_models:
            lines.append(f"Ollama (local): {len(self.ollama_models)} model(s) ready ({', '.join(self.ollama_models[:3])})")
        else:
            lines.append("Ollama (local): no local models detected")
        return lines


def _probe_ollama_models(env: Mapping[str, str], home: Path, timeout: float) -> list[str]:
    exe = find_trusted_cli("ollama", env=env, home=home)
    if not exe:
        return []
    res = run_isolated_status([exe, "list"], env=trimmed_child_env(env, home), cwd=str(home), timeout=timeout)
    if res is None or res[0] != 0:
        return []
    models: list[str] = []
    for idx, line in enumerate(res[1].splitlines()):
        stripped = line.strip()
        if not stripped:
            continue
        if idx == 0 and stripped.lower().startswith("name"):
            continue
        model_name = stripped.split()[0]
        if model_name:
            models.append(model_name)
    return models


def detect_local_accounts(
    *,
    clis: tuple[AgentCLISpec, ...] = DEFAULT_CLIS,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    timeout: float = TIMEOUT_S,
    include_ollama: bool = True,
) -> LocalAccountsReport:
    """Probe all configured agent CLIs and local Ollama models concurrently."""
    env_map = dict(os.environ if env is None else env)
    home_dir = home or Path.home()
    report = LocalAccountsReport()
    lock = threading.Lock()

    def _check_one(spec: AgentCLISpec) -> None:
        exe = find_trusted_cli(spec.binary, env=env_map, home=home_dir)
        if not exe:
            with lock:
                report.cli_statuses[spec.id] = MISSING
            return
        res = run_isolated_status(
            [exe, *spec.args],
            env=trimmed_child_env(env_map, home_dir),
            cwd=str(home_dir),
            timeout=timeout,
        )
        st = TIMED_OUT if res is None else spec.classify(res[0], res[1])
        with lock:
            report.cli_paths[spec.id] = exe
            report.cli_statuses[spec.id] = st

    threads = [threading.Thread(target=_check_one, args=(c,), daemon=True) for c in clis]
    if include_ollama:

        def _check_ollama() -> None:
            found = _probe_ollama_models(env_map, home_dir, timeout)
            with lock:
                report.ollama_models = found

        threads.append(threading.Thread(target=_check_ollama, daemon=True))

    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout + 2.0)

    for c in clis:
        report.cli_statuses.setdefault(c.id, TIMED_OUT)
    return report
