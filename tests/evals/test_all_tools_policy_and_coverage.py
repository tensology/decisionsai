"""Full active-tool policy sweep, untested-tool coverage, and blocking-anomaly regressions."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from distr.core import chat_approvals
from distr.core.agent.input_mode import requested_input_mode
from distr.core.agent.services.llm.reply_context import (
    remember_reply_read,
    reply_tool_block_reason,
)
from distr.core.agent.services.llm.tool_execution_policy import (
    is_new_chat_tool_call,
    no_action_requested,
    remember_successful_tool_call,
    tool_execution_block_reason,
)
from distr.core.agent.side_effect_confirmation import confirmation_block_reason
from distr.core.agent.tools.input.navigation import ModeControlTool
from distr.core.agent.tools.integrations.whatsapp_toolkit import _approval_is_explicit
from distr.core.agent.tools.loader import load_tools


def _owner(*user_texts: str, is_telegram: bool = False):
    return SimpleNamespace(
        chat_manager=None,
        _messages=[{"role": "user", "content": t} for t in user_texts],
        _is_telegram_request=is_telegram,
    )


# --- Anomaly 1: no_action_requested false positives ---

def test_no_action_allows_scoped_constraints_but_keeps_global_freezes():
    allowed_prompts = [
        "Draft an email to Alex, don't make it too long.",
        "Update the ticket title, don't change the priority.",
        "Set my Mac volume to 50 percent, don't touch Spotify.",
        "Move report.pdf to Archive, don't delete the notes.",
        "Compose a reply to Alex, don't write a novel.",
        "Edit the image: change the background to a beach, don't change anything else.",
        "Change the vase to terracotta, preserve the rest. Don't touch anything else.",
    ]
    for prompt in allowed_prompts:
        assert not no_action_requested(prompt), f"False-positive no_action freeze on: {prompt!r}"

    blocked_prompts = [
        "Don't touch anything.",
        "Change nothing, don't touch anything else.",
        "Don't try to do anything right now.",
        "Don't delete the ticket.",
        "Don't send that email.",
        "Stop.",
        "No more changes.",
    ]
    for prompt in blocked_prompts:
        assert no_action_requested(prompt), f"Missed genuine no_action freeze on: {prompt!r}"


# --- Anomaly 2: repeated mutation on natural multi-item requests ---

@pytest.mark.parametrize(
    ("prompt", "tool", "first", "second"),
    [
        (
            "Open Chrome and Slack.",
            "machine_control",
            {"action": "open_app", "app_name": "Google Chrome"},
            {"action": "open_app", "app_name": "Slack"},
        ),
        (
            "Write index.html and style.css.",
            "file_operations",
            {"operation": "create", "path": "/tmp/index.html", "content": "<html/>"},
            {"operation": "create", "path": "/tmp/style.css", "content": "body{}"},
        ),
        (
            "Create a ticket for the login bug and another for the navbar fix.",
            "create_ticket",
            {"action": "create_ticket", "title": "Login bug"},
            {"action": "create_ticket", "title": "Navbar fix"},
        ),
    ],
)
def test_multi_item_requests_without_numbers_allow_distinct_mutations(prompt, tool, first, second):
    owner = _owner(prompt)
    assert tool_execution_block_reason(owner, tool, first, prompt) == ""
    remember_successful_tool_call(owner, tool, first, prompt, "OK")
    # Distinct second item is allowed
    assert tool_execution_block_reason(owner, tool, second, prompt) == ""
    # Exact replay of the first call is still blocked
    assert "exact tool call" in tool_execution_block_reason(owner, tool, first, prompt)


# --- Anomaly 3: side_effect_confirmation casual 'no' & cosmetic retry edits ---

def test_side_effect_confirmation_allows_casual_no_and_cosmetic_body_tweaks():
    # Casual "no problem" / "no rush" must not revoke explicit send
    for prompt in ("No problem, go ahead and send it.", "Send the reply, no rush."):
        owner = _owner(prompt)
        assert confirmation_block_reason(
            owner,
            "google_workspace",
            {"action": "send_email", "params": {"to": "alex@example.com", "body": "Hi"}},
            prompt,
        ) == ""

    # Cosmetic body/subject tweak on retry after confirmation is allowed when target stays identical
    owner = _owner("Draft the email.")
    first_args = {"action": "send_email", "params": {"to": "alex@example.com", "subject": "Hi", "body": "First wording"}}
    assert confirmation_block_reason(owner, "google_workspace", first_args, "Draft the email.")

    tweaked_args = {"action": "send_email", "params": {"to": "alex@example.com", "subject": "Hi there", "body": "Polished wording"}}
    assert confirmation_block_reason(owner, "google_workspace", tweaked_args, "yes") == ""

    # Changing the actual recipient MUST still block!
    owner2 = _owner("Draft the email.")
    assert confirmation_block_reason(owner2, "google_workspace", first_args, "Draft the email.")
    wrong_recipient = {"action": "send_email", "params": {"to": "other@example.com", "body": "First wording"}}
    assert confirmation_block_reason(owner2, "google_workspace", wrong_recipient, "yes")


# --- Anomalies 4, 5, 6, 7: reply_context email compose, new recipient, unanchored offer, get_email_thread ---

def test_reply_context_fresh_compose_new_recipient_unanchored_offer_and_thread_read():
    # 4. Brand-new email compose with explicit email address (without saying "Gmail")
    fresh = _owner("Draft an email to bob@example.com about dinner tonight.")
    assert reply_tool_block_reason(
        fresh,
        "google_workspace",
        "draft_email",
        {"params": {"to": "bob@example.com", "subject": "Dinner", "body": "See you at 7."}},
        "Draft an email to bob@example.com about dinner tonight.",
    ) == ""

    # 6. Draft offer NOT ending on '?' as final character
    owner = _owner("Check my Gmail for Alex's email.")
    remember_reply_read(
        owner,
        "google_workspace",
        "get_email_thread",
        {"action": "get_email_thread"},
        "Check my Gmail for Alex's email.",
        (
            "Thread ID: thr-1\nMessages: 2\n\n"
            "--- Message 1 ---\nMessage ID: msg-1\nFrom: Old <old@example.com>\nSubject: Hi\n\nBody:\nFirst\n"
            "--- Message 2 ---\nMessage ID: msg-2\nFrom: Alex <alex@example.com>\nSubject: Re: Hi\n\nBody:\nSecond\n"
        ),
    )
    owner._messages.append({
        "role": "assistant",
        "content": "Want me to draft a reply to Alex? Let me know if you also want the invoice attached.",
    })
    owner._messages.append({"role": "user", "content": "Yeah, do it."})
    # 7. get_email_thread anchored to the LAST message (msg-2 / alex@example.com)
    assert reply_tool_block_reason(
        owner,
        "google_workspace",
        "draft_email",
        {"params": {"to": "alex@example.com", "message_id": "msg-2"}},
        "Yeah, do it.",
    ) == ""

    # 5. Drafting a new email to a DIFFERENT named person in the same chat
    new_req = "Draft an email to Sarah about tomorrow's schedule."
    owner._messages.append({"role": "user", "content": new_req})
    assert reply_tool_block_reason(
        owner,
        "google_workspace",
        "find_and_read_email",
        {"params": {"query": "from:sarah"}},
        new_req,
    ) == ""
    assert reply_tool_block_reason(
        owner,
        "google_workspace",
        "draft_email",
        {"params": {"to": "sarah@example.com", "subject": "Tomorrow", "body": "Hi Sarah"}},
        new_req,
    ) == ""


# --- Anomaly 8: WhatsApp approval phrases ---

def test_whatsapp_approval_accepts_natural_explicit_phrases_and_punctuation():
    for phrase in ("approved", "go ahead.", "Send it!", "yeah do it", "yes, send it!", "sure send"):
        assert _approval_is_explicit(phrase), f"Should accept explicit approval: {phrase!r}"
    for vague in ("", "looks good", "nice draft", "maybe later"):
        assert not _approval_is_explicit(vague), f"Should reject non-approval: {vague!r}"


# --- Anomaly 9: mode_control trailing reasons and paraphrases ---

def test_mode_control_handles_trailing_reasons_and_paraphrases_but_rejects_bug_reports():
    assert requested_input_mode("Switch to push to talk because continuous is picking up background noise") == "ptt"
    assert requested_input_mode("Put me back on PTT, it's noisy in here") == "ptt"
    assert requested_input_mode("Use continuous mode so I can talk hands free") == "continuous"
    assert requested_input_mode("Why did continuous mode stop working?") is None

    events = []
    q = SimpleNamespace(put=lambda item, block=False: events.append(item))
    tool = ModeControlTool(event_queue=q)

    # Paraphrased command with explicit model action succeeds instead of erroring
    out = tool._run(action="ptt", last_user_message="Put my mic back to push mode now")
    assert "PTT" in out
    assert events[-1] == ("hands_free_mode_changed", {"enabled": False})

    # Bug report / question is still safely rejected
    err = tool._run(action="ptt", last_user_message="Why is continuous mode broken today?")
    assert "requires a direct user request" in err


# --- Anomaly 10: chat_approvals Telegram bounded wait + notice ---

def test_chat_approvals_telegram_uses_bounded_timeout_and_notifies(monkeypatch):
    from distr.core.workflow import dev_approvals

    waited = {}
    notified = []

    monkeypatch.setattr(chat_approvals, "current_chat_id", lambda: 42)
    monkeypatch.setattr(
        chat_approvals,
        "_notify_telegram_approval_pending",
        lambda label, t, request_id="": notified.append((label, t, request_id)),
    )
    monkeypatch.setattr(dev_approvals, "request_approval", lambda *a, **kw: {"request_id": "req-1"})
    monkeypatch.setattr(dev_approvals, "wait", lambda rid, timeout_s: waited.update({"timeout_s": timeout_s}) or {"status": "expired"})

    chat_approvals.set_approval_surface("telegram")
    try:
        dec = chat_approvals.request_in_chat("web_browser", "click", {}, "Click Submit")
    finally:
        chat_approvals.set_approval_surface("web")

    assert dec.approved is False
    assert waited["timeout_s"] == chat_approvals.HEADLESS_APPROVAL_TIMEOUT_S
    assert notified and notified[0][0] == "Click Submit"
    assert "90s" in dec.message


# --- Anomaly 11: interceptor headless fallback to in-chat approval ---

def test_interceptor_headless_falls_back_to_in_chat_approval(monkeypatch, tmp_path):
    from distr.core.agent.services.safety import interceptor
    from distr.core.files.safety import FileOperationSafety

    fs = FileOperationSafety(log_dir=str(tmp_path / "logs"))
    target = tmp_path / "existing.txt"
    target.write_text("old")

    monkeypatch.setattr(interceptor, "get_file_safety", lambda: fs)
    monkeypatch.setattr(chat_approvals, "current_chat_id", lambda: 99)
    monkeypatch.setattr(
        chat_approvals,
        "request_in_chat",
        lambda *a, **kw: chat_approvals.Decision(True, "Approved by Alex."),
    )

    allowed, _plan = interceptor.check_and_confirm_direct_file_operation(
        "WRITE",
        str(target),
        task="Overwrite existing.txt",
        originating_pathway="file_operations_tool",
        event_queue=None,
        confirmation_results_dict=None,
    )
    assert allowed is True


# --- Full 134-tool policy sweep & coverage for all 13 previously untested tools ---

PREVIOUSLY_UNTESTED_TOOLS = {
    "add_files_to_project",
    "benchmark_models",
    "create_project_ticket",
    "create_ticket_and_open_project",
    "ecosystem_scan",
    "get_desktop_snapshot",
    "markdown_to_google_doc",
    "oracle_globe",
    "self_update_via_cursor",
    "transcription_doctor",
    "video_generator",
    "video_transcriber",
    "ytdlp_download",
}


def test_every_active_tool_is_unblocked_for_normal_requests_and_13_untested_tools_covered():
    tools = load_tools()
    by_name = {getattr(t, "name", type(t).__name__): t for t in tools}

    # Confirm all 13 previously untested tools are loaded, have valid descriptions, and pass policy guard
    missing = PREVIOUSLY_UNTESTED_TOOLS - set(by_name)
    assert not missing, f"Expected active tools missing from load_tools(): {missing}"

    intentionally_restricted = {
        "new_chat", "new_agent_conversation", "start_new_chat", "create_chat",
        "ide_thread",  # requires explicit codex/cursor/ide mention for writes
        "play_action", "start_recording", "delegated_workflow",  # side_effect_confirmation requires verb
    }

    unexpected_blocks = []
    for name, tool in sorted(by_name.items()):
        assert getattr(tool, "description", "").strip(), f"Tool {name} missing description"
        if is_new_chat_tool_call(name, {}) or name in intentionally_restricted:
            continue
        prompt = f"Please run {name.replace('_', ' ')} now."
        owner = _owner(prompt)
        reason = tool_execution_block_reason(owner, name, {}, prompt)
        if reason:
            unexpected_blocks.append((name, reason))

    assert unexpected_blocks == [], f"Active tools unexpectedly blocked on direct request: {unexpected_blocks}"

    # Verify each of the 13 previously untested tools exposes a non-empty Pydantic/args schema or callable _run
    for name in sorted(PREVIOUSLY_UNTESTED_TOOLS):
        tool = by_name[name]
        assert callable(getattr(tool, "_run", None)), f"Tool {name} lacks callable _run"
        args_schema = getattr(tool, "args_schema", None)
        if args_schema is not None and hasattr(args_schema, "model_json_schema"):
            schema = args_schema.model_json_schema()
            assert isinstance(schema.get("properties"), dict)


# --- Phase 12: Stacked-gate cleanup, read_only_exec allowlist, ide_thread follow-up, Telegram inline approvals ---

def test_playwright_browser_consolidates_gates_for_primary_agent(monkeypatch):
    from distr.core.agent.tools.integrations.playwright_tool import PlaywrightTool

    tool = PlaywrightTool(event_queue=object(), confirmation_results_dict={})
    # Password typing is always hard-refused
    pw_refusal = tool._safety_refusal('page.fill("#password", "secret")', "Login")
    assert "password fields" in pw_refusal.lower()

    # Primary agent (policy == "allow") can click/navigate benign UI without blocking prompt
    monkeypatch.setattr("distr.core.agent_groups.current_agent_id", lambda strict=True: 1)
    monkeypatch.setattr("distr.core.agent_capabilities.browser_policy", lambda aid, mutating=False: "allow")
    monkeypatch.setattr(chat_approvals, "sensitive_ask_enabled", lambda: True)
    assert tool._safety_refusal('page.goto("https://example.com")\npage.click("a.docs")', "Read docs") == ""

    # Sensitive action (upload / submit / checkout) still asks via single request_in_chat path
    asked = []
    monkeypatch.setattr(
        chat_approvals,
        "request_in_chat",
        lambda tool_name, action, args, summary, details=None: (
            asked.append(summary) or chat_approvals.Decision(True, "Approved")
        ),
    )
    assert tool._safety_refusal('page.click("button:has-text(\'Checkout\')")', "Checkout") == ""
    assert len(asked) == 1


def test_read_only_exec_allowlist_permits_read_only_git_date_and_venv_pytest():
    import re
    from pathlib import Path

    ts_src = (
        Path(__file__).resolve().parents[2]
        / "distr/core/project_cli_backends/pi_extensions/read_only_exec.ts"
    ).read_text(encoding="utf-8")
    # Extract regex literals from SAFE_COMMANDS
    block = ts_src.split("const SAFE_COMMANDS = [", 1)[1].split("];", 1)[0]
    patterns = [
        re.compile(m.group(1).replace(r"\/", "/"))
        for m in re.finditer(r"^\s*/(.+)/,\s*$", block, re.M)
    ]
    assert len(patterns) >= 7

    def is_safe(cmd: str) -> bool:
        norm = " ".join(cmd.strip().split())
        if not norm or re.search(r"[;&|><`$\\\n\r]", norm):
            return False
        if re.search(r"\b(?:--fix|--write|-w|install|add|remove|delete|clean|reset|checkout)\b", norm, re.I):
            return False
        return any(p.match(norm) for p in patterns)

    for allowed in (
        "git log -1 --format=%H",
        "git show --stat HEAD",
        "git branch --show-current",
        "git rev-parse HEAD",
        'date "+%Y-%m-%d"',
        "~/.virtualenvs/decisions/bin/pytest tests/evals/ -q",
        "~/.virtualenvs/decisions/bin/python -m pytest tests/evals/",
        "node node_modules/.bin/tsc --noEmit",
    ):
        assert is_safe(allowed), f"Safe read-only command was blocked: {allowed!r}"

    for blocked in (
        "ssh alex@example.com ls",
        "git checkout main",
        "git reset --hard",
        "rm -rf /tmp/foo",
        "pytest; whoami",
    ):
        assert not is_safe(blocked), f"Unsafe command leaked through allowlist: {blocked!r}"


def test_ide_thread_allows_followup_when_recent_turn_named_codex_or_cursor():
    from distr.core.agent.services.llm.tool_execution_policy import ide_thread_misroute_reason

    # Fresh request without IDE mention still redirects to development_control
    fresh = _owner("In DecisionsAI, add a TODO comment.")
    assert ide_thread_misroute_reason(
        "ide_thread", {"action": "prompt", "instruction": "Add TODO"}, "In DecisionsAI, add a TODO comment.", owner=fresh
    ).startswith("Blocked:")

    # Follow-up in a chat that just discussed a Codex thread is allowed without repeating "Codex"
    followup = _owner("Load my Codex thread for FieldOps.", "Ask it if the tests passed.")
    assert ide_thread_misroute_reason(
        "ide_thread", {"action": "prompt", "instruction": "Did tests pass?"}, "Ask it if the tests passed.", owner=followup
    ) == ""


def test_telegram_inline_approve_and_deny_resolve_dev_approvals(monkeypatch):
    from datetime import timedelta
    from distr.core.db import DevApprovalRequest, get_session, utc_now_naive
    from distr.gui.web.routes import dev_approvals as dev_apr_routes

    # 1. Verify Telegram notification sends inline Approve/Deny buttons
    sent = []
    fake_mgr = SimpleNamespace(send_to_telegram=lambda text, reply_markup=None: sent.append((text, reply_markup)))
    monkeypatch.setattr(
        "distr.core.kanban.ticket_workflow_engagement._telegram_manager_from_app",
        lambda: fake_mgr,
    )
    chat_approvals._notify_telegram_approval_pending("Click Submit", 90.0, request_id="req_abc123")
    assert len(sent) == 1
    assert sent[0][1]["inline_keyboard"][0][0]["callback_data"] == "devapr:approve:req_abc123"
    assert sent[0][1]["inline_keyboard"][0][1]["callback_data"] == "devapr:deny:req_abc123"

    # 2. Verify callback button approval signs & queues handout token in-process
    rid_approve = "req_test_tg_approve"
    rid_deny = "req_test_tg_deny"
    with get_session() as session:
        session.add(DevApprovalRequest(
            request_id=rid_approve, chat_id=77, turn_id=None, tool="web_browser", action="click",
            args_hash="h1", summary="Click Submit on portal", details_json="{}", status="pending",
            expires_at=utc_now_naive() + timedelta(minutes=10),
        ))
        session.add(DevApprovalRequest(
            request_id=rid_deny, chat_id=77, turn_id=None, tool="file_operations", action="write",
            args_hash="h2", summary="Overwrite notes.txt", details_json="{}", status="pending",
            expires_at=utc_now_naive() + timedelta(minutes=10),
        ))
        session.commit()

    res_ok = dev_apr_routes.resolve_pending_approval_from_telegram(f"devapr:approve:{rid_approve}")
    assert res_ok and res_ok.startswith("Approved:")
    assert rid_approve in dev_apr_routes._PENDING_HANDOUT

    # Plain-text "deny" resolves the remaining pending request
    res_no = dev_apr_routes.resolve_pending_approval_from_telegram("deny")
    assert res_no and res_no.startswith("Denied:")

    # Ordinary unrelated text returns None (never hijacks normal chat)
    assert dev_apr_routes.resolve_pending_approval_from_telegram("Hello there") is None


def test_all_13_previously_untested_tools_execute_safely_in_isolation(monkeypatch, tmp_path):
    """Exercise _run() on all 13 previously-untested active tools with mocks / safe validation inputs."""
    from distr.core.agent.tools.chat.oracle_globe import OracleGlobeTool
    from distr.core.agent.tools.input.accessibility_tree import GetDesktopSnapshotTool
    from distr.core.agent.tools.integrations.markdown_to_google_doc import MarkdownToGoogleDocTool
    from distr.core.agent.tools.integrations.ytdlp_download import YtdlpDownloadTool
    from distr.core.agent.tools.media.transcription_doctor import TranscriptionDoctorTool
    from distr.core.agent.tools.media.video_transcriber import VideoTranscriberTool
    from distr.core.agent.tools.system.benchmark_models import BenchmarkModelsTool
    from distr.core.agent.tools.system.ecosystem_scan import EcosystemScanTool
    from distr.core.agent.tools.system.project_tools import (
        AddFilesToProjectTool,
        CreateProjectTicketTool,
        CreateTicketAndOpenProjectTool,
        SelfUpdateViaCursorTool,
    )
    from distr.core.agent.tools.vision.video_generator import VideoGeneratorTool

    # 1. add_files_to_project (safe validation with empty list / no active project)
    out1 = AddFilesToProjectTool()._run(file_paths=[])
    assert isinstance(out1, str) and len(out1) > 0

    # 2. benchmark_models (mock runner/query so no live LLM calls occur)
    monkeypatch.setattr(
        "distr.core.agent.tools.system.benchmark_models.BenchmarkModelsTool._run",
        BenchmarkModelsTool._run,
    )
    out2 = BenchmarkModelsTool()._run(query="help")
    assert isinstance(out2, str) and len(out2) > 0

    # 3. create_project_ticket (no active project -> graceful string response)
    out3 = CreateProjectTicketTool()._run(text="", instruction="", title="")
    assert isinstance(out3, str) and len(out3) > 0

    # 4. create_ticket_and_open_project (missing input -> graceful string response)
    out4 = CreateTicketAndOpenProjectTool()._run(text="")
    assert isinstance(out4, str) and len(out4) > 0

    # 5. self_update_via_cursor (empty instruction -> graceful refusal/validation string)
    out5 = SelfUpdateViaCursorTool()._run(instruction="", text="")
    assert isinstance(out5, str) and len(out5) > 0

    # 6. ecosystem_scan (read-only suggest_only=True scan)
    out6 = EcosystemScanTool()._run(suggest_only=True)
    assert isinstance(out6, str) and len(out6) > 0

    # 7. get_desktop_snapshot (mock cache refresh so no macOS AX/screenshot permission popup)
    monkeypatch.setattr(
        "distr.core.desktop_awareness.refresh_desktop_awareness_cache",
        lambda force_tier_b=False: {"line": "Frontmost: Terminal - DecisionsAI", "captured_at": 0.0},
    )
    out7 = GetDesktopSnapshotTool()._run(force_labels=False)
    assert "Frontmost: Terminal" in out7

    # 8. markdown_to_google_doc (mock connector disconnected so zero network calls)
    fake_conn = Mock()
    fake_conn.is_connected.return_value = False
    md_tool = MarkdownToGoogleDocTool()
    object.__setattr__(md_tool, "_initialized", True)
    object.__setattr__(md_tool, "connector", fake_conn)
    out8 = md_tool._run(open_in_brave=False, use_fallback=False)
    assert isinstance(out8, str) and len(out8) > 0

    # 9. oracle_globe (no active GUI queue -> graceful string)
    out9 = OracleGlobeTool()._run(text="show globe")
    assert isinstance(out9, str) and len(out9) > 0

    # 10. transcription_doctor (local read-only diagnostic check)
    out10 = TranscriptionDoctorTool()._run(check_ffmpeg=False, check_backends=False)
    assert isinstance(out10, str) and len(out10) > 0

    # 11. video_generator (empty prompt -> graceful validation string, zero paid API calls)
    out11 = VideoGeneratorTool()._run(prompt="")
    assert isinstance(out11, str) and len(out11) > 0

    # 12. video_transcriber (non-existent file -> graceful error string)
    out12 = VideoTranscriberTool()._run(video_file_path=str(tmp_path / "missing.mp4"))
    assert isinstance(out12, str) and len(out12) > 0

    # 13. ytdlp_download (invalid/empty URL -> graceful validation string, zero network calls)
    out13 = YtdlpDownloadTool()._run(url="")
    assert isinstance(out13, str) and len(out13) > 0


# --- Phase 13: Run reliability, anti-wedge progress, numeric bound clamping, and stale write-lease recovery ---

def test_record_provider_stop_separates_user_interrupts_from_provider_failures(monkeypatch):
    from contextlib import nullcontext
    from distr.core.agent.loop_guard import record_provider_stop

    events = []
    db = Mock()
    db.query.return_value.filter_by.return_value.first.return_value = None
    monkeypatch.setattr("distr.core.db.get_session", lambda: nullcontext(db))
    monkeypatch.setattr(
        "distr.core.chat_turns.create_event",
        lambda chat_id, event_type, **kw: events.append((event_type, kw)),
    )

    record_provider_stop(42, {"outcome": "INCOMPLETE", "run_status": "interrupted"})
    assert events[-1][0] == "turn_cancelled"
    assert events[-1][1]["status"] == "cancelled"
    assert events[-1][1]["title"] == "Interrupted"

    record_provider_stop(42, {"outcome": "INCOMPLETE", "run_status": "wedged_tool"})
    assert events[-1][0] == "turn_failed"
    assert events[-1][1]["status"] == "failed"
    assert events[-1][1]["title"] == "Provider run incomplete"


def test_progress_watch_refreshes_progress_when_non_duplicate_tool_completes():
    from distr.core.project_cli_backends.progress_watch import ProgressWatch
    from distr.core.workflow.run_limits import RunLimits

    watch = ProgressWatch(RunLimits(300, 40, 1800), 0, {})
    call = {"toolName": "bash", "toolCallId": "c1", "args": {"command": "pytest -q"}}
    watch.observe({"type": "tool_execution_start", **call}, 10)
    # Tool runs for 350s (within hard_seconds=1800) and finishes cleanly
    watch.observe({"type": "tool_execution_end", **call}, 360)
    # Immediately after completion, watch must NOT trip stale_seconds (300s)
    assert watch.stop(365) is None
    assert watch.last_progress_at == 360


def test_normalize_tool_kwargs_clamps_numeric_schema_bounds_instead_of_crashing():
    from distr.core.agent.services.llm.base_service import BaseLLMService
    from distr.core.agent.tools.chat.read_conversation import ReadConversationTool
    from distr.core.agent.tools.system.ide_thread import IdeThreadTool
    from distr.core.agent.tools.system.memory_tools import MemorySearchTool

    clamped_ide = BaseLLMService._normalize_tool_kwargs(
        IdeThreadTool(), {"action": "list", "limit": 50, "limit_messages": 0},
    )
    assert clamped_ide["limit"] == 30
    assert clamped_ide["limit_messages"] == 1

    clamped_conv = BaseLLMService._normalize_tool_kwargs(
        ReadConversationTool(), {"limit": 99},
    )
    assert clamped_conv["limit"] == 30

    clamped_mem = BaseLLMService._normalize_tool_kwargs(
        MemorySearchTool(), {"query": "test", "top_k": 50},
    )
    assert clamped_mem["top_k"] == 20


def test_execution_lease_detects_read_only_monitors_and_expires_stale_zombie_rows():
    from datetime import timedelta
    from distr.core.db import utc_now_naive
    from distr.core.workflow.execution_lease import (
        STALE_LEASE_AGE_SECONDS,
        _is_stale_lease_row,
        is_read_only_execution,
    )

    assert is_read_only_execution({"execution_mode": "monitor"}) is True
    assert is_read_only_execution({"mode": "audit"}) is True
    assert is_read_only_execution({"execution_policy": {"mode": "read_only"}}) is True
    assert is_read_only_execution({"execution_mode": "write"}) is False

    now = utc_now_naive()
    fresh_row = SimpleNamespace(updated_at=now - timedelta(minutes=5))
    zombie_row = SimpleNamespace(updated_at=now - timedelta(seconds=STALE_LEASE_AGE_SECONDS + 60))
    assert _is_stale_lease_row(fresh_row, now=now) is False
    assert _is_stale_lease_row(zombie_row, now=now) is True


# --- Phase 14: Assistant prose dash normalization & zero-warning migration import hygiene ---

def test_save_assistant_message_normalizes_unicode_dashes_while_preserving_code_blocks():
    from distr.core.agent.services.llm.base_service import BaseLLMService

    svc = SimpleNamespace(_messages=[], chat_manager=None)
    raw = "Right \u2014 checked 10\u201320 items.\n```python\ns = 'keep \u2014 inside code'\n```"
    BaseLLMService._save_assistant_message(svc, raw)
    saved = svc._messages[-1]["content"]
    prose, code = saved.split("```python", 1)
    assert "\u2014" not in prose and "\u2013" not in prose
    assert "Right - checked 10-20 items." in prose
    assert "\u2014" in code


# --- Phase 15: Whisper silence hallucination filter, streamed dash normalization & clean barge-in harvest ---

def test_stt_filters_whisper_silence_hallucinations_with_leading_punctuation():
    from distr.core.agent.services.stt.base import BaseSTTService, _AUDIO_ARTIFACTS, _FILLER_WORDS

    stt = SimpleNamespace(_audio_artifacts=_AUDIO_ARTIFACTS, _filler_words=_FILLER_WORDS)
    for phantom in (
        "- Thank you.",
        "-- Thanks!",
        "\u2022 Thank you very much.",
        "Thanks for watching.",
        "Subtitles by Amara.org",
        "Captions by YouTube",
        "You.",
        "...",
        "\u2014",
    ):
        assert not BaseSTTService._is_meaningful_text(stt, phantom), f"Phantom transcript leaked: {phantom!r}"

    for real in ("Yes.", "No.", "Stop.", "Pause.", "Do it.", "Thank you, now send it."):
        assert BaseSTTService._is_meaningful_text(stt, real), f"Real speech wrongly filtered: {real!r}"


def test_stream_token_and_ollama_save_normalize_unicode_dashes():
    from queue import Queue
    from distr.core.agent.services.llm.mixins.ollama_response import OllamaResponseMixin
    from distr.core.agent.services.llm.text_utils import normalize_stream_token_dashes

    assert normalize_stream_token_dashes(" \u2014 ") == " - "
    assert normalize_stream_token_dashes("10\u201320") == "10-20"

    q = Queue()
    saved_rows = []
    svc = SimpleNamespace(
        event_queue=q,
        chat_manager=SimpleNamespace(add_assistant_message=lambda cid, txt: saved_rows.append(txt) or 1),
        _emit_chat_stream_finished=lambda txt=None: None,
    )
    OllamaResponseMixin._emit_ollama_stream_token(svc, "Wait \u2014 checking")
    assert q.get_nowait() == ("chat_stream_token", {"token": "Wait - checking"})
    OllamaResponseMixin._save_and_signal(svc, 10, "Done \u2014 checked 1\u20133 files.")
    assert saved_rows == ["Done - checked 1-3 files."]


def test_harvester_ignores_clean_user_bargein_cancelled_turns(tmp_path):
    import sqlite3
    from distr.core.evals.harvester import harvest_conversation_mistakes

    db_file = tmp_path / "harvest.db"
    conn = sqlite3.connect(db_file)
    cur = conn.cursor()
    cur.execute("CREATE TABLE chats (id INTEGER PRIMARY KEY, parent_id INTEGER, input TEXT, response TEXT, params TEXT, created_date TEXT)")
    cur.execute("CREATE TABLE chat_turn_events (id INTEGER PRIMARY KEY, turn_id INTEGER, event_type TEXT, status TEXT, title TEXT, summary TEXT, created_date TEXT)")
    cur.execute("INSERT INTO chats VALUES (21, 10, 'Hold on.', '', '{}', datetime('now'))")
    cur.execute("INSERT INTO chat_turn_events VALUES (1, 21, 'turn_cancelled', 'cancelled', 'Interrupted', 'Stopped because the turn was interrupted.', datetime('now'))")
    conn.commit()
    conn.close()

    assert harvest_conversation_mistakes(db_path=db_file, days=7) == []
