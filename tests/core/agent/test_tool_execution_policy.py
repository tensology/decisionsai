from types import SimpleNamespace

import pytest

from distr.core.agent.services.llm.tool_execution_policy import (
    is_mutating_tool_call,
    no_action_requested,
    remember_successful_tool_call,
    sanitized_tool_arguments,
    tool_execution_block_reason,
)


def _owner(user_text: str):
    return SimpleNamespace(
        chat_manager=None,
        _messages=[{"role": "user", "content": user_text}],
    )


def test_explicit_no_action_blocks_mutation_but_allows_read() -> None:
    text = "Don't try to do anything. Try and suss out what's going on."
    owner = _owner(text)

    assert no_action_requested(text)
    assert tool_execution_block_reason(
        owner,
        "google_workspace",
        {"action": "create_calendar_event"},
        text,
    ).startswith("Blocked mutation")
    assert tool_execution_block_reason(
        owner,
        "google_workspace",
        {"action": "get_calendar_events"},
        text,
    ) == ""


def test_positive_dont_forget_request_is_not_treated_as_no_action() -> None:
    text = "Don't forget to create the calendar event."
    assert not no_action_requested(text)


@pytest.mark.parametrize(
    "text",
    [
        "Edit the image: change the background to a beach at sunset, don't change anything else.",
        "Change the ceramic vase from cobalt blue to terracotta, keep the rest unchanged.",
        "Preserve the rest. Edit the image to add a hat, don't touch anything else.",
        "Change the shirt to red. Change nothing else, don't touch anything else.",
        "Update the title, don't change anything else.",
        "Keep the layout, change the background to blue, don't change anything else.",
        "Don't change any other elements, change the background to blue.",
    ],
)
def test_image_edit_preservation_clauses_do_not_block(text: str) -> None:
    assert not no_action_requested(text)
    assert tool_execution_block_reason(
        _owner(text),
        "image_generator",
        {"action": "edit", "prompt": "edit the image preserving the rest"},
        text,
    ) == ""


@pytest.mark.parametrize(
    "text",
    [
        "Change nothing, don't touch anything else.",
        "Don't change anything.",
        "Don't touch anything.",
        "Don't delete the ticket.",
    ],
)
def test_genuine_no_action_freeze_still_blocks(text: str) -> None:
    assert no_action_requested(text)
    assert tool_execution_block_reason(
        _owner(text),
        "image_generator",
        {"action": "edit", "prompt": "edit the image"},
        text,
    ).startswith("Blocked mutation")


def test_mailshot_delete_requires_a_user_request_and_blocks_keyboard_delete():
    text = "Can you delete that Ster-Kinekor mail?"
    owner = _owner(text)
    call = {"action": "delete_mail", "params": {"message_id": "email-example"}, "approved": True}
    assert tool_execution_block_reason(owner, "tensology_workspace", call, text) == ""
    assert tool_execution_block_reason(
        owner, "text_editing", {"operation": "delete"}, text,
    ).startswith("Blocked mailbox delete")
    assert tool_execution_block_reason(
        owner, "text_editing", {"operation": "delete"}, "Delete the selected text.",
    ) == ""
    assert tool_execution_block_reason(
        owner, "tensology_workspace", call, "Show me the latest Mailshot email.",
    ).startswith("Needs confirmation")


def test_successful_single_mutation_cannot_repeat_in_same_turn() -> None:
    text = "Create the calendar event."
    owner = _owner(text)
    first = {
        "action": "create_calendar_event",
        "params": {"start_time": "2026-10-07T12:30:00"},
    }
    changed = {
        "action": "create_calendar_event",
        "params": {"start_time": "2026-10-07T14:30:00"},
    }

    assert tool_execution_block_reason(owner, "google_workspace", first, text) == ""
    remember_successful_tool_call(owner, "google_workspace", first, text, "Event created")

    assert "exact tool call" in tool_execution_block_reason(
        owner, "google_workspace", first, text
    )
    assert "already succeeded" in tool_execution_block_reason(
        owner, "google_workspace", changed, text
    )


