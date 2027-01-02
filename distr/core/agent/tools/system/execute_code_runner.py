"""Killable subprocess runner for execute_code.

In-process ``exec`` cannot be stopped once a recursive filesystem walk starts.
This runner writes the user code to a temp file, executes it in a child Python
process, and kills that process when the wall-clock limit expires.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

DEFAULT_EXECUTE_CODE_TIMEOUT_S = 60.0
# Chat turns must stay short. Long jobs escalate instead of blocking the turn.
DEFAULT_CHAT_EXECUTE_CODE_TIMEOUT_S = 12.0
CHAT_EXECUTE_CODE_TIMEOUT_ENV = "DECISIONS_EXECUTE_CODE_CHAT_TIMEOUT_S"


def chat_execute_code_timeout_s() -> float:
    """Return the chat-turn wall clock for execute_code.

    Override with ``DECISIONS_EXECUTE_CODE_CHAT_TIMEOUT_S``. The default of 12s
    is long enough for quick snippets and short enough that a hung run cannot
    pin a chat turn. Background jobs keep the 60s runner default.
    """
    raw = str(os.environ.get(CHAT_EXECUTE_CODE_TIMEOUT_ENV) or "").strip()
    if raw:
        try:
            return max(0.2, float(raw))
        except ValueError:
            pass
    return DEFAULT_CHAT_EXECUTE_CODE_TIMEOUT_S

_RUNNER = r'''
import json, sys, traceback
from pathlib import Path

payload = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
code = payload["code"]
namespace = {
    "__name__": "__main__",
    "__file__": "<execute_code>",
    "dropped_files": payload.get("dropped_files") or [],
    "last_dropped_file": payload.get("last_dropped_file"),
    "last_dropped_files": payload.get("last_dropped_files") or [],
}
try:
    exec(compile(code, "<execute_code>", "exec"), namespace, namespace)
except Exception:
    traceback.print_exc()
    sys.exit(1)
result = namespace.get("result", None)
out = {"result": None if result is None else str(result)}
Path(sys.argv[2]).write_text(json.dumps(out), encoding="utf-8")
'''


def run_code_in_subprocess(
    code: str,
    *,
    timeout_s: float = DEFAULT_EXECUTE_CODE_TIMEOUT_S,
    cwd: str | None = None,
    extras: dict[str, Any] | None = None,
) -> dict:
    """Run ``code`` in a child process and return stdout/stderr/result.

    Raises TimeoutError after killing the child if the wall clock expires.
    """
    timeout_s = max(0.2, float(timeout_s))
    extras = extras or {}
    with tempfile.TemporaryDirectory(prefix="decisions-exec-") as folder:
        root = Path(folder)
        payload_path = root / "payload.json"
        result_path = root / "result.json"
        runner_path = root / "runner.py"
        payload_path.write_text(
            json.dumps(
                {
                    "code": code,
                    "dropped_files": extras.get("dropped_files") or [],
                    "last_dropped_file": extras.get("last_dropped_file"),
                    "last_dropped_files": extras.get("last_dropped_files") or [],
                }
            ),
            encoding="utf-8",
        )
        runner_path.write_text(_RUNNER, encoding="utf-8")
        proc = subprocess.Popen(
            [sys.executable, str(runner_path), str(payload_path), str(result_path)],
            cwd=cwd or os.getcwd(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            stdout, stderr = proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired as exc:
            proc.kill()
            try:
                proc.communicate(timeout=2)
            except Exception:
                pass
            raise TimeoutError(
                f"Tool 'execute_code' timed out after {timeout_s:.0f} seconds"
            ) from exc
        result_value = None
        if result_path.is_file():
            try:
                result_value = json.loads(result_path.read_text(encoding="utf-8")).get("result")
            except Exception:
                result_value = None
        return {
            "returncode": proc.returncode,
            "stdout": stdout or "",
            "stderr": stderr or "",
            "result": result_value,
        }
