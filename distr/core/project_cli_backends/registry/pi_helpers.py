"""Project CLI backend registry module: pi_helpers."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any, Callable, Optional
import uuid

from distr.core.project_cli_backends.base import (
    BackendStatus,
    BackendTaskResult,
    EventCallback,
    ProjectCliBackend,
    ProjectTask,
)

from ._runtime import reg as _reg

logger = logging.getLogger("distr.core.project_cli_backends.registry")

from .proposals import (
    PI_JSONL_STREAM_LIMIT,
    PI_WORKFLOW_REPORT_FINALIZATION_TIMEOUT_SECONDS,
    ProposalValidationError,
    _PROPOSAL_FLAGS,
    _PROPOSAL_MAX_IMAGE_BYTES,
    _PROPOSAL_MAX_IMAGE_PIXELS,
    _PROPOSAL_MAX_INPUT,
    _PROPOSAL_MAX_OUTPUT,
    _PROPOSAL_MAX_TOTAL_IMAGE_BYTES,
    _QUEUED_WORKER_SCOPE_INTERVAL,
    _WorkerScopeChanged,
    _proposal_command,
    _proposal_images,
    _proposal_preflight,
    _send_pi_proposal,
)
from .process_registry import (
    DEFAULT_BACKEND_ID,
    _BACKEND_STATUS_CACHE,
    _BACKEND_STATUS_CACHE_LOCK,
    _BACKEND_STATUS_CACHE_TTL_SECONDS,
    _BACKEND_STATUS_TOTAL_TIMEOUT_SECONDS,
    _ONE_SHOT_PROCESSES,
    _ONE_SHOT_PROCESS_LOCK,
    _abort_oneshot_process,
    _clear_oneshot_process,
    _confirm_spawned_execution,
    _confirm_ticket_execution_started,
    _find_oneshot_key,
    _kill_owned_worker_group,
    _normalize_board_id,
    _oneshot_key,
    _register_oneshot_process,
    _task_execution_id,
    _task_execution_kind,
    abort_backend_process,
    backend_process_registered,
    terminate_backend_process,
)
from .mcp_and_env import (
    DEV_MCP_SERVER_NAME,
    _BoundedCliOutput,
    _CURSOR_DEV_MCP_ENV,
    _claude_dev_mcp_args,
    _codex_dev_mcp_args,
    _compact_cli_output,
    _cursor_api_key,
    _cursor_auth_ready,
    _cursor_dev_mcp_install,
    _cursor_dev_mcp_remove,
    _cursor_mcp_keys,
    _cursor_mcp_recover,
    _cursor_mcp_state_dir,
    _decisions_api_base,
    _dev_mcp_server_spec,
    _dev_tool_env,
    _dev_tools_enabled,
    _emit,
    _enabled_dev_tool_names,
    _first_executable,
    _internal_api_token,
    _missing_required_tools_error,
    _preferred_model_error,
    _toml_str,
    _version_for,
    _with_internal_token,
)

def _pi_print_command(pi_path: str, task: ProjectTask) -> list[str]:
    """Build a terminal Pi invocation that honours the resolved workflow route."""
    # JSON mode exposes model text, tool calls and errors as they happen. Text
    # mode buffers the whole run, leaving the workflow UI with a heartbeat but
    # no evidence of whether the worker is thinking, using tools or stuck.
    command = [pi_path, "-p", "--mode", "json"]
    if task.adapter_options.get("disable_tools"):
        command.append("--no-tools")
    elif task.adapter_options.get("read_only_expected"):
        # Pi has no filesystem sandbox, but its explicit tool allowlist gives
        # planning/review workers inspection capability without bash/edit/write.
        # This prevents an overeager model from installing dependencies or
        # modifying the project while it is only meant to produce evidence.
        # The installed Pi web-search extension exposes read-only research
        # tools. Planning/review steps need these for source URLs without
        # granting bash, edit, or write access.
        read_only_tools = "read,grep,find,ls,exec"
        read_only_extension = (
            Path(__file__).resolve().parents[1]
            / "pi_extensions"
            / "read_only_exec.ts"
        )
        command.extend(["--extension", str(read_only_extension)])
        if str(task.adapter_options.get("step_role") or "").strip().lower() in {"review", "validation"}:
            read_only_tools += ",web_search,web_fetch"
        if _reg()._dev_tools_enabled(task):
            read_only_tools += "," + ",".join(sorted(_enabled_dev_tool_names(task)))
        command.extend(["--tools", read_only_tools])
        if _reg()._dev_tools_enabled(task):
            # Keep bash/edit/write off; still attach read-only Decisions tools
            # such as gmail_search.
            import os as _os
            import sys as _sys
            _os.environ.setdefault("DECISIONS_PYTHON", _sys.executable)
            command.extend([
                "--extension",
                str(Path(__file__).resolve().parents[1] / "pi_extensions" / "dev_media_tools.ts"),
            ])
    elif _reg()._dev_tools_enabled(task):
        # Development-agent media tools (image_generate, vision_analyze,
        # video_generate) via distr/core/workflow/dev_agent_tools.py.
        # computer_use is intentionally not exposed (disabled scaffold).
        import os as _os
        import sys as _sys
        _os.environ.setdefault("DECISIONS_PYTHON", _sys.executable)
        command.extend([
            "--extension",
            str(Path(__file__).resolve().parents[1] / "pi_extensions" / "dev_media_tools.ts"),
        ])
    model = str(task.model or "").strip()
    provider = str(task.adapter_options.get("model_provider") or "").strip()
    if model and model != "auto":
        # Pi's catalog has nested model ids (for example provider=kilocode,
        # model=openrouter/free). A slash therefore does not mean the provider
        # is encoded for the CLI; honour the resolved provider explicitly.
        if provider:
            command.extend(["--provider", provider])
        command.extend(["--model", model])
    if not task.adapter_options.get("disable_tools"):
        # Pi's own tools (bash/read/grep) refuse secret files and mask secret
        # values in output, the same rules as Decisions' project tools.
        command.extend([
            "--extension",
            str(Path(__file__).resolve().parents[1] / "pi_extensions" / "secret_guard.ts"),
        ])
    if task.execution_session_id and (
        task.origin in {"workflow", "development"} or task.ticket_id
    ):
        command.extend(["--session-id", _pi_workflow_session_id(task)])
    system_prompt = f"You are working on project: {task.project_name}"
    if task.origin == "workflow" or task.adapter_options.get("bounded_automation") == "email_action_items":
        output_token_budget = task.adapter_options.get("output_token_budget")
        try:
            output_token_budget = max(0, int(output_token_budget or 0))
        except (TypeError, ValueError):
            output_token_budget = 0
        if output_token_budget:
            from distr.core.ui_factory.budgets import budget_instruction

            system_prompt += "\n" + budget_instruction(
                str(task.adapter_options.get("step_role") or "workflow"),
                output_token_budget,
            )
        inspection_budget = task.adapter_options.get("inspection_budget")
        inspection_budget = inspection_budget if isinstance(inspection_budget, dict) else {}
        try:
            target_tool_calls = max(0, int(inspection_budget.get("max_tool_calls") or 0))
            hard_tool_calls = max(
                target_tool_calls,
                int(inspection_budget.get("hard_max_tool_calls") or target_tool_calls or 0),
            )
        except (TypeError, ValueError):
            target_tool_calls = 0
            hard_tool_calls = 0
        if target_tool_calls:
            system_prompt += (
                f"\nExecution budget: use at most {target_tool_calls} project-tool calls as the normal target"
                + (f" and never exceed {hard_tool_calls}" if hard_tool_calls else "")
                + ". Inspect only files needed for this ticket. Stop discovery once the expected outputs are supported; "
                "reserve context and a final turn to make the change, run focused checks, and return the workflow report. "
                "Do not spend the final available turn on another inspection command."
            )
        expected_outputs = [
            str(item).strip()
            for item in (task.adapter_options.get("expected_outputs") or [])
            if str(item).strip()
        ]
        if expected_outputs:
            system_prompt += (
                "\nBegin your final response with every exact workflow field label below. "
                "Keep each value concise; use N/A plus a ticket-specific reason when needed:\n"
                + "\n".join(f"{item}: <value>" for item in expected_outputs)
            )
        system_prompt += (
            "\nComplete only the current workflow step. Your final response must end with this "
            "plain-text contract on separate lines:\n"
            "Status: <choose exactly one: completed, failed, or needs_input>\n"
            "Summary: <specific outcome>\n"
            "Files changed: <paths or none>\n"
            "Commands run: <commands or none>\n"
            "Blockers: <details or none>\n"
            "Do not copy the alternatives into Status; choose one exact value. "
            "Do not omit Status, even when no files changed. "
            "Before the contract, start with an honest progress percentage for this step "
            "(for example \"100% done.\" only when the step is finished), then say the result "
            "in complete conversational sentences: no preamble, restated request, raw logs, or closing offers."
        )
    if not task.adapter_options.get('disable_tools'):
        system_prompt += (
            "\nTests: run pytest with exactly `" + _reg().worker_test_command(task.folder) + "`. "
            "The project virtualenv is on PATH (VIRTUAL_ENV is set), so `python -m pytest` and `pytest` use it. "
            "Never search /Users or the home directory for pytest, python or virtualenvs."
        )
    if not task.adapter_options.get('disable_tools') and task.adapter_options.get('read_only_expected'):
        system_prompt += (
            "\nRead-only verification boundary: you cannot start servers, run Playwright, or edit files in this step. "
            "Do not stop with Status: needs_input merely because live browser or Playwright screenshots cannot be captured here. "
            "Inspect the diff, run allowlisted read-only checks (pytest, node --check, git diff), record browser_evidence as "
            "N/A (deferred to live Playwright verification) unless fresh screenshots already exist in the workspace, and issue "
            "your ship_verdict from the code and test evidence."
        )
    if not task.adapter_options.get('disable_tools') and not task.adapter_options.get('read_only_expected'):
        # Pi restores the last tool declarations when resuming a session. An
        # earlier assessment must not leave a later repair without coding tools.
        command.extend(['--tools', '+read,+bash,+edit,+write,+grep,+find,+ls'])
        command.extend(['--extension', str(Path(__file__).resolve().parents[1] / 'pi_extensions' / 'checked_bash.ts')])
    # Development image attachments go in as real image input (pi ``@file``
    # arguments), so a vision-capable model sees them in the first message
    # instead of only a path plus an OCR excerpt or a separate vision tool.
    image_args = []
    if task.origin == "development":
        for raw_path in (task.adapter_options.get("development_image_paths") or [])[:8]:
            image_path = Path(str(raw_path or ""))
            if image_path.is_absolute() and image_path.is_file():
                image_args.append("@" + str(image_path))
    command.extend([
        "--append-system-prompt",
        system_prompt,
        *image_args,
        task.instruction,
    ])
    return command


def _pi_workflow_session_id(task: ProjectTask) -> str:
    """Return a stable UUID so a failed one-shot can be finalized in place."""
    if task.origin == "development" and task.chat_id:
        source = f"decisionsai-development:{task.project_id}:{task.chat_id}"
        return str(uuid.uuid5(uuid.NAMESPACE_URL, source))
    source = ":".join(
        str(value or "")
        for value in (
            "decisionsai-workflow",
            task.project_id,
            task.run_id,
            task.step_id,
            task.execution_session_id,
        )
    )
    return str(uuid.uuid5(uuid.NAMESPACE_URL, source))


def _pi_message_text(message: Any) -> str:
    """Extract assistant text from a Pi JSON event message without raw logs."""
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "".join(
        str(item.get("text") or "")
        for item in content
        if isinstance(item, dict) and item.get("type") == "text"
    )


async def _finalize_pi_workflow_session(
    *,
    pi_path: str,
    task: ProjectTask,
    on_event: Optional[EventCallback],
    prior_error: str = "",
) -> tuple[str, list[str]]:
    """Ask the same Pi session for its terminal report with tools disabled.

    Some local and hosted tool-capable models finish a one-shot immediately
    after their final tool call.  Throwing that session away causes a needless
    full replay and often a provider escalation.  Resume the exact session once
    in tool-free mode so it can summarize the work and satisfy the deterministic
    workflow contract without performing any additional project action.
    """
    expected_outputs = [
        str(item).strip()
        for item in (task.adapter_options.get("expected_outputs") or [])
        if str(item).strip()
    ]
    instruction = (
        "Finalize the current workflow step now. Do not inspect files or call tools. "
        "Use only the work and tool results already present in this session. "
        "Begin with every exact expected-output label and end with the required "
        "Status, Summary, Files changed, Commands run, and Blockers lines. "
        "If the implementation was not actually completed, choose Status: failed "
        "or Status: needs_input and state the precise blocker; never claim success."
    )
    if "completion_manifest" in {item.lower() for item in expected_outputs}:
        instruction += (
            "\nThe completion_manifest label must be ONE line of JSON: completion_manifest: "
            '{"objective": "...", "inventory": [{"id": "...", "status": "verified|excluded|blocked", '
            '"evidence": ["..."]}], "negative_space_checks": [{"passed": true, "evidence": "..."}], '
            '"journeys": [{"verified": true, "evidence": "..."}], "exclusions": [{"item": "...", "approved": true, "reason": "..."}], "blockers": [], '
            '"independent_audit": {"passed": true, "reviewed_against_original": true, "findings": []}, '
            '"verdict": "complete|incomplete"}. Use "exclusions": [] when none; each exclusion must use {"item", "approved": true, "reason"} (never {"id", "reason"}). Every inventory item whose status is not "verified" (excluded or blocked) needs its own "reason" and a matching exclusions entry whose "item" is exactly that inventory "id", with "approved": true and a reason; a differently worded exclusion does not count. Use verdict incomplete with blockers when work remains.'
        )
    prior_error = str(prior_error or "").strip() or str(task.adapter_options.get("prior_manifest_error") or "").strip() or str(task.adapter_options.get("prior_error") or "").strip()
    if prior_error:
        instruction += "\nThe previous report was rejected: " + str(prior_error).strip()[:600]
    if expected_outputs:
        instruction += "\nExpected output labels:\n" + "\n".join(
            f"{item}: <concise value>" for item in expected_outputs
        )
    command = [
        pi_path,
        "-p",
        "--mode",
        "json",
        "--session-id",
        _pi_workflow_session_id(task),
        "--no-tools",
    ]
    provider = str(task.adapter_options.get("model_provider") or "").strip()
    model = str(task.model or "").strip()
    if provider:
        command.extend(["--provider", provider])
    if model and model != "auto":
        command.extend(["--model", model])
    command.append(instruction)

    try:
        finalization_timeout = max(
            30.0,
            min(
                600.0,
                float(
                    task.adapter_options.get("report_timeout_seconds")
                    or PI_WORKFLOW_REPORT_FINALIZATION_TIMEOUT_SECONDS
                ),
            ),
        )
    except (TypeError, ValueError):
        finalization_timeout = PI_WORKFLOW_REPORT_FINALIZATION_TIMEOUT_SECONDS

    _emit(on_event, {
        "type": "workflow_report_finalization_started",
        "backend": "pi",
        "model": model or "auto",
        "message": "Worker finished its tool phase; requesting the final workflow report without tools.",
    })
    output = _BoundedCliOutput(head_limit=12_000, tail_limit=120_000)
    errors: list[str] = []
    process: asyncio.subprocess.Process | None = None
    finalization_deadline = time.monotonic() + finalization_timeout
    try:
        pi_env = dict(_reg()._enriched_cli_env())
        _reg().apply_project_venv(pi_env, task.folder)
        pi_env.setdefault("PI_CACHE_RETENTION", "long")
        process = await _reg().asyncio.create_subprocess_exec(
            *command,
            # ``pi -p`` waits for stdin EOF when stdin is an open pipe/TTY.
            stdin=asyncio.subprocess.DEVNULL,
            env=pi_env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            cwd=task.folder,
            limit=PI_JSONL_STREAM_LIMIT,
            start_new_session=True,
        )
        _reg()._register_oneshot_process(
            task.project_id,
            "pi",
            process,
            board_id=task.board_id,
            execution_id=_task_execution_id(task),
            execution_kind=_task_execution_kind(task),
        )
        assert process.stdout is not None
        while True:
            try:
                remaining = finalization_deadline - time.monotonic()
                if remaining <= 0:
                    raise asyncio.TimeoutError
                raw = await asyncio.wait_for(process.stdout.readline(), timeout=remaining)
            except asyncio.TimeoutError:
                errors.append(
                    "Pi workflow report finalization timed out after "
                    f"{int(finalization_timeout)} seconds."
                )
                process.terminate()
                break
            if not raw:
                # EOF: stdout is closed, so nothing more can arrive. Looping on
                # readline() here spun until the child was reaped.
                break
            decoded = raw.decode(errors="replace").strip()
            if not decoded:
                continue
            try:
                event = json.loads(decoded)
            except json.JSONDecodeError:
                event = {"type": "executor_output", "message": decoded[:2000]}
            if isinstance(event, dict):
                if event.get("type") == "message_end":
                    message = event.get("message")
                    if isinstance(message, dict) and message.get("role") == "assistant":
                        text = _pi_message_text(message).strip()
                        if text:
                            output.append(text + "\n\n")
                error_message = str(event.get("errorMessage") or "").strip()
                if not error_message and isinstance(event.get("message"), dict):
                    error_message = str(event["message"].get("errorMessage") or "").strip()
                if error_message:
                    errors.append(error_message)
                _emit(on_event, event)
                if event.get("type") == "agent_end":
                    break
        try:
            await asyncio.wait_for(process.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                # Never block forever on a child that ignores SIGTERM.
                process.kill()
                await process.wait()
    except Exception as exc:
        errors.append(str(exc))
    finally:
        if process is not None:
            _reg()._clear_oneshot_process(
                task.project_id,
                "pi",
                process,
                board_id=task.board_id,
                execution_id=_task_execution_id(task),
                execution_kind=_task_execution_kind(task),
            )
    final_output = output.render().strip()
    _emit(on_event, {
        "type": "workflow_report_finalization_finished",
        "backend": "pi",
        "model": model or "auto",
        "success": bool(final_output) and not errors,
        "message": (
            "Worker returned its final workflow report."
            if final_output and not errors
            else "Worker could not return a valid final workflow report."
        ),
    })
    return final_output, errors


_STATUS_SYNONYMS = {
    "completed": "completed", "complete": "completed", "done": "completed", "success": "completed",
    "successful": "completed", "succeeded": "completed", "passed": "completed", "pass": "completed", "ok": "completed",
    "failed": "failed", "fail": "failed", "failure": "failed", "error": "failed", "errored": "failed",
    "needs_input": "needs_input", "needs input": "needs_input", "needs-input": "needs_input",
    "needsinput": "needs_input", "blocked": "needs_input", "input_required": "needs_input",
}


_SANDBOX_RESULT_INSTRUCTION = (
    "Sandbox note: this Codex sandbox blocks localhost networking, so the "
    "DecisionsAI callback above may be unreachable. If it fails, skip it: your "
    "final message is captured directly from this process's output. Do not "
    "retry the callback and do not report it as a blocker. End with your "
    "workflow report ('Status: completed|failed|needs_input' plus the requested fields).\n\n"
)

_WORKER_RESULT_CONTRACT = (
    "FINAL MESSAGE CONTRACT: your last message is shown to the user and may be spoken aloud. "
    "Write it for a person: what you did, the outcome, and any evidence or blocker. Give the "
    "result, not your plan — never open with \"I'll ...\" and never mention the callback, "
    "the reporter, or this packet. If blocked, state exactly what you need in one sentence.\n"
)

_CALLBACK_BLOCKER_RE = re.compile(
    r"(?i)(callback|decisionsai|decisions_callback|127\.0\.0\.1|localhost)[^\n]{0,160}"
    r"(unreachable|not reachable|operation not permitted|connection refused|failed|blocked|sandbox)"
    r"|(unreachable|operation not permitted|connection refused)[^\n]{0,160}(callback|127\.0\.0\.1|localhost)"
)


def _strip_sandbox_callback_blockers(text: str) -> str:
    """Drop sandbox callback-reachability noise from a Codex report (item A)."""
    kept = []
    for line in str(text or "").splitlines():
        if _CALLBACK_BLOCKER_RE.search(line) and len(line) < 400:
            continue
        kept.append(line)
    return "\n".join(kept)


class _StatusMatch:
    def __init__(self, status: str):
        self._status = status

    def group(self, _index: int = 0) -> str:
        return self._status


def _extract_report_status(text: str):
    """Find the worker's terminal status tolerantly (fix2, item B).

    Accepts case variants, markdown (bold/italics/backticks/headings/list
    bullets/tables), ``Status -``/``Status =`` separators, JSON objects (plain
    or fenced) with a ``status`` key, and common synonyms. The *last* status
    wins so quoted instructions earlier in the output do not count.
    """
    found: list[str] = []
    for raw in str(text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        cleaned = re.sub(r"[*_`]", "", line)
        cleaned = re.sub(r"^[\s#>+\-]+", "", cleaned).strip()
        table = re.match(r"(?i)^\|\s*status\s*\|\s*([A-Za-z_ -]+?)\s*\|", cleaned)
        if table:
            candidate = table.group(1)
        else:
            plain = re.match(r"(?i)^(?:final\s+|workflow\s+|task\s+)?status\s*[:=\-\u2013\u2014]\s*([A-Za-z_ -]+)", cleaned)
            if not plain:
                continue
            candidate = plain.group(1)
        key = re.sub(r"\s+", " ", candidate.strip().lower()).strip(" .-")
        for option in (key, key.split(" ")[0], " ".join(key.split(" ")[:2])):
            if option in _STATUS_SYNONYMS:
                found.append(_STATUS_SYNONYMS[option])
                break
    for blob in re.findall(r"\{[^{}]*\"status\"\s*:\s*\"([^\"]+)\"[^{}]*\}", str(text or ""), flags=re.I):
        key = blob.strip().lower()
        if key in _STATUS_SYNONYMS:
            found.append(_STATUS_SYNONYMS[key])
    if not found:
        return None
    return _StatusMatch(found[-1])


def _workflow_report_error(
    output: str,
    worker_name: str,
    *,
    expected_outputs: Optional[list[str]] = None,
) -> str:
    """Require a terminal report, while accepting a complete named handoff.

    Small local models occasionally return every field requested by a workflow
    step but omit the redundant ``Status`` line.  The workflow's deterministic
    validator still checks these fields and all downstream evidence; the CLI
    adapter should not discard that useful result before validation can run.
    """
    text = str(output or "").strip()
    if not text:
        return (
            f"{worker_name} exited successfully but returned no completion report; "
            "the workflow treats this as a no-op instead of completed work."
        )
    required = [str(item).strip() for item in (expected_outputs or []) if str(item).strip()]

    def completion_manifest_error() -> str:
        if "completion_manifest" not in {name.lower() for name in required}:
            return ""
        from distr.core.completion_protocol import parse_completion_manifest

        result = parse_completion_manifest(text)
        if result.complete:
            return ""
        details = "; ".join(result.errors) or "manifest verdict is incomplete"
        if result.valid and not result.complete:
            return (
                f"{worker_name} reported an incomplete completion manifest: {details}. "
                "Retry this step after the remaining blockers are corrected, or reply 'retry' to re-run it."
            )
        return (
            f"{worker_name} returned an invalid completion manifest: {details}. "
            "Reply 'retry' to re-run this step; the worker must end with a one-line "
            "'completion_manifest: {...}' JSON object (objective, inventory, negative_space_checks, "
            "journeys, independent_audit, verdict)."
        )

    def has_named_output(name: str) -> bool:
        expected = re.sub(r"[^a-z0-9]+", " ", name.lower()).strip()
        # Small/local models frequently compress a valid handoff onto one line
        # using semicolons (``rerun_results: ...; next_action: ...``). Treat a
        # semicolon as a field boundary just like a newline, while retaining the
        # exact-label requirement so prose that merely mentions a field does not
        # satisfy the contract.
        for line in re.split(r"[;\n]", text):
            # Models commonly return ``**field:** value``, headings, list
            # items, or backticked labels. Those are presentation choices,
            # not missing workflow data.
            cleaned = re.sub(r"^[\s#>*+-]+", "", line).strip()
            cleaned = cleaned.replace("**", "").replace("__", "").replace("`", "")
            label = cleaned.split(":", 1)[0]
            normalized = re.sub(r"[^a-z0-9]+", " ", label.lower()).strip()
            if normalized == expected and ":" in cleaned:
                return True
        return False

    match = _extract_report_status(text)
    if not match:
        lowered = text.lower()
        unresolved = re.search(
            r"(?im)^\s*(?:status|blockers?)\s*:\s*(?:failed|needs[_ ]?input|.+(?:missing|blocked|cannot))\b",
            text,
        )
        has_every_named_output = bool(required) and all(has_named_output(name) for name in required)
        if has_every_named_output and not unresolved and not any(
            marker in lowered
            for marker in ("insufficient credits", "rate limit", "quota", "llm call failed")
        ):
            return completion_manifest_error()
        return (
            f"{worker_name} returned text without the required 'Status: completed' workflow report; "
            "the result remains unverified. The final message must contain a line "
            "'Status: completed' (or failed / needs_input), or JSON {\"status\": \"completed\"}."
        )
    status = match.group(1).lower()
    if status != "completed":
        return f"{worker_name} reported workflow status {status}; the step was not completed."
    missing = [name for name in required if not has_named_output(name)]
    if missing:
        return (
            f"{worker_name} reported Status: completed but omitted required workflow fields: "
            + ", ".join(missing)
            + "."
        )
    return completion_manifest_error()


def _describe_exit(worker: str, returncode: Any) -> str:
    """Explain signal exits instead of a bare negative code (fix2, item C)."""
    try:
        code = int(returncode)
    except (TypeError, ValueError):
        return f"{worker} exited with code {returncode}."
    if code < 0 or code in (130, 137, 143):
        import signal as _signal

        signum = -code if code < 0 else code - 128
        try:
            name = _signal.Signals(signum).name
        except Exception:
            name = f"signal {signum}"
        hint = {
            "SIGINT": "an interrupt (Ctrl-C or a process-group SIGINT) from outside the worker; DecisionsAI's own timeout/cancel use SIGTERM",
            "SIGTERM": "a stop request (DecisionsAI cancel/timeout, a restart, or the OS)",
            "SIGKILL": "a forced kill (memory pressure or a hard stop)",
        }.get(name, "an external signal")
        return f"{worker} was terminated by {name} (exit code {code}): {hint}."
    return f"{worker} exited with code {code}."


def _pi_workflow_report_error(
    output: str,
    *,
    expected_outputs: Optional[list[str]] = None,
) -> str:
    return _reg()._workflow_report_error(output, "Pi", expected_outputs=expected_outputs)


def _git_status_short(folder: str) -> list[str]:
    """Return a compact dirty-worktree snapshot for audit context."""
    if not folder or not os.path.isdir(folder):
        return []
    try:
        from distr.core.rtk_support import run_argv_command

        result = run_argv_command(
            # Scope inherited-repository status to the configured project
            # directory. A project may live inside the DecisionsAI checkout;
            # including the parent's unrelated dirty tree bloats every handoff
            # and makes workers reason about files outside their authority.
            ["git", "status", "--short", "--", "."],
            cwd=folder,
            timeout=8,
        )
        if result.returncode != 0:
            return []
        return [line for line in (result.stdout or "").splitlines() if line.strip()][:80]
    except Exception:
        return []


_READ_ONLY_SNAPSHOT_IGNORES = {
    ".decisions",
    # Cursor writes its dev MCP config here for every turn, including read-only
    # reviews. Counting that as a project change failed honest review steps.
    ".cursor",
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "dist",
    "build",
    "__pycache__",
    ".pytest_cache",
    ".hypothesis",
    ".mypy_cache",
    ".ruff_cache",
    ".coverage",
    "htmlcov",
}


def _workspace_state_snapshot(folder: str) -> dict[str, tuple[int, int]]:
    """Capture a cheap file-state map for read-only workflow enforcement.

    Git porcelain collapses a whole new directory to ``?? directory/``. That
    misses writes inside already-untracked copied trees, so read-only planning
    and review steps also compare path, size and mtime while excluding dependency
    build directories, and Decisions' own durable memory metadata. The map
    stays in-process and only its compact delta is persisted.
    """
    snapshot: dict[str, tuple[int, int]] = {}
    if not folder or not os.path.isdir(folder):
        return snapshot
    root = os.path.abspath(folder)
    ignored_runtime_roots: set[str] = set()
    try:
        # In a source checkout DecisionsAI's runtime database may live below
        # the repository root. Workflow/event writes are observability, not a
        # worker mutating the audited project, and must not create a false
        # read-only violation. Ignore the exact configured runtime root only;
        # a project's own ordinary ``db`` directory remains fully observed.
        from distr.core.paths import DB_DIR

        runtime_root = os.path.abspath(str(DB_DIR))
        if os.path.commonpath([root, runtime_root]) == root:
            ignored_runtime_roots.add(runtime_root)
    except (OSError, ValueError):
        pass
    try:
        for current, dirs, files in os.walk(root):
            current_abs = os.path.abspath(current)
            if any(
                current_abs == ignored or current_abs.startswith(ignored + os.sep)
                for ignored in ignored_runtime_roots
            ):
                dirs[:] = []
                continue
            dirs[:] = [name for name in dirs if name not in _READ_ONLY_SNAPSHOT_IGNORES]
            dirs[:] = [
                name
                for name in dirs
                if os.path.abspath(os.path.join(current_abs, name))
                not in ignored_runtime_roots
            ]
            for name in files:
                path = os.path.join(current, name)
                try:
                    stat = os.stat(path, follow_symlinks=False)
                except OSError:
                    continue
                snapshot[os.path.relpath(path, root)] = (int(stat.st_size), int(stat.st_mtime_ns))
    except OSError:
        pass
    runtime_logs = [path for path in snapshot if path.startswith(f"logs{os.sep}") and path.endswith(".log")]
    if runtime_logs:
        try:
            ignored = subprocess.run(
                ["git", "check-ignore", "-z", "--stdin"], cwd=root,
                input=b"\0".join(os.fsencode(path) for path in runtime_logs) + b"\0",
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=3, check=False,
            )
            if ignored.returncode == 0:
                for path in ignored.stdout.split(b"\0"):
                    snapshot.pop(os.fsdecode(path), None)
        except (OSError, subprocess.TimeoutExpired):
            pass
    return snapshot


def _workspace_state_delta(
    before: dict[str, tuple[int, int]],
    after: dict[str, tuple[int, int]],
    *,
    limit: int = 80,
) -> dict[str, Any]:
    added = sorted(set(after) - set(before))
    deleted = sorted(set(before) - set(after))
    modified = sorted(path for path in set(before) & set(after) if before[path] != after[path])
    return {
        "changed": bool(added or deleted or modified),
        "added": added[:limit],
        "modified": modified[:limit],
        "deleted": deleted[:limit],
        "total_changed": len(added) + len(modified) + len(deleted),
        "truncated": len(added) + len(modified) + len(deleted) > limit,
    }


async def _cli_progress_watch(task, started_at):
    if not (task.ticket_id or task.origin in {"development", "workflow"}):
        return None
    if task.adapter_options.get("bounded_automation") == "email_action_items":
        return None
    from distr.core.project_cli_backends.progress_watch import ProgressWatch
    from distr.core.workflow.run_limits import run_limits_for_scope

    limits = await asyncio.to_thread(
        run_limits_for_scope,
        chat_id=task.chat_id,
        ticket_id=task.ticket_id,
        run_id=task.run_id,
        step_id=task.step_id,
        step_role=task.adapter_options.get("step_role"),
    )
    if task.execution_session_id:
        from dataclasses import asdict
        from distr.core.kanban.project_execution import append_execution_event

        await asyncio.to_thread(append_execution_event, task.execution_session_id, "run_limits_resolved",
                                payload={"resolved_run_limits": asdict(limits)})
    snapshot = await asyncio.to_thread(_workspace_state_snapshot, task.folder)
    return ProgressWatch(limits, started_at, snapshot)


async def _check_cli_progress(watch, task, process, on_event):
    if watch is None or process.returncode is not None:
        return None
    now = time.monotonic()
    if now >= watch.next_snapshot_at or watch.stop(now):
        watch.observe_files(await asyncio.to_thread(_workspace_state_snapshot, task.folder), now)
        watch.next_snapshot_at = now + 5
    report = watch.stop(now)
    if report:
        await _reg()._abort_oneshot_process(process)
        report.update(ticket_id=task.ticket_id, run_id=task.run_id, chat_id=task.chat_id,
                      execution_session_id=task.execution_session_id)
        _emit(on_event, {"type": "backend_run_incomplete",
                         "summary": f"Run INCOMPLETE ({report['run_status']}).", **report})
    return report


def _completion_contract_error(
    result: BackendTaskResult,
    *,
    read_only_expected: bool,
    mutation_expected: bool,
    workspace_state_delta: dict[str, Any],
    normalized_result: dict[str, Any],
    required_tools_error: str = "",
) -> str:
    """Reject empty or unevidenced success before it reaches lifecycle state."""
    if not result.success or getattr(result, "waits_for_human", False):
        return ""
    if required_tools_error:
        return required_tools_error
    report_text = str(
        normalized_result.get("summary") or normalized_result.get("output") or ""
    ).strip()
    artifacts = list(normalized_result.get("artifacts") or [])
    memory_delta = (
        normalized_result.get("memory_delta")
        if isinstance(normalized_result.get("memory_delta"), dict)
        else {}
    )
    changed_files = list(memory_delta.get("changed_files") or [])
    mutation_observed = bool(
        workspace_state_delta.get("changed") or artifacts or changed_files
    )
    contract_errors: list[str] = []
    if not report_text:
        contract_errors.append("a non-empty completion report")
    if read_only_expected and workspace_state_delta.get("changed"):
        contract_errors.append("the required read-only workspace boundary")
    if mutation_expected and not mutation_observed:
        contract_errors.append("an observed project workspace change or artifact")
    if not contract_errors:
        return ""
    return "Worker claimed success without " + " and ".join(contract_errors) + "."




def __getattr__(name: str):
    return getattr(_reg(), name)
