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
    ]
    for prompt in allowed_prompts:
        assert not no_action_requested(prompt), f"False-positive no_action freeze on: {prompt!r}"

    blocked_prompts = [
        "Don't touch anything.",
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
    monkeypatch.setattr(chat_approvals, "_notify_telegram_approval_pending", lambda label, t: notified.append((label, t)))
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
        lambda *a, **kw: chat_approvals.Decision(True, "Approved by the owner."),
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
