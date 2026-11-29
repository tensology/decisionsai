"""Workflow Agent Bridge — separates workflow execution from the Voice Agent.

Handles workflow completion notifications, queues run history reports to the
agent LLM via a thread-safe queue, and emits the ``workflow_finished`` signal
so the Voice Agent can react.
"""

import logging
import queue
import re
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# Module-level thread-safe queue for agent reports.
# Reports are drained by the agent when it is ready to process them.
_agent_report_queue: queue.Queue = queue.Queue(maxsize=500)


class WorkflowAgentBridge:
    """Bridge between the workflow engine and the Voice Agent."""

    def on_workflow_completed(self, session_id: int, run_result: dict) -> None:
        """Finalize a workflow run and notify the Voice Agent.

        Generates a human-readable summary from *run_result*, queues it for
        the agent LLM, and emits the ``workflow_finished`` signal.
        """
        try:
            report = self._generate_report(run_result)
            self.queue_report_to_agent(session_id, report)
            self.notify_voice_agent(session_id, report)
            logger.info(
                "WorkflowAgentBridge: completed notification for session %d",
                session_id,
            )
        except Exception as e:
            logger.error(
                "WorkflowAgentBridge: on_workflow_completed failed for session %d: %s",
                session_id,
                e,
                exc_info=True,
            )

    def queue_report_to_agent(self, session_id: int, report: str) -> None:
        """Put *report* on the thread-safe agent report queue."""
        _agent_report_queue.put({"session_id": session_id, "report": report})
        logger.debug(
            "WorkflowAgentBridge: queued report for session %d (queue size: %d)",
            session_id,
            _agent_report_queue.qsize(),
        )

    def notify_voice_agent(self, session_id: int, summary: str) -> None:
        """Emit ``workflow_finished`` signal for the Voice Agent."""
        from distr.core.signals import signal_manager

        try:
            signal_manager.workflow_finished.emit(session_id, summary)
        except RuntimeError as error:
            if "wrapped c/c++ object" in str(error).lower() and "deleted" in str(error).lower():
                # The report is already durably queued. During application or
                # test teardown Qt may destroy the signal manager before a
                # late background completion callback arrives.
                logger.debug(
                    "WorkflowAgentBridge: skipped deleted Qt signal for session %d",
                    session_id,
                )
                return
            raise
        logger.debug(
            "WorkflowAgentBridge: emitted workflow_finished for session %d",
            session_id,
        )

    @staticmethod
    def get_pending_reports(session_id: Optional[int] = None) -> List[Dict[str, Any]]:
        """Drain the queue and return pending reports.

        If *session_id* is provided, only reports for that session are returned;
        non-matching reports are put back so other sessions can consume them.
        This prevents cross-session contamination when multiple workflows run
        concurrently.
        """
        all_items: List[Dict[str, Any]] = []
        while True:
            try:
                all_items.append(_agent_report_queue.get_nowait())
            except queue.Empty:
                break

        if session_id is None:
            return all_items

        matching: List[Dict[str, Any]] = []
        for item in all_items:
            if item.get("session_id") == session_id:
                matching.append(item)
            else:
                _agent_report_queue.put(item)  # return to queue for the correct consumer
        return matching

    @staticmethod
    def _generate_report(run_result: dict) -> str:
        """Generate a human-readable summary from *run_result*."""
        packet = run_result.get("result_packet") or {}
        packet = packet if isinstance(packet, dict) else {}
        audit = packet.get("audit") or {}
        verdict = str(audit.get("final_verdict") or "").strip().lower()
        success = run_result.get("success", False) and verdict in {"", "pass"}
        cancelled = run_result.get("cancelled", False)

        steps_summary = run_result.get("steps_summary", [])

        if cancelled:
            status_line = "I stopped that run."
        elif success:
            status_line = "Done."
        else:
            status_line = "I couldn't finish this one."

        if not (success or cancelled) and run_result.get("terminal_warning"):
            from distr.core.chat_turns import redact_text

            warning = redact_text(run_result["terminal_warning"], limit=1000, preserve_paths=True)
            return f"{status_line}\n{warning}"

        if success and not cancelled and packet.get("human_summary"):
            # This is the worker's public answer, not its execution transcript.
            # Keep the substantive result instead of replacing it with step status.
            from distr.core.chat_turns import redact_text

            return redact_text(packet["human_summary"], limit=6000, preserve_paths=True)

        # Failed steps retain a useful error clue. Completed steps are summarized
        # so chat follow-ups do not receive CLI transcripts or callback payloads.
        _PASS_SNIPPET = 600
        _FAIL_SNIPPET = 900

        step_lines = []
        for i, s in enumerate(steps_summary, 1):
            title = s.get("title") or f"Step {i}"
            result = (s.get("result") or "").strip()
            status = s.get("status", "")
            st_lower = (status or "").strip().lower()
            ok = st_lower in ("completed", "passed") or (success and not st_lower)
            if result:
                lim = _PASS_SNIPPET if ok else _FAIL_SNIPPET
                short = WorkflowAgentBridge._human_step_result(result, ok=ok)
                short = short[:lim] + ("..." if len(short) > lim else "")
                if ok:
                    step_lines.append(f"{title}: {short}")
                else:
                    step_lines.append(f"{title} didn't clear: {short}")
            else:
                if ok:
                    step_lines.append(f"{title} finished.")
                else:
                    step_lines.append(f"{title} didn't clear.")

        if not step_lines:
            if cancelled:
                return f"{status_line}\nNo steps were recorded."
            from distr.core.orchestrator_user_text import humanize_orchestrator_update

            return humanize_orchestrator_update(f"{status_line}\nNo steps were recorded.")

        # Lead with the blocker in plain words when there is one. A list of step
        # statuses alone tells the user nothing about what to do next.
        blocker = WorkflowAgentBridge._extract_blocker(steps_summary)
        if blocker and not (success or cancelled):
            step_lines.insert(0, f"What stopped it: {blocker}")

        # fix2: retries of one step produce identical lines; show each once.
        counts: dict[str, int] = {}
        for line in step_lines:
            counts[line] = counts.get(line, 0) + 1
        step_lines = [
            line if count == 1 else f"{line} (repeated {count}\u00d7)"
            for line, count in counts.items()
        ]
        return f"{status_line}\n" + "\n".join(step_lines)

    @staticmethod
    def _extract_blocker(steps_summary: list) -> str:
        """Pull the concrete blocker out of worker reports, in its own words."""
        pattern = re.compile(
            r"(?im)^\s*(?:\*\*)?(?:blockers?|blocked by)(?:\*\*)?\s*:\s*(?P<body>.+?)(?=\n\s*(?:\*\*)?[A-Za-z][A-Za-z /_-]{1,40}(?:\*\*)?\s*:|\Z)",
            re.DOTALL,
        )
        for step in reversed(list(steps_summary or [])):
            text = str((step or {}).get("result") or "")
            for match in reversed(list(pattern.finditer(text))):
                body = re.sub(r"\s+", " ", match.group("body")).strip().strip("*`")
                if body:
                    return body.strip()[:300]
        return ""

    @staticmethod
    def _human_step_result(result: str, *, ok: bool = True) -> str:
        if ok:
            public_result = WorkflowAgentBridge.public_project_cli_result(result)
            if public_result:
                return public_result
        clean = re.sub(r"\s+", " ", str(result or "")).strip()
        if re.search(r"(?i)\bvoice note sent\b", clean):
            return "It sent a Telegram voice note with the requested message."
        clean = re.sub(r"(?i)^voice note sent:\s*", "Sent the Telegram voice note.", clean).strip()
        if re.search(r"(?i)\bproject cli backend:\s*", clean):
            return WorkflowAgentBridge._summarize_project_cli_result(clean, ok=ok)
        if re.search(r"(?i)\bnode --test\b|\bpytest\b|\btests?\s+\d+\b", clean):
            return WorkflowAgentBridge._summarize_test_result(clean)
        if re.search(r"(?i)\bgreen\b.*\bvalidation passed\b|\bvalidation passed\b", clean):
            return "Green evidence was recorded."
        return clean

    @staticmethod
    def public_project_cli_result(result: str) -> str:
        """Read only the public answer after the canonical project-worker header.

        Raw CLI logs and protocol messages deliberately keep the existing compact
        fallback. Reasoning/tool blocks are never promoted into a user reply.
        """
        match = re.match(
            r"\AProject CLI backend:\s*([A-Za-z0-9_-]+)\s*\n"
            r"Project:\s*[^\n]+\nStatus:\s*(?:completed|passed|success)\s*\n\s*\n(?P<body>.*)\Z",
            str(result or "").strip(), re.DOTALL | re.IGNORECASE,
        )
        if not match:
            return ""
        body = match.group("body")
        for tag in ("think", "analysis", "tool_call", "tool_result"):
            body = re.sub(rf"<{tag}\b[^>]*>.*?</{tag}\s*>", "", body, flags=re.DOTALL | re.IGNORECASE)
            body = re.sub(rf"<{tag}\b[^>]*>.*", "", body, flags=re.DOTALL | re.IGNORECASE)
        if re.search(r"(?im)^\s*(?:Reading additional input from stdin|OpenAI Codex v|callback_url\s*=|\{\s*\"(?:type|method|jsonrpc)\")", body):
            return ""
        body = re.sub(r"\[DECISIONS_STAGE:\s*[^\]]+\]", "", body, flags=re.IGNORECASE).strip()
        contract = re.search(
            r"(?ims)^Status:\s*(?:completed|passed|success)\s*\nSummary:.*\nFiles changed:.*\nCommands run:.*\nBlockers:[^\n]*(?:\n\s*)?\Z",
            body,
        )
        if contract and body[:contract.start()].strip():
            # The public answer is already above this machine handoff footer.
            body = body[:contract.start()].strip()
        if not body:
            return ""
        from distr.core.chat_turns import redact_text
        from distr.core.workflow.context_limits import compact_execution_result

        backend = match.group(1).replace("_", " ").title()
        safe = redact_text(body, limit=len(body) + 1, preserve_paths=True)
        return f"{backend}: {compact_execution_result(safe, max_chars=5500)}"

    @staticmethod
    def _summarize_project_cli_result(clean: str, *, ok: bool = True) -> str:
        backend_match = re.search(r"(?i)\bProject CLI backend:\s*([A-Za-z0-9_-]+)", clean)
        status_match = re.search(r"(?i)\bStatus:\s*([A-Za-z0-9_-]+)", clean)
        backend = backend_match.group(1).replace("_", " ").title() if backend_match else "The selected CLI backend"
        status = (status_match.group(1).lower() if status_match else "")

        if status in ("completed", "passed", "success"):
            if ok:
                return f"{backend} finished this part of the work."
            # The backend finished its turn but the step did not clear its
            # contract. Reporting "completed" here contradicted "didn't clear".
            return f"{backend} stopped before this part was finished."
        if status:
            reason = WorkflowAgentBridge._project_cli_failure_reason(clean)
            if reason:
                return f"{backend} couldn't finish this part: {reason}"
            return f"{backend} couldn't finish this part."
        return f"{backend} started working on it."

    @staticmethod
    def _project_cli_failure_reason(clean: str) -> str:
        """Extract the human reason after the ``Status:`` header (fix2)."""
        parts = re.split(r"(?i)\bStatus:\s*[A-Za-z0-9_-]+\s*", clean, maxsplit=1)
        reason = parts[1] if len(parts) > 1 else ""
        reason = re.sub(r"(?i)^\s*Tool '[^']+' failed:\s*", "", reason)
        reason = re.split(r"(?i)\s*Try next:", reason)[0].strip()
        if not reason:
            return ""
        if re.search(r"(?i)\b401\b|unauthori[sz]ed|invalid (?:api )?key|invalid jwt", reason):
            reason += " (the model provider rejected its API credentials; fix that provider key or use another route)"
        return reason[:400] + ("..." if len(reason) > 400 else "")

    @staticmethod
    def _summarize_test_result(clean: str) -> str:
        tests = WorkflowAgentBridge._extract_int_after_label(clean, "tests")
        passed = WorkflowAgentBridge._extract_int_after_label(clean, "pass")
        failed = WorkflowAgentBridge._extract_int_after_label(clean, "fail")

        if passed is not None or failed is not None:
            total = tests if tests is not None else ((passed or 0) + (failed or 0))
            return f"Validation passed: {total} tests, {failed or 0} failures." if (failed or 0) == 0 else (
                f"Validation found {failed} failing test(s) out of {total}."
            )
        if re.search(r"(?i)\bpass(ed)?\b|✔", clean):
            return "Validation checks passed."
        return "Validation checks ran."

    @staticmethod
    def _extract_int_after_label(text: str, label: str) -> Optional[int]:
        match = re.search(rf"(?i)(?:^|\s|ℹ)\b{re.escape(label)}\s+(\d+)\b", text)
        if not match:
            return None
        try:
            return int(match.group(1))
        except (TypeError, ValueError):
            return None