def test_explicit_multiple_request_allows_distinct_mutations() -> None:
    text = "Create two calendar events."
    owner = _owner(text)
    first = {"action": "create_calendar_event", "params": {"summary": "One"}}
    second = {"action": "create_calendar_event", "params": {"summary": "Two"}}

    remember_successful_tool_call(owner, "google_workspace", first, text, "Event created")

    assert tool_execution_block_reason(owner, "google_workspace", second, text) == ""
    assert "exact tool call" in tool_execution_block_reason(
        owner, "google_workspace", first, text
    )


def test_successful_read_can_repeat_exactly_in_same_turn() -> None:
    text = "Read the email and turn it into calendar blocks."
    owner = _owner(text)
    read = {
        "action": "read_email",
        "params": {"message_id": "message-one"},
    }

    assert tool_execution_block_reason(owner, "google_workspace", read, text) == ""
    remember_successful_tool_call(owner, "google_workspace", read, text, "Email body")

    assert tool_execution_block_reason(owner, "google_workspace", read, text) == ""


def test_distinct_reads_remain_allowed_in_same_turn() -> None:
    text = "Read both matching emails."
    owner = _owner(text)
    first = {"action": "read_email", "params": {"message_id": "message-one"}}
    second = {"action": "read_email", "params": {"message_id": "message-two"}}

    remember_successful_tool_call(owner, "google_workspace", first, text, "First body")

    assert tool_execution_block_reason(owner, "google_workspace", second, text) == ""


def test_distinct_read_only_execute_code_lookups_remain_allowed() -> None:
    text = "Look inside Booking Portal for RabbitMQ and publication messaging."
    owner = _owner(text)
    listing = {
        "code": "import os; print(os.listdir('/tmp/project'))",
        "description": "List project files",
    }
    search = {
        "code": (
            "import os; "
            "[print(path) for path, _, files in os.walk('/tmp/project') "
            "for name in files if 'rabbitmq' in name.lower()]"
        ),
        "description": "Search project files",
    }

    assert not is_mutating_tool_call("execute_code", listing)
    remember_successful_tool_call(owner, "execute_code", listing, text, "Files listed")

    assert not is_mutating_tool_call("execute_code", search)
    assert tool_execution_block_reason(owner, "execute_code", search, text) == ""


def test_execute_code_writes_keep_mutation_replay_protection() -> None:
    text = "Create the report."
    owner = _owner(text)
    first = {
        "code": "open('/tmp/report.txt', 'w').write('first')",
        "description": "Create report",
    }
    changed = {
        "code": "open('/tmp/report.txt', 'w').write('second')",
        "description": "Replace report",
    }

    assert is_mutating_tool_call("execute_code", first)
    remember_successful_tool_call(owner, "execute_code", first, text, "Report created")

    assert "already succeeded" in tool_execution_block_reason(
        owner, "execute_code", changed, text
    )


def test_mutation_classification_covers_multiplexed_and_named_tools() -> None:
    assert not is_mutating_tool_call("google_workspace", {"action": "check_inbox"})
    assert is_mutating_tool_call("google_workspace", {"action": "send_email"})
    assert not is_mutating_tool_call("list_projects", {})
    assert is_mutating_tool_call("create_ticket", {})
    assert is_mutating_tool_call("create_ticket", {"action": "merge_ticket"})
    assert is_mutating_tool_call("create_ticket", {"action": "merge_ticket", "keep_id": 1, "duplicate_id": 2})
    assert not is_mutating_tool_call("create_ticket", {"action": "list_tickets"})


def test_audit_arguments_redact_secrets_and_free_text() -> None:
    clean = sanitized_tool_arguments(
        {
            "action": "send_email",
            "api_key": "secret",
            "params": {"to": "person@example.com", "body": "hello"},
            "last_user_message": "send it",
        }
    )

    assert clean["api_key"] == "<redacted>"
    assert clean["params"]["body"] == "<redacted 5 chars>"
    assert clean["last_user_message"] == "<redacted 7 chars>"


