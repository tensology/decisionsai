"""Offline replay of spoken tab requests against a changing Chromium tab strip."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

from distr.core.agent.services.live import browser_tabs as bt
from distr.core.agent.services.live.live_control import WindowControl
from distr.core.agent.services.s2s.gemini_live_duplex import LiveDuplexEvent
from distr.gui.oracle.live_runtime import LiveDesktopRuntimeBridge


TAB = bt.Tab((32, 5), "Mailshot - Inbox - Brave", (180, 50), False)


@pytest.mark.parametrize("phrase", [
    "Mailshot", "mail shot", "MAIL-SHOT", "Mail Shot", "Mail.Shot",
])
def test_name_match_is_not_substring(phrase):
    assert bt.resolve([replace(TAB, title="Mailshotter"), TAB], phrase) == (TAB, "")
    assert bt.resolve([TAB, replace(TAB, target=(32, 9))], phrase)[1] == "ambiguous_tab"
    assert bt.resolve([replace(TAB, title="Mailshotter")], phrase)[1] == "tab_not_found"


@pytest.mark.parametrize("text", ["Do not open Mailshot", "Close the Mail Shot tab", "Open Notes",
                                  "Go to Mailshot and send a message", "Can you click on it?", "Open a new tab"])
def test_no_accidental_navigation(text):
    assert not bt.spoken_tab(text)


def test_browser_chrome_only():
    tab = {"AXRole": "AXRadioButton", "AXSubrole": "AXTabButton"}
    root = {"AXChildren": [{"AXRole": "AXWebArea", "AXChildren": [tab]},
                           {"AXRole": "AXButton", "AXTitle": "Mailshot"}, tab]}
    assert list(bt._tab_nodes(dict.get, root)) == [tab]


@pytest.fixture
def harness(monkeypatch):
    state = SimpleNamespace(tabs=[TAB], clicks=[], prompts=[], safe=True, approved=False, change=True)
    def click(x, y, action):
        state.clicks.append((x, y, action))
        if state.change:
            state.tabs[0] = replace(state.tabs[0], selected=True)
        return {"ok": True}
    def ask(tool, args, verdict):
        state.prompts.append(verdict.reason)
        return state.approved
    bg = SimpleNamespace(window_at=lambda *xy: (*TAB.target, 0, 0), click=click)
    monkeypatch.setattr(bt, "read_tabs", lambda *_: state.tabs)
    monkeypatch.setattr(WindowControl, "safe", lambda self: state.safe)
    monkeypatch.setattr(WindowControl, "windows", lambda self: iter([(TAB.target, "Brave Browser")]))
    bridge = LiveDesktopRuntimeBridge(background_input=bg, confirm_action=ask)
    display = SimpleNamespace(x=0, y=0, width=1920, height=1080, display_id="1")
    state.ex = bridge._build_pinned_executor(SimpleNamespace(desktop_control=True, displays=(display,)))
    state.bridge = bridge
    return state


@pytest.mark.parametrize("phrase", ["Go to Mail Shot", "Can you click on Mailshot?", "Open Mail-Shot in Brave",
                                    "Switch to the Mail Shot tab", "Click the Mailshot icon", "Take me to Mailshot",
                                    "Carl, can you open up Mailshot that's like the third tab in Brave that's in front of me?"])
def test_transcript_user_does_not_rewrite_tool_calls_and_explicit_tab_select_verifies(harness, phrase):
    harness.bridge._dispatch_event(LiveDuplexEvent("transcript_user", {"text": phrase, "final": True}))
    # Requirement 5 / AC 8: raw transcript_user must never populate _tab_intent or rewrite click into select_browser_tab.
    assert not harness.bridge._tab_intent
    harness.approved = True
    result = asyncio.run(harness.ex("select_browser_tab", {"name": "Mailshot"}))
    assert result["verification"] == "selected_tab_readback"
    assert harness.clicks == [(180, 50, "click")] and harness.prompts == ["foreground_once"]
    assert asyncio.run(harness.ex("select_browser_tab", {"name": "Mailshot"}))["already_selected"]
    assert len(harness.clicks) == 1


def test_approval_and_selection_are_distinct(harness):
    harness.safe = False
    def run():
        return asyncio.run(harness.ex("select_browser_tab", {"name": "Mail Shot"}))
    assert run()["reason"] == "foreground_denied"
    assert not harness.clicks
    harness.approved = True
    harness.change = False
    assert run()["reason"] == "tab_selection_unverified"
    assert harness.prompts == ["foreground_once"] * 2
    assert len(harness.clicks) == 1


def test_tab_moved_while_asking(harness):
    harness.safe = False
    def move(*args):
        harness.tabs[0] = replace(TAB, point=(300, 50))
        return True
    harness.bridge._custom_confirm_action = move
    result = asyncio.run(harness.ex("select_browser_tab", {"name": "Mailshot"}))
    assert result["reason"] == "tab_moved" and not harness.clicks


def test_other_named_tab_and_split_speech(harness):
    harness.approved = True
    harness.tabs = [replace(TAB, title="(3) Calendar - Work")]
    for text in ("Switch to the", "Calendar tab", ""):
        harness.bridge._dispatch_event(LiveDuplexEvent("transcript_user", {"text": text, "final": not text}))
    # Split speech in transcript_user does not hijack focus_window; explicit select_browser_tab selects Calendar.
    assert not harness.bridge._tab_intent
    assert asyncio.run(harness.ex("select_browser_tab", {"name": "Calendar"}))["ok"]
    assert len(harness.clicks) == 1
    harness.bridge._dispatch_event(LiveDuplexEvent("barge_in", {}))
    assert not harness.bridge._tab_intent


def test_scoped_navigation_and_self_correction():
    assert bt.spoken_browser("Open Mailshot", "Mailshot") == "brave"
    assert bt.spoken_browser("Open Mailshot in Chrome", "Mailshot") == "chrome"
    assert bt.spoken_tab("Can you click, can you go to Mail Shot?") == "Mailshot"
    assert bt.spoken_tab("Click the hidden Mail Shot icon") == "Mailshot"


def test_readback_uses_value_when_selected_is_missing():
    node = {"AXRole": "AXRadioButton", "AXSubrole": "AXTabButton", "AXTitle": "Notes", "AXValue": 1}
    window = {"AXChildren": [node]}
    ax = SimpleNamespace(AXUIElementCreateApplication=lambda pid: {"AXWindows": [window]})
    bg = SimpleNamespace(_ax=ax, _attr=dict.get, available=lambda: True)
    control = SimpleNamespace(bg=bg, windows=lambda: [(TAB.target, "Brave Browser")], _matches=lambda *_: True)
    assert bt.read_tabs(control, "Brave")[0].selected
    node["AXSelected"] = False
    assert not bt.read_tabs(control, "Brave")[0].selected
    assert not bt.read_tabs(control, "Chrome")


def test_existing_brave_tab_change_during_permission_invalidates_click(harness):
    harness.tabs.append(bt.Tab(TAB.target, "Calendar", (100, 50), True))

    def changed(tool, args, verdict):
        assert tool == "select_browser_tab" and args == {"name": "Mailshot"}
        harness.tabs[1] = replace(harness.tabs[1], title="Notes")
        return True

    harness.bridge._custom_confirm_action = changed
    result = asyncio.run(harness.ex("select_browser_tab", {"name": "Mailshot"}))
    assert not result["ok"] and result["reason"] == "active_tab_changed"
    assert not harness.clicks
