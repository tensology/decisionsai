"""Track qualifying CLI progress independently of transport liveness."""

import hashlib
import json
import re
from datetime import datetime, timezone

from distr.core.secret_redaction import redact_stop_report


_TEST_COMMAND = re.compile(r"(?:^|[\s;&])(?:pytest|unittest|vitest|(?:npm|pnpm|cargo|go)\s+test)(?:\s|$)")


class ProgressWatch:
    def __init__(self, limits, started_at, snapshot):
        self.limits = limits
        self.started_at = self.last_progress_at = started_at
        self.snapshot = snapshot
        self.next_snapshot_at = started_at + 5
        self.inflight = {}
        self.last_fingerprint = None
        self.test_fingerprints = set()
        self.last_tool = None
        self.last_file = None
        self.last_test = None

    @staticmethod
    def _timestamp():
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _digest(value):
        text = json.dumps(value, sort_keys=True, default=str)
        return hashlib.sha256(text.encode()).digest()

    def observe(self, event, now):
        event_type = event.get("type")
        if event_type in ("tool_execution_start", "tool_execution_end"):
            start = event_type.endswith("_start")
            tool = str(event.get("toolName") or event.get("tool_name") or "")
            call_id = str(event.get("toolCallId") or event.get("call_id") or tool or "anonymous")
            arguments = event.get("args") or event.get("arguments") or {}
            status = event.get("isError") or event.get("is_error")
            self._tool(start, tool, call_id, arguments, status, event.get("result"), now)
        elif event_type in ("item.started", "item.completed"):
            item = event.get("item")
            if not isinstance(item, dict):
                return
            item_type = item.get("type")
            if item_type in ("command_execution", "mcp_tool_call", "tool_call", "file_change"):
                arguments = item.get("arguments", {"command": item.get("command")} if "command" in item else {})
                self._tool(event_type == "item.started", item.get("tool") or item_type,
                           str(item.get("id") or item_type), arguments, item.get("exit_code", 0) != 0
                           or item.get("status") in {"failed", "error"}, item.get("aggregated_output"), now)
        elif isinstance(event_type, str) and (event_type == "tool_call" or (
                event_type.startswith("tool") and event_type.endswith(("start", "end", "completed", "failed")))):
            tool_call = event.get("toolCall")
            tool_call = tool_call if isinstance(tool_call, dict) else {}
            name = event.get("name") or event.get("tool") or tool_call.get("name")
            subtype = event.get("subtype") or ""
            start = event_type.endswith("start") or (event_type == "tool_call" and subtype in {"", "started", "start", "begin"})
            arguments = event.get("args") or tool_call.get("args") or tool_call
            self._tool(start, str(name or ""), str(event.get("id") or event.get("call_id") or name or "anonymous"),
                       arguments, event.get("is_error") or subtype in {"failed", "error"},
                       event.get("result"), now)
        elif event_type == "test_result":
            self._test(str(event.get("name") or "test"), str(event.get("status") or ""), event.get("result"), now)

    def _tool(self, start, name, key, args, failed, result, now):
        if start:
            fingerprint = self._digest([name, args])
            if fingerprint != self.last_fingerprint:
                self.last_progress_at = now
                self.last_fingerprint = fingerprint
            tool = {"name": name or None, "arguments": "[REDACTED]" if args else {},
                    "started_at": self._timestamp(), "ended_at": None}
            self.inflight.setdefault(key, (now, tool, args))
            self.last_tool = self.inflight[key][1]
        else:
            started = self.inflight.pop(key, None)
            if started is None:
                return
            _, tool, original_args = started
            tool["ended_at"] = self._timestamp()
            command = original_args.get("command") if isinstance(original_args, dict) else None
            if isinstance(command, str) and (match := _TEST_COMMAND.search(command)):
                self._test(match[0].strip(" ;&"), "failed" if failed else "passed", [command, result], now)

    def _test(self, name, status, result, now):
        if status not in {"pass", "passed", "fail", "failed", "error"}:
            return
        fingerprint = self._digest([name, status, result])
        if fingerprint not in self.test_fingerprints:
            self.test_fingerprints.add(fingerprint)
            self.last_progress_at = now
            self.last_test = {"name": name, "status": status, "timestamp": self._timestamp()}

    def observe_files(self, snapshot, now):
        changes = [path for path in self.snapshot.keys() | snapshot.keys()
                   if self.snapshot.get(path) != snapshot.get(path)]
        self.snapshot = snapshot
        if changes:
            path = max(changes, key=lambda path: (snapshot.get(path, (0, 0))[1], path))
            stamp = snapshot.get(path)
            self.last_file = {"path": path, "mtime_ns": stamp[1] if stamp else None}
            self.last_progress_at = now

    def stop(self, now):
        if self.inflight:
            started, tool, _ = min(self.inflight.values(), key=lambda item: item[0])
            elapsed = now - started
            if elapsed < self.limits.hard_seconds:
                return None
            state = "wedged_tool" if tool["name"] else "run_cap"
            last_tool = {**tool, "duration_seconds": round(elapsed, 3)}
        else:
            if now - self.last_progress_at < self.limits.stale_seconds:
                return None
            state = "stale"
            last_tool = self.last_tool
        return redact_stop_report({
            "outcome": "INCOMPLETE", "run_status": state, "last_tool": last_tool,
            "last_file": self.last_file, "last_test": self.last_test,
            "elapsed_seconds": round(now - self.started_at, 3),
            "round_count": {"used": None, "max": self.limits.tool_rounds},
        })

    def read_timeout(self, now):
        if self.inflight:
            deadline = min(item[0] for item in self.inflight.values()) + self.limits.hard_seconds
        else:
            deadline = self.last_progress_at + self.limits.stale_seconds
        return max(0.05, min(10.0, deadline - now, self.next_snapshot_at - now))
