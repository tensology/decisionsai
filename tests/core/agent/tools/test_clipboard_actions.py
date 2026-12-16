from unittest.mock import patch

import pytest

from distr.core.agent.tools.clipboard.clipboard_actions import ClipboardActionTool


def test_clipboard_action_extracts_set_content():
    assert ClipboardActionTool._extract_set_content("set clipboard to hello world") == "hello world"
    assert ClipboardActionTool._extract_set_content("write hello world into my clipboard") == "hello world"


def test_clipboard_action_set_writes_content():
    tool = ClipboardActionTool()

    with patch(
        "distr.core.agent.tools.clipboard.clipboard_actions.set_clipboard_content",
        return_value=True,
    ) as set_clipboard:
        result = tool._run(action="set", content="hello world")

    set_clipboard.assert_called_once_with("hello world")
    assert "Clipboard updated" in result


def test_clipboard_action_set_accepts_text_payload_when_action_explicit():
    tool = ClipboardActionTool()
    payload = "Build a Cut Room self-check loop for timing and narration alignment."

    with patch(
        "distr.core.agent.tools.clipboard.clipboard_actions.set_clipboard_content",
        return_value=True,
    ) as set_clipboard:
        result = tool._run(
            action="set",
            text=payload,
            last_user_message="Can you put that into a prompt in my clipboard?",
        )

    set_clipboard.assert_called_once_with(payload)
    assert "Clipboard updated" in result


def test_clipboard_action_set_rejects_bare_user_command_echo():
    tool = ClipboardActionTool()

    with patch(
        "distr.core.agent.tools.clipboard.clipboard_actions.set_clipboard_content",
        return_value=True,
    ) as set_clipboard:
        result = tool._run(
            action="set",
            text="Can you put that into a prompt in my clipboard?",
            last_user_message="Can you put that into a prompt in my clipboard?",
        )

    set_clipboard.assert_not_called()
    assert result.startswith("Error: No clipboard text provided")


def test_clipboard_action_set_accepts_alias_kwargs():
    tool = ClipboardActionTool()

    with patch(
        "distr.core.agent.tools.clipboard.clipboard_actions.set_clipboard_content",
        return_value=True,
    ) as set_clipboard:
        result_prompt = tool._run(action="set", prompt="Prompt payload")
        result_body = tool._run(action="write", body="Body payload")

    assert set_clipboard.call_args_list[0].args == ("Prompt payload",)
    assert set_clipboard.call_args_list[1].args == ("Body payload",)
    assert "Clipboard updated" in result_prompt
    assert "Clipboard updated" in result_body


@pytest.mark.asyncio
async def test_clipboard_action_arun_forwards_content_kwarg():
    tool = ClipboardActionTool()

    with patch(
        "distr.core.agent.tools.clipboard.clipboard_actions.set_clipboard_content",
        return_value=True,
    ) as set_clipboard:
        result = await tool._arun(action="set", content="hello async")

    set_clipboard.assert_called_once_with("hello async")
    assert "Clipboard updated" in result


def test_clipboard_action_set_can_parse_text_request():
    tool = ClipboardActionTool()

    with patch(
        "distr.core.agent.tools.clipboard.clipboard_actions.set_clipboard_content",
        return_value=True,
    ) as set_clipboard:
        result = tool._run(text="set clipboard to hello world")

    set_clipboard.assert_called_once_with("hello world")
    assert "Clipboard updated" in result


def test_pasteboard_snapshot_restores_non_text_types(monkeypatch):
    """Snapshot and restore all types using an entirely synthetic pasteboard."""
    import sys
    from types import SimpleNamespace
    from distr.core.agent.tools.clipboard import clipboard_actions

    def forbid_real_clipboard(*args, **kwargs):
        raise AssertionError("synthetic test attempted the real clipboard fallback")

    monkeypatch.setattr(clipboard_actions, "get_clipboard_content", forbid_real_clipboard)
    monkeypatch.setattr(clipboard_actions, "set_clipboard_content", forbid_real_clipboard)

    class Item:
        def __init__(self):
            self.data = {}

        @classmethod
        def alloc(cls):
            return cls()

        def init(self):
            return self

        def setData_forType_(self, data, ptype):
            self.data[ptype] = bytes(data)

        def setString_forType_(self, text, ptype):
            self.data[ptype] = text.encode()

        def types(self):
            return list(self.data)

        def dataForType_(self, ptype):
            return self.data[ptype]

    class Pasteboard:
        def __init__(self):
            self.items = []

        def generalPasteboard(self):
            return self

        def clearContents(self):
            self.items = []

        def writeObjects_(self, items):
            self.items = list(items)
            return True

        def pasteboardItems(self):
            return self.items

    NSData = SimpleNamespace(dataWithBytes_length_=lambda data, length: bytes(data[:length]))
    NSPasteboard = Pasteboard()
    NSPasteboardItem = Item
    monkeypatch.setitem(sys.modules, "AppKit", SimpleNamespace(
        NSData=NSData, NSPasteboard=NSPasteboard, NSPasteboardItem=NSPasteboardItem
    ))

    from distr.core.agent.tools.clipboard.clipboard_actions import (
        restore_pasteboard,
        snapshot_pasteboard,
    )

    original = snapshot_pasteboard()
    try:
        pb = NSPasteboard.generalPasteboard()
        pb.clearContents()
        item = NSPasteboardItem.alloc().init()
        item.setData_forType_(NSData.dataWithBytes_length_(b"secret-text", 11), "public.utf8-plain-text")
        item.setData_forType_(NSData.dataWithBytes_length_(b"PNGFAKE", 7), "public.png")
        assert pb.writeObjects_([item])

        snap = snapshot_pasteboard()
        types = {t for entry in snap for t in entry}
        assert "public.utf8-plain-text" in types
        assert "public.png" in types

        pb.clearContents()
        item2 = NSPasteboardItem.alloc().init()
        item2.setString_forType_("overwrite", "public.utf8-plain-text")
        pb.writeObjects_([item2])

        assert restore_pasteboard(snap)
        restored = snapshot_pasteboard()
        restored_map = {}
        for entry in restored:
            restored_map.update(entry)
        assert restored_map.get("public.utf8-plain-text") == b"secret-text"
        assert restored_map.get("public.png") == b"PNGFAKE"
    finally:
        restore_pasteboard(original)
