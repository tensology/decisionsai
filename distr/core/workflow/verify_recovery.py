"""Bounded Self-Healing Verification Loop (Phase T4).

Applies universally to every verification / health check across DecisionsAI:
- Distinguishes transient failures (timeouts, 502/503/504, connection resets,
  SQLite lock contention) from deterministic failures (assertions, syntax, 500s).
- Automatically retries transient failures up to max_retries with backoff.
- Stops immediately on deterministic failures and returns an actionable receipt.
"""

from __future__ import annotations

import re
import time
from typing import Any, Callable

_TRANSIENT_RE = re.compile(
    r"(?i)(timed?\s*out|timeout|connection reset|connection refused|temporary failure|"
    r"http\s*50[234]|bad gateway|service unavailable|gateway timeout|database is locked|"
    r"econnreset|etimedout|dns lookup failed)"
)


def classify_verification_failure(output: str) -> str:
    """Classify a failed check output as 'transient' or 'deterministic'."""
    return "transient" if _TRANSIENT_RE.search(str(output or "")) else "deterministic"


def run_self_healing_verification(
    check_fn: Callable[[], tuple[bool, str]],
    *,
    max_retries: int = 2,
    backoff_s: float = 0.0,
) -> dict[str, Any]:
    """Run check_fn with bounded automatic retry on transient failures only."""
    attempts = 0
    last_output = ""
    last_kind = "none"

    while attempts <= max(0, int(max_retries)):
        attempts += 1
        try:
            ok, output = check_fn()
        except Exception as exc:  # noqa: BLE001
            ok, output = False, f"{type(exc).__name__}: {exc}"
        last_output = str(output or "")
        if ok:
            return {
                "ok": True,
                "attempts": attempts,
                "auto_healed": attempts > 1,
                "failure_kind": None,
                "last_output": last_output,
                "rerun_recommended": False,
            }
        last_kind = classify_verification_failure(last_output)
        if last_kind != "transient" or attempts > max_retries:
            break
        if backoff_s > 0:
            time.sleep(backoff_s * attempts)

    return {
        "ok": False,
        "attempts": attempts,
        "auto_healed": False,
        "failure_kind": last_kind,
        "last_output": last_output,
        "rerun_recommended": last_kind == "transient",
    }