def test_scoped_board_restriction_is_not_treated_as_no_action() -> None:
    text = (
        "List the tickets on board 40. Move ticket #345 to QA. "
        "Do not touch any other board, project, or ticket. "
        "Do not delete anything on another board."
    )
    assert not no_action_requested(text)
    assert tool_execution_block_reason(
        _owner(text),
        "create_ticket",
        {"action": "move_ticket", "ticket_id": 345, "lane_name": "QA"},
        text,
    ) == ""
    assert tool_execution_block_reason(
        _owner(text),
        "create_ticket",
        {"action": "merge_ticket", "keep_id": 346, "duplicate_id": 347},
        text,
    ) == ""


def test_plain_dont_touch_anything_still_blocks() -> None:
    text = "Don't touch anything."
    assert no_action_requested(text)
    assert tool_execution_block_reason(
        _owner(text),
        "create_ticket",
        {"action": "move_ticket", "ticket_id": 345, "lane_name": "QA"},
        text,
    ).startswith("Blocked mutation")


def test_rag_memory_no_action_phrase_does_not_block_current_request() -> None:
    from distr.core.agent.services.llm.oracle_context import RAG_HEADER, USER_REQUEST_MARKER

    request = "Move ticket #343 to QA and merge ticket #345 into ticket #344."
    text = (
        f"{RAG_HEADER}\n"
        "Remembered note: Don't try to do anything until this is confirmed.\n"
        f"{USER_REQUEST_MARKER}"
        f"{request}"
    )
    assert no_action_requested(
        "Don't try to do anything until this is confirmed."
    )
    assert not no_action_requested(text)
    assert tool_execution_block_reason(
        _owner(text),
        "create_ticket",
        {"action": "move_ticket", "ticket_id": 343, "lane_name": "QA"},
        text,
    ) == ""


def test_plan_first_wrapper_does_not_block_requested_mutations() -> None:
    from distr.core.agent.plan_step import plan_instruction, with_plan_step

    request = (
        "List the tickets, then move ticket #343 to QA, "
        "and merge ticket #345 into ticket #344."
    )
    wrapped, planned = with_plan_step(request, request)
    assert planned
    assert "[PLAN FIRST]" in wrapped
    # The old plan wording ("change anything the user did not ask for") used
    # to make no_action_requested(True) on every multi-step ticket request.
    assert not no_action_requested(wrapped)
    assert tool_execution_block_reason(
        _owner(wrapped),
        "create_ticket",
        {"action": "move_ticket", "ticket_id": 343, "lane_name": "QA"},
        wrapped,
    ) == ""
    assert tool_execution_block_reason(
        _owner(wrapped),
        "create_ticket",
        {"action": "merge_ticket", "keep_id": 344, "duplicate_id": 345},
        wrapped,
    ) == ""
    # Historical wrapper text must also be ignored when it is only a suffix.
    legacy = (
        request
        + "\n\n[PLAN FIRST] This request has several steps. Do not start a "
        "workflow, send anything, or change anything the user did not ask for."
    )
    assert not no_action_requested(legacy)
    assert tool_execution_block_reason(
        _owner(legacy),
        "create_ticket",
        {"action": "merge_ticket", "keep_id": 344, "duplicate_id": 345},
        legacy,
    ) == ""


def test_domain_tool_envelope_calls_are_keyed_by_inner_tool() -> None:
    text = "Create the audio file on my desktop."
    owner = _owner(text)
    clipboard_call = {
        "tool_name": "clipboard_action",
        "arguments": {"action": "set", "content": "The message"},
    }
    save_call = {
        "tool_name": "save_audio",
        "arguments": {"content": "The message", "destination": "desktop"},
    }

    assert tool_execution_block_reason(owner, "call_domain_tool", clipboard_call, text) == ""
    remember_successful_tool_call(
        owner, "call_domain_tool", clipboard_call, text, "Clipboard updated (11 characters)."
    )

    # A different inner tool in the same envelope must not be blocked as a repeated mutation.
    assert tool_execution_block_reason(owner, "call_domain_tool", save_call, text) == ""
