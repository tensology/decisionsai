"""Regression tests for macOS global hotkeys (avatar/oracle size, skin nav, web shortcuts)."""
from __future__ import annotations

from pynput.keyboard import Key, KeyCode

from distr.gui.oracle.global_ptt_hotkey import GlobalPttHotkeyListener


def _make_listener(events: list[str]) -> GlobalPttHotkeyListener:
    return GlobalPttHotkeyListener(
        on_combo_pressed=lambda: events.append("ptt_pressed"),
        on_combo_released=lambda: events.append("ptt_released"),
        get_enabled=lambda: True,
        get_combo=lambda: {"option", "command"},
        get_size_down_combo=lambda: ("control_command", "down_arrow"),
        get_size_up_combo=lambda: ("control_command", "up_arrow"),
        get_record_toggle_combo=lambda: ("option_command", "s"),
        get_action_combos=lambda: {
            "skin_prev": ("control_command", "left_arrow"),
            "skin_next": ("control_command", "right_arrow"),
            "skin_select_1": ("option_command", "1"),
            "open_chat": ("control_shift", "c"),
            "open_preferences": ("control_shift", "p"),
        },
        on_size_down=lambda: events.append("size_down"),
        on_size_up=lambda: events.append("size_up"),
        on_record_toggle=lambda: events.append("record_toggle"),
        on_hotkey_action=lambda name: events.append(f"action:{name}"),
        get_dictation_combo=lambda: ("control_command", ""),
        on_dictation_pressed=lambda: events.append("dictation_pressed"),
        on_dictation_released=lambda: events.append("dictation_released"),
    )


def test_macos_vk_only_keycodes_trigger_size_skin_and_web_hotkeys():
    """macOS modified chords often arrive as KeyCode(vk=..., char=None); all must fire."""
    events: list[str] = []
    listener = _make_listener(events)

    # Control + Command + Up/Down/Left/Right via macOS virtual keycodes (char=None)
    listener._on_press(Key.ctrl)
    listener._on_press(Key.cmd)
    listener._on_press(KeyCode.from_vk(126))  # Up Arrow
    listener._on_release(KeyCode.from_vk(126))
    listener._on_press(KeyCode.from_vk(125))  # Down Arrow
    listener._on_release(KeyCode.from_vk(125))
    listener._on_press(KeyCode.from_vk(123))  # Left Arrow
    listener._on_release(KeyCode.from_vk(123))
    listener._on_press(KeyCode.from_vk(124))  # Right Arrow
    listener._on_release(KeyCode.from_vk(124))
    listener._on_release(Key.cmd)
    listener._on_release(Key.ctrl)

    assert "size_up" in events
    assert "size_down" in events
    assert "action:skin_prev" in events
    assert "action:skin_next" in events

    # Option + Command + 1 (vk=18) and S (vk=1) via vk-only KeyCodes
    events.clear()
    listener._on_press(Key.alt)
    listener._on_press(Key.cmd)
    listener._on_press(KeyCode.from_vk(18))  # 1
    listener._on_release(KeyCode.from_vk(18))
    listener._on_press(KeyCode.from_vk(1))   # s
    listener._on_release(KeyCode.from_vk(1))
    listener._on_release(Key.cmd)
    listener._on_release(Key.alt)

    assert "action:skin_select_1" in events
    assert "record_toggle" in events

    # Control + Shift + C (vk=8) and P (vk=35) via vk-only KeyCodes
    events.clear()
    listener._on_press(Key.ctrl)
    listener._on_press(Key.shift)
    listener._on_press(KeyCode.from_vk(8))   # c
    listener._on_release(KeyCode.from_vk(8))
    listener._on_press(KeyCode.from_vk(35))  # p
    listener._on_release(KeyCode.from_vk(35))
    listener._on_release(Key.shift)
    listener._on_release(Key.ctrl)

    assert "action:open_chat" in events
    assert "action:open_preferences" in events


def test_sync_modifiers_from_cg_flags_recovers_missed_modifier_presses():
    """Syncing modifier flags from CGEventGetFlags lets chords fire even if modifier press was missed."""
    events: list[str] = []
    listener = _make_listener(events)

    # Simulate macOS flags: kCGEventFlagMaskControl (0x40000) | kCGEventFlagMaskCommand (0x100000)
    listener._sync_modifiers_from_darwin_flags(0x40000 | 0x100000)
    listener._on_press(KeyCode.from_vk(126))  # Up Arrow without prior modifier _on_press
    listener._on_release(KeyCode.from_vk(126))

    assert "size_up" in events


def test_chord_key_on_shared_modifier_prefix_releases_accidental_dictation_or_ptt():
    """Pressing Ctrl+Cmd+Up cancels the accidental modifier-only dictation activation cleanly."""
    events: list[str] = []
    listener = _make_listener(events)

    listener._on_press(Key.ctrl)
    listener._on_press(Key.cmd)
    assert events == ["dictation_pressed"]

    listener._on_press(KeyCode.from_vk(126))  # Up Arrow -> size_up should release accidental dictation
    assert "size_up" in events
    assert "dictation_released" in events
    assert listener._dictation_active is False


def test_macos_carbon_hotkey_manager_registers_and_deduplicates_with_pynput():
    """Native Carbon RegisterEventHotKey works without Input Monitoring and dedupes against pynput."""
    import sys

    from distr.gui.oracle.macos_carbon_hotkeys import MacOSCarbonHotkeyManager

    events: list[str] = []
    listener = _make_listener(events)

    # Carbon trigger fires size_up, cancels accidental dictation, and dedupes immediate pynput duplicate
    listener._on_press(Key.ctrl)
    listener._on_press(Key.cmd)
    listener._handle_carbon_hotkey("__size_up__")
    listener._on_press(KeyCode.from_vk(126))  # duplicate pynput event within 150ms
    assert events.count("size_up") == 1
    assert "dictation_released" in events

    if sys.platform == "darwin":
        mgr = MacOSCarbonHotkeyManager(lambda _aid: None)
        assert mgr.available is True
        count = mgr.register_hotkeys(listener._collect_carbon_bindings())
        try:
            assert count >= 6, f"Expected >=6 native Carbon hotkeys registered, got {count}"
        finally:
            mgr.stop()
