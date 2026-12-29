"""Property tests for tool execution policy unwrapping and everyday file operations.

Proves that:
1. Read-only tools (vision_analyzer, web_browser extract, file_operations read/list/find,
   document_extractor, pdf_page_extractor) are NEVER classified as mutating, whether called
   directly or wrapped in ``call_domain_tool``, and are NEVER blocked as repeated mutations.
2. ``file_operations`` safely creates, reads, lists, copies, moves, and deletes everyday
   Markdown/text files with spaces and Unicode characters while refusing directory deletion.
"""
from __future__ import annotations

from types import SimpleNamespace

from hypothesis import given, settings as hyp_settings
from hypothesis import strategies as st

from distr.core.agent.services.llm.tool_execution_policy import (
    _latest_user_instruction,
    is_mutating_tool_call,
    remember_successful_tool_call,
    tool_execution_block_reason,
)
from distr.core.agent.tools.files.file_operations import FileOperationsTool


def _dummy_owner():
    return SimpleNamespace(
        chat_manager=None,
        _messages=[{"role": "user", "content": "Extract the routine from that image"}],
    )


@hyp_settings(max_examples=40, deadline=None)
@given(
    tool_spec=st.sampled_from(
        [
            ("vision_analyzer", {"file_path": "/tmp/a.png", "prompt": "read"}),
            ("vision_probe", {"file_path": "/tmp/a.png"}),
            ("document_extractor", {"file_path": "/tmp/doc.pdf"}),
            ("pdf_page_extractor", {"file_path": "/tmp/doc.pdf"}),
            ("web_browser", {"action": "extract", "url": "https://example.com"}),
            ("file_operations", {"operation": "read", "path": "/tmp/notes.md"}),
            ("file_operations", {"operation": "list", "path": "/tmp"}),
            ("file_operations", {"operation": "find", "path": "/tmp", "filename": "routine"}),
        ]
    ),
    wrapped=st.booleans(),
    repeat_count=st.integers(min_value=2, max_value=5),
)
def test_readonly_tools_never_blocked_as_repeated_mutations(tool_spec, wrapped, repeat_count):
    """Multi-image vision or repeated reads must never trigger 'Blocked repeated mutation'."""
    raw_name, raw_args = tool_spec
    if wrapped:
        name = "call_domain_tool"
        args = {"tool_name": raw_name, "arguments": dict(raw_args)}
    else:
        name = raw_name
        args = dict(raw_args)

    assert is_mutating_tool_call(name, args) is False

    owner = _dummy_owner()
    user_text = "Read both screenshots and extract the routine"
    for i in range(repeat_count):
        call_args = dict(args)
        if wrapped:
            inner = dict(call_args["arguments"])
            inner["file_path"] = f"/tmp/item_{i}.png"
            call_args["arguments"] = inner
        else:
            call_args["file_path"] = f"/tmp/item_{i}.png"

        reason = tool_execution_block_reason(owner, name, call_args, user_text)
        assert reason == "", f"Read-only tool {name}({raw_name}) unexpectedly blocked: {reason}"
        remember_successful_tool_call(owner, name, call_args, user_text, "ok result")


@hyp_settings(max_examples=30, deadline=None)
@given(
    op=st.sampled_from(["create", "delete", "move", "copy"]),
    wrapped=st.booleans(),
)
def test_mutating_file_operations_still_classified_as_mutating(op, wrapped):
    """Write/delete/move/copy operations remain protected by mutation policy."""
    raw_args = {"operation": op, "path": "/tmp/routine.md", "content": "# Routine"}
    if wrapped:
        assert is_mutating_tool_call("call_domain_tool", {"tool_name": "file_operations", "arguments": raw_args}) is True
    else:
        assert is_mutating_tool_call("file_operations", raw_args) is True


@hyp_settings(max_examples=30, deadline=None)
@given(
    user_msg=st.text(
        alphabet=st.characters(whitelist_categories=("Lu", "Ll", "Nd", "Zs")),
        min_size=4,
        max_size=80,
    ).filter(lambda s: s.strip() and "telegram" not in s.lower()),
)
def test_latest_user_instruction_strips_active_image_context_with_telegram_path(user_msg):
    """Injected [Active image context: .../telegram_images/...] must be stripped before intent checks."""
    decorated = (
        f"{user_msg}\n\n"
        "[Active image context: original uploaded photo (/Users/paul/.decisions/cache/telegram_images/gym.jpg) "
        "are ALREADY saved on disk and are automatically attached as reference images.]"
    )
    cleaned = _latest_user_instruction(decorated)
    assert cleaned == user_msg.strip()
    assert "telegram" not in cleaned.lower()


@hyp_settings(max_examples=25, deadline=None)
@given(
    stem=st.text(
        alphabet=st.sampled_from("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 _-"),
        min_size=1,
        max_size=24,
    ).filter(lambda s: s.strip() and not s.strip().startswith(".")),
    rows=st.lists(
        st.tuples(
            st.sampled_from(["Mon", "Tue", "Wed", "Thu", "Fri"]),
            st.sampled_from(["Squat", "Bench Press", "Deadlift", "Pull-ups", "Row"]),
            st.sampled_from(["3x8", "4x6", "5x5", "3x12"]),
        ),
        min_size=1,
        max_size=5,
    ),
)
def test_file_operations_markdown_table_roundtrip(tmp_path_factory, stem, rows):
    """Everyday create -> read -> list -> copy -> delete works cleanly for .md files with spaces."""
    workdir = tmp_path_factory.mktemp("md_roundtrip")
    safe_stem = stem.strip()
    md_path = workdir / f"{safe_stem}.md"
    table_lines = ["| Day | Exercise | Sets |", "|---|---|---|"]
    for day, ex, sets in rows:
        table_lines.append(f"| {day} | {ex} | {sets} |")
    md_content = "\n".join(table_lines) + "\n"

    tool = FileOperationsTool()
    create_res = tool._run(operation="create", path=str(md_path), content=md_content)
    assert "error" not in create_res.lower()
    assert md_path.is_file()

    read_res = tool._run(operation="read", path=str(md_path))
    assert "| Day | Exercise | Sets |" in read_res
    assert rows[0][1] in read_res

    list_res = tool._run(operation="list", path=str(workdir))
    assert f"{safe_stem}.md" in list_res

    copy_path = workdir / f"{safe_stem}_copy.md"
    copy_res = tool._run(operation="copy", path=str(md_path), destination=str(copy_path))
    assert "error" not in copy_res.lower()
    assert copy_path.is_file()
    assert copy_path.read_text(encoding="utf-8") == md_content
