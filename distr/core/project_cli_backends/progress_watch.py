"""Track qualifying CLI progress independently of transport liveness."""

import hashlib
import asyncio
import concurrent.futures
import json
import re
import threading
import time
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
        self.rounds = 0
        self.round_limit_reached = False
        self.turn_has_tool = None
        self.folder = None
        self.recorded_stop = None
        self.cancellation_event = threading.Event()
        self.thread_workers = set()

    async def run_thread(self, function, *args):
        """Bridge blocking work without making loop shutdown wait for an unkillable thread."""
        result = concurrent.futures.Future()

        def worker():
            try:
                if result.set_running_or_notify_cancel():
                    try:
                        result.set_result(function(*args))
                    except BaseException as exc:
                        result.set_exception(exc)
            finally:
                self.thread_workers.discard(threading.current_thread())

        thread = threading.Thread(target=worker, daemon=True)
        self.thread_workers.add(thread)
        thread.start()
        return await asyncio.wrap_future(result)

    def _cancel_threads(self, report):
        running = any(thread.is_alive() for thread in tuple(self.thread_workers))
        self.cancellation_event.set()
        if running:
            # shortcut: Python cannot kill a thread, isolate noncooperative tools in a process for hard termination.
            report["thread_termination"] = "unconfirmed"
            report["reason"] = (
                "Cooperative cancellation requested. Python cannot kill the blocking worker thread; "
                "it may still be running. Completion and termination are unverified."
            )
        return report

    @classmethod
    def for_chat(cls, limits, chat_id):
        watch = cls(limits, time.monotonic(), {})
        if chat_id:
            from distr.core.db import get_session
            from distr.core.db.projects import Project
            from distr.core.db.workflow import DevelopmentWorkItem
            from distr.core.project_cli_backends.registry import _workspace_state_snapshot

            with get_session() as db:
                item = db.query(DevelopmentWorkItem).filter_by(chat_id=int(chat_id)).first()
                project = db.get(Project, item.project_id) if item and item.project_id else None
                watch.folder = project.folder_location if project else None
            if watch.folder:
                watch.snapshot = _workspace_state_snapshot(watch.folder)
        return watch

    @staticmethod
    def _timestamp():
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _digest(value):
        text = json.dumps(value, sort_keys=True, default=str)
        return hashlib.sha256(text.encode()).digest()

    def observe(self, event, now):
        event_type = event.get("type")
        if event_type == "turn_start":
            self.turn_has_tool = False
        elif event_type == "turn_end":
            self.turn_has_tool = None
        elif event_type in ("tool_execution_start", "tool_execution_end"):
            start = event_type.endswith("_start")
            tool = str(event.get("toolName") or event.get("tool_name") or "")
            call_id = str(event.get("toolCallId") or event.get("call_id") or tool or "anonymous")
            arguments = event.get("args") or event.get("arguments") or {}
            status = event.get("isError") or event.get("is_error")
            # Pi brackets a model turn and all its tool calls. Streams without
            # those boundaries keep the per-call accounting.
            count_round = self.turn_has_tool is not True
            if start and self.turn_has_tool is not None and call_id not in self.inflight:
                self.turn_has_tool = True
            self._tool(start, tool, call_id, arguments, status, event.get("result"), now, count_round=count_round)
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

    def _tool(self, start, name, key, args, failed, result, now, *, count_round=True):
        if start:
            if self.round_limit_reached:
                return
            if count_round and key not in self.inflight:
                if self.rounds >= self.limits.tool_rounds:
                    self.round_limit_reached = True
                    return
                self.rounds += 1
            fingerprint = self._digest([name, args])
            is_new_progress = fingerprint != self.last_fingerprint
            if is_new_progress:
                self.last_progress_at = now
                self.last_fingerprint = fingerprint
            tool = {"name": name or None, "arguments": "[REDACTED]" if args else {},
                    "started_at": self._timestamp(), "ended_at": None, "in_flight": True}
            self.inflight.setdefault(key, (now, tool, args, is_new_progress))
            self.last_tool = self.inflight[key][1]
        else:
            started = self.inflight.pop(key, None)
            if started is None:
                return
            started_at, tool, original_args, is_new_progress = started
            tool["ended_at"] = self._timestamp()
            tool["in_flight"] = False
            # When a genuinely long-running non-duplicate tool completes (>= half stale_seconds),
            # refresh last_progress_at so it does not falsely trip the stale timer right after returning.
            if is_new_progress and (now - started_at) >= (self.limits.stale_seconds * 0.5):
                self.last_progress_at = max(self.last_progress_at, now)
            command = original_args.get("command") if isinstance(original_args, dict) else None
            if isinstance(command, str) and (match := _TEST_COMMAND.search(command)):
                self._test(match[0].strip(" ;&"), "failed" if failed else "passed", command, now)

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
        if self.round_limit_reached:
            state, last_tool = "round_limit", self.last_tool
        elif self.inflight:
            started, tool, *_ = min(self.inflight.values(), key=lambda item: item[0])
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
            "round_count": {"used": self.rounds, "max": self.limits.tool_rounds},
            "run_limit_sources": dict(self.limits.sources),
        })

    def incomplete(self, state, now):
        """Use the same evidence shape for cancellation, crashes and round stops."""
        return redact_stop_report({
            "outcome": "INCOMPLETE", "run_status": state,
            "last_tool": self.last_tool, "last_file": self.last_file, "last_test": self.last_test,
            "elapsed_seconds": max(0, round(now - self.started_at, 3)),
            "round_count": {"used": self.rounds, "max": self.limits.tool_rounds},
            "run_limit_sources": dict(self.limits.sources),
        })

    def read_timeout(self, now):
        if self.inflight:
            deadline = min(item[0] for item in self.inflight.values()) + self.limits.hard_seconds
        else:
            deadline = self.last_progress_at + self.limits.stale_seconds
        return max(0.05, min(10.0, deadline - now, self.next_snapshot_at - now))

    async def wait(self, awaitable, *, calls=None, chat_id=None):
        """Supervise a provider await without treating output as progress."""
        task = asyncio.ensure_future(awaitable)
        active = []
        if calls:
            if self.rounds >= self.limits.tool_rounds:
                self.round_limit_reached = True
            else:
                self.rounds += 1
                for index, call in enumerate(calls):
                    function = call.get("function") or call
                    args = function.get("arguments", function.get("input", {}))
                    if isinstance(args, str):
                        try:
                            args = json.loads(args)
                        except ValueError:
                            args = {}
                    key = f"provider:{self.rounds}:{index}"
                    active.append((key, function.get("name", ""), args))
                    self._tool(True, function.get("name", ""), key, args, False, None,
                               time.monotonic(), count_round=False)
        try:
            while True:
                now = time.monotonic()
                if not self.folder:
                    self.next_snapshot_at = now + 5
                if self.folder and now >= self.next_snapshot_at:
                    from distr.core.project_cli_backends.registry import _workspace_state_snapshot

                    self.observe_files(await asyncio.to_thread(_workspace_state_snapshot, self.folder), now)
                    self.next_snapshot_at = now + 5
                report = self.stop(time.monotonic())
                if report:
                    self._cancel_threads(report)
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    from distr.core.agent.loop_guard import record_provider_stop

                    await asyncio.to_thread(record_provider_stop, chat_id, report)
                    self.recorded_stop = report
                    raise ProgressStopped(report)
                done, _ = await asyncio.wait({task}, timeout=min(1, self.read_timeout(time.monotonic())))
                if done:
                    if self.cancellation_event.is_set():
                        raise ProgressStopped(await self.record_stop("interrupted", chat_id))
                    try:
                        result = task.result()
                    except Exception:
                        for key, name, args in active:
                            self._tool(False, name, key, args, True, "error", time.monotonic())
                        raise
                    for key, name, args in active:
                        self._tool(False, name, key, args, False, result, time.monotonic())
                    return result
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def stream(self, iterator, *, chat_id=None):
        iterator = aiter(iterator)
        while True:
            try:
                yield await self.wait(anext(iterator), chat_id=chat_id)
            except StopAsyncIteration:
                return

    async def record_stop(self, state, chat_id=None):
        if self.recorded_stop is None:
            from distr.core.agent.loop_guard import record_provider_stop

            self.recorded_stop = self._cancel_threads(self.incomplete(state, time.monotonic()))
            await asyncio.to_thread(record_provider_stop, chat_id, self.recorded_stop)
        return self.recorded_stop


class ProgressStopped(asyncio.CancelledError):
    """A policy stop already persisted and delivered by the shared supervisor."""

    def __init__(self, report):
        self.report = report
        super().__init__(f"Run INCOMPLETE ({report['run_status']}).")
