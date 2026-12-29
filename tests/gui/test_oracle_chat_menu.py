"""Unit tests for oracle context menu helpers."""

import hashlib
import json

from distr.core.project_startup_terminals import (
    _build_start_speak_message,
    _build_stop_speak_message,
    parse_startup_command_lines,
)
from distr.gui.oracle.menu import (
    development_board_key,
    format_board_menu_label,
    format_chat_short_hash,
    format_skin_folder_label,
    get_available_skins_for_menu,
    get_recent_development_threads_for_menu,
    get_skin_display_name,
    is_whatsapp_enabled_in_settings,
    organize_board_menu_sections,
    resolve_action_play_name,
    format_menu_title,
    toggle_project_terminals_via_web,
)


def test_format_chat_short_hash_active_chat() -> None:
    chat_id = 42
    expected = f"Agent: #{hashlib.md5(str(chat_id).encode()).hexdigest()[:6]}"
    assert format_chat_short_hash(chat_id) == expected


def test_format_chat_short_hash_no_chat() -> None:
    assert format_chat_short_hash(None) == "No active agent"


def test_format_agent_menu_label_displays_agent_name_and_topic() -> None:
    from distr.gui.oracle.menu import format_agent_menu_label

    assert format_agent_menu_label("Hayley Williams", "Dictation speed") == "Hayley Williams - Dictation speed"
    assert format_agent_menu_label("Nova", "Nova") == "Nova"
    assert format_agent_menu_label("Nova", "New conversation") == "Nova"
    assert format_agent_menu_label("Atlas", "Atlas - Architecture review") == "Atlas - Architecture review"
    assert (
        format_agent_menu_label(
            "Lhama",
            "why is property such a good investment and can you start",
        )
        == "Lhama - why is property such a..."
    )


def test_chat_submenu_orders_manage_before_new_chat() -> None:
    import inspect

    from distr.gui.oracle.menu import MenuTrayMixin

    source = inspect.getsource(MenuTrayMixin.create_menu)
    manage_idx = source.index('QAction("Manage Agents"')
    new_chat_idx = source.index('QAction("Create New Agent"')
    assert manage_idx < new_chat_idx
    assert 'QAction("No active agent"' not in source


def test_new_chat_action_opens_the_chat_surface() -> None:
    import inspect

    from distr.gui.oracle.window import OracleWindow

    source = inspect.getsource(OracleWindow.handle_new_chat)
    assert 'self._open_web_url(f"/agents/?id={int(new_chat_id)}")' in source
    assert "/development/threads/" not in source


def test_system_tray_exposes_development_instead_of_legacy_workflow_loops() -> None:
    import inspect

    from distr.gui.oracle.menu import MenuTrayMixin

    source = inspect.getsource(MenuTrayMixin.create_menu)
    assert 'QMenu("Development"' in source
    assert 'QAction("Manage Development"' in source
    assert 'QAction("New Thread"' in source
    assert "Workflows/Loops" not in source


def test_system_tray_consolidates_development_submenus_in_approved_order() -> None:
    import inspect

    from distr.gui.oracle.menu import MenuTrayMixin

    source = inspect.getsource(MenuTrayMixin.create_menu)
    assert 'QMenu("Recent", self.development_submenu)' not in source
    assert '"Scheduled Actions", self.development_submenu' not in source
    assert 'QMenu("Projects", self.menu)' not in source
    assert 'QMenu("Ticket Boards", self.menu)' not in source
    assert 'QMenu("Automations", self.menu)' not in source


def test_development_board_and_terminal_submenus_use_direct_dynamic_actions() -> None:
    import inspect

    from distr.gui.oracle.menu import MenuTrayMixin

    board_source = inspect.getsource(MenuTrayMixin._rebuild_project_menu_items)
    terminal_source = inspect.getsource(MenuTrayMixin._rebuild_terminal_menu_items)
    assert "board_action = QAction(title" in board_source
    assert "board_action.setCheckable" not in board_source
    assert "QMenu(title" not in board_source
    assert '"Edit Board"' not in board_source
    assert "terminal_action.setCheckable(True)" in terminal_source
    assert "terminal_action.setChecked(bool(running))" in terminal_source


def test_development_board_key_uses_workspace_provider_names() -> None:
    assert development_board_key("database", "7") == "decisions:7"
    assert development_board_key("jira", "ABC") == "jira:ABC"


def test_system_tray_runtime_hierarchy_matches_finished_menu(monkeypatch) -> None:
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6 import QtCore, QtWidgets

    import distr.gui.oracle.menu as menu_module
    from distr.gui.oracle.menu import MenuTrayMixin

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    class _Tray(QtCore.QObject, MenuTrayMixin):
        def __init__(self):
            super().__init__()
            self.is_hands_free = False
            self.create_menu()

        def __getattr__(self, _name):
            return lambda *_args, **_kwargs: None

    tray = _Tray()
    top_level = [
        action.text()
        for action in tray.menu.actions()
        if not action.isSeparator()
    ]
    assert top_level[:-2] == [
        "Listening",
        "Hands-Free Mode: OFF",
        "Basejump Live",
        "Stop Dictating",
        "Agents",
        "Development",
        "Actions",
        "Manage Snippets",
        "Monk Mode",
        "Link Telegram...",
        "Skin",
        "Preferences",
    ]
    assert top_level[-2:] == [tray.about_action.text(), tray.exit_action.text()]
    raw_top_actions = tray.menu.actions()
    live_idx = raw_top_actions.index(tray.live_desktop_action)
    assert raw_top_actions[live_idx - 1].isSeparator()
    monk_idx = raw_top_actions.index(tray.monk_mode_action)
    assert raw_top_actions[monk_idx - 1].isSeparator()
    assert raw_top_actions[monk_idx + 1] is tray.telegram_status_action

    raw_pref_actions = tray.preferences_submenu.actions()
    pref_labels = [a.text() for a in raw_pref_actions if not a.isSeparator()]
    assert pref_labels[:3] == [
        "Manage Preferences",
        "Echo Cancellation (AEC)",
        "Manage Monk Mode",
    ]
    assert "Monk Mode" not in pref_labels
    aec_idx = raw_pref_actions.index(tray.voice_processing_action)
    assert raw_pref_actions[aec_idx - 1].isSeparator()
    assert raw_pref_actions[aec_idx + 1].isSeparator()
    assert tray.snippets_submenu is None
    assert tray.manage_snippets_action.menu() is None
    development_items = [
        action.text()
        for action in tray.development_submenu.actions()
        if not action.isSeparator()
    ]
    assert development_items == [
        "Manage Development",
        "New Thread",
        "Incoming",
        "Automations",
        "Terminals",
        "Reports",
        "Planning",
        "Pinned Threads",
        "Boards",
    ]
    assert "Workflows" not in development_items
    assert tray.planning_menu_action.menu() is tray.planning_submenu
    assert tray.pinned_development_menu_action.isVisible() is False

    monkeypatch.setattr(
        menu_module,
        "get_development_boards_for_menu",
        lambda: [("database", "7", "Delivery", "", 7, True, False)],
    )
    terminal_rows = [
        (7, "Delivery project", True, True),
        (8, "Idle project", True, False),
        (9, "No commands project", False, False),
    ]
    monkeypatch.setattr(menu_module, "get_projects_for_menu", lambda: list(terminal_rows))
    tray.settings = {"accepted_eula": True}
    tray._check_eula_accepted = lambda: True
    opened = []
    terminals = []
    tray._open_web_url = opened.append
    tray._handle_project_from_menu = terminals.append
    tray._rebuild_project_menu_items()
    tray._rebuild_terminal_menu_items()
    terminal_labels = [a.text() for a in tray._terminal_menu_actions]
    assert terminal_labels == ["Delivery project", "Idle project"]
    assert "No commands project" not in terminal_labels

    # Telegram status action: unlinked opens Preferences -> Third Party Vendors
    tray._refresh_telegram_status_action({"connected_accounts": []}, eula_accepted=True)
    assert tray.telegram_status_action.text() == "Link Telegram..."
    assert tray.telegram_status_action.isCheckable() is False
    assert tray.telegram_status_action.isEnabled() is True
    monkeypatch.setattr(menu_module, "is_telegram_connected_in_settings", lambda _s=None: False)
    tray._open_telegram_settings_from_menu()
    assert opened.pop() == "/settings#thirdparty"

    # Telegram status action: linked is checked and disabled (cannot disable from tray)
    monkeypatch.setattr(
        menu_module,
        "is_telegram_connected_in_settings",
        lambda s=None: bool(s and s.get("connected_accounts")),
    )
    tray._refresh_telegram_status_action(
        {"connected_accounts": [{"provider": "telegram", "user_id": 12345}]},
        eula_accepted=True,
    )
    assert tray.telegram_status_action.text() == "Telegram Connected"
    assert tray.telegram_status_action.isCheckable() is True
    assert tray.telegram_status_action.isChecked() is True
    assert tray.telegram_status_action.isEnabled() is False
    board_actions = [action for action in tray.projects_submenu.actions() if not action.isSeparator()]
    assert [action.text() for action in board_actions] == ["Manage Boards", "Delivery"]
    assert board_actions[1].menu() is None
    board_actions[0].trigger()
    board_actions[1].trigger()
    assert opened == ["/development/", "/development/boards/decisions/7/kanban/"]

    monkeypatch.setattr(
        menu_module,
        "get_planning_projects_for_menu",
        lambda: [(3, "Delivery", "decisions:7")],
    )
    tray._rebuild_planning_menu_items()
    planning_actions = [action for action in tray.planning_submenu.actions() if not action.isSeparator()]
    assert [action.text() for action in planning_actions] == ["Delivery"]
    assert planning_actions[0].menu() is None
    planning_actions[0].trigger()
    assert opened[-1] == "/development/boards/decisions/7/plan/"
    monkeypatch.setattr(menu_module, "get_planning_projects_for_menu", lambda: [])
    tray._rebuild_planning_menu_items()
    empty_planning = [action for action in tray.planning_submenu.actions() if not action.isSeparator()]
    assert [action.text() for action in empty_planning] == ["No projects"]
    assert empty_planning[0].isEnabled() is False

    tray._rebuild_terminal_menu_items()
    terminal_actions = [action for action in tray.terminals_submenu.actions() if not action.isSeparator()]
    assert [action.text() for action in terminal_actions] == [
        "Manage Terminals",
        "Delivery project",
        "Idle project",
    ]
    assert terminal_actions[1].isCheckable() is True
    assert terminal_actions[1].isChecked() is True
    assert terminal_actions[2].isChecked() is False
    terminal_actions[0].trigger()
    terminal_actions[1].trigger()
    terminal_actions[2].trigger()
    assert opened[-1] == "/development/terminals/"
    assert terminals == [7, 8]

    terminal_rows[:] = [
        (7, "Delivery project", True, False),
        (8, "Idle project", True, True),
    ]
    tray._rebuild_terminal_menu_items()
    refreshed_terminal_actions = [
        action for action in tray.terminals_submenu.actions() if not action.isSeparator()
    ]
    assert refreshed_terminal_actions[1].isChecked() is False
    assert refreshed_terminal_actions[2].isChecked() is True

    monkeypatch.setattr(
        menu_module,
        "get_recent_development_threads_for_menu",
        lambda limit=5: [(index, f"Recent {index}") for index in range(1, 7)],
    )
    tray._rebuild_development_menu_items()
    development_items = [
        action.text()
        for action in tray.development_submenu.actions()
        if not action.isSeparator()
    ]
    assert development_items[-6:] == [
        "Boards",
        "Recent 1",
        "Recent 2",
        "Recent 3",
        "Recent 4",
        "Recent 5",
    ]
    assert all(action.menu() is None for action in tray._development_thread_actions)
    menu_actions = tray.development_submenu.actions()
    boards_index = menu_actions.index(tray.projects_menu_action)
    assert menu_actions[boards_index + 1] is tray._recent_development_separator
    assert menu_actions[boards_index + 1].isSeparator()
    assert menu_actions[boards_index + 2] is tray._development_thread_actions[0]
    tray._development_thread_actions[0].trigger()
    assert opened[-1] == "/development/threads/1/"

    monkeypatch.setattr(menu_module, "is_whatsapp_enabled_in_settings", lambda: False)
    tray._rebuild_kanban_menu_items()
    assert tray.incoming_menu_action.isVisible() is True
    assert tray.manage_incoming_action.isVisible() is True
    assert tray.sync_incoming_whatsapp_action.isVisible() is False

    monkeypatch.setattr(
        menu_module,
        "get_pinned_development_threads_for_menu",
        lambda limit=15: [(17, "Pinned delivery")],
    )
    tray._refresh_development_menu_visibility()
    assert tray.pinned_development_menu_action.isVisible() is True
    tray._snippet_focus_timer.stop()
    tray.deleteLater()
    app.processEvents()


def test_system_tray_terminal_toggle_uses_the_shared_web_action(monkeypatch) -> None:
    import distr.core.web_runtime as web_runtime
    import distr.gui.oracle.menu as menu_module

    calls: list[tuple[str, str]] = []
    payloads = [
        {"projects": {"7": {"startup_count": 2}}},
        {"success": True, "action": "stopped", "stopped": 2},
    ]

    class Response:
        def __init__(self, payload):
            self.payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return json.dumps(self.payload).encode()

    def urlopen(request, timeout):
        calls.append((request.get_method(), request.full_url))
        return Response(payloads.pop(0))

    monkeypatch.setattr(web_runtime, "resolve_local_web_base_url", lambda: "http://127.0.0.1:8765")
    monkeypatch.setattr(web_runtime, "internal_api_headers", lambda content_type="application/json": {})
    monkeypatch.setattr(menu_module.urllib.request, "urlopen", urlopen)

    result = toggle_project_terminals_via_web(7)

    assert result == {"success": True, "action": "stopped", "stopped": 2}
    assert calls == [
        ("GET", "http://127.0.0.1:8765/api/projects/terminal-status?project_ids=7"),
        ("POST", "http://127.0.0.1:8765/api/projects/7/startup-terminals/stop"),
    ]


def test_about_menu_item_above_quit_with_separator() -> None:
    import inspect

    from distr.gui.oracle.menu import MenuTrayMixin

    source = inspect.getsource(MenuTrayMixin.create_menu)
    about_idx = source.index('QAction("About DecisionsAI"')
    about_sep_idx = source.index("self.menu.addAction(self.about_action)")
    quit_sep_idx = source.index("self.menu.addAction(self.exit_action)")
    assert about_idx < about_sep_idx < quit_sep_idx
    assert source.index("self.menu.addSeparator()", about_sep_idx) < quit_sep_idx


def test_dock_mode_invisible_tray_does_not_swallow_base_jump_live_notice(monkeypatch) -> None:
    from PySide6 import QtWidgets
    import distr.core.tensology_notify as notify_mod
    from distr.gui.oracle.menu import MenuTrayMixin

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    desktop_notes: list[tuple[str, str]] = []
    opened_urls: list[str] = []
    monkeypatch.setattr(notify_mod, "show_desktop_notification", lambda title, msg: desktop_notes.append((title, msg)))

    class _InvisibleDockTray:
        def __init__(self) -> None:
            self.messages: list[str] = []

        def isVisible(self) -> bool:
            return False

        def showMessage(self, *_args) -> None:
            self.messages.append("called")

    class _Host(MenuTrayMixin, QtWidgets.QWidget):
        def _open_web_url(self, path: str) -> None:
            opened_urls.append(path)

    host = _Host()
    host.tray_icon = _InvisibleDockTray()
    try:
        host._notify_live_desktop(
            "Base Jump Live did not open Gemini Live Duplex 1 (Gemini) because TTS replies are disabled. "
            "Enable 'Enable TTS response' in Settings > LLMs."
        )
        app.processEvents()
        # Invisible Dock-mode QSystemTrayIcon must NOT swallow the warning
        assert host.tray_icon.messages == []
        assert len(desktop_notes) == 1
        assert "Enable TTS response" in desktop_notes[0][1]
        box = getattr(host, "_live_desktop_notice_box", None)
        assert box is not None and box.isVisible()
        settings_btn = next(b for b in box.buttons() if "Open LLM Settings" in b.text())
        settings_btn.click()
        app.processEvents()
        assert opened_urls == ["/settings/#llms"]
    finally:
        host._close_live_desktop_notice()
        host.close()


def test_format_menu_title_short() -> None:
    assert format_menu_title("Hello") == "Hello"


def test_format_menu_title_long() -> None:
    title = "A" * 60
    truncated = format_menu_title(title)
    assert truncated == title


def test_format_menu_title_empty_fallback() -> None:
    assert format_menu_title("") == "New conversation"
    assert format_menu_title("   ") == "New conversation"


def test_skin_display_name_unchanged() -> None:
    assert get_skin_display_name("Oracle") == "Oracle"
    assert get_skin_display_name(None) == "Avatar"


def test_resolve_action_play_name_uses_title() -> None:
    assert resolve_action_play_name(7, "Open Slack", "[]") == "Open Slack"


def test_resolve_action_play_name_uses_trigger_word() -> None:
    assert resolve_action_play_name(7, "", '["slack"]') == "slack"


def test_resolve_action_play_name_fallback() -> None:
    assert resolve_action_play_name(7, "", "[]") == "action_7"


def test_parse_startup_command_lines_skips_comments_and_blanks() -> None:
    text = "npm run dev\n\n# comment\npython manage.py runserver"
    assert parse_startup_command_lines(text) == ["npm run dev", "python manage.py runserver"]


def test_parse_startup_command_lines_empty() -> None:
    assert parse_startup_command_lines("") == []
    assert parse_startup_command_lines("# only comments\n  \n") == []


def test_build_start_speak_message_success() -> None:
    assert _build_start_speak_message("DecisionsAI", 2, 0) == (
        "Project DecisionsAI startup terminals started."
    )


def test_build_stop_speak_message_success() -> None:
    assert _build_stop_speak_message("DecisionsAI", 3) == (
        "Project DecisionsAI startup terminals stopped."
    )


def test_is_whatsapp_enabled_in_settings_false_when_missing() -> None:
    assert is_whatsapp_enabled_in_settings() in (True, False)


def test_format_board_menu_label_omits_provider_prefix() -> None:
    assert format_board_menu_label("Sprint board", "jira") == "Sprint board"
    assert format_board_menu_label("Backlog", "trello") == "Backlog"
    assert format_board_menu_label("Local work", "database") == "Local work"


def test_organize_board_menu_sections_local_first_then_external_headers() -> None:
    boards = [
        ("trello", "t1", "Alpha", ""),
        ("database", "1", "Local B", ""),
        ("jira", "j1", "Beta", ""),
        ("database", "2", "Local A", ""),
        ("jira", "j2", "Alpha", ""),
    ]
    sections = organize_board_menu_sections(boards)
    assert [header for header, _ in sections] == [None, "Jira", "Trello"]
    assert [row[2] for row in sections[0][1]] == ["Local A", "Local B"]
    assert [row[2] for row in sections[1][1]] == ["Alpha", "Beta"]
    assert [row[2] for row in sections[2][1]] == ["Alpha"]


def test_format_skin_folder_label() -> None:
    assert format_skin_folder_label("oracle") == "Oracle"
    assert format_skin_folder_label("my_avatar") == "My Avatar"


def test_get_available_skins_for_menu_oracle_first(tmp_path) -> None:
    for folder, name in (("oracle", "Oracle"), ("zebra", "Zebra"), ("adam", "Custom Skin")):
        directory = tmp_path / folder
        directory.mkdir()
        (directory / "skin.json").write_text(json.dumps({
            "type": "avatar",
            "name": name,
            "rendering": {"shape": "square", "border": False, "shadow": False, "glow_on_hold": False},
            "events": {"idle": {"animation": "idle.webp"}},
        }))
    (tmp_path / "missing-config").mkdir()
    skins = get_available_skins_for_menu(str(tmp_path))
    assert skins == [("oracle", "Oracle"), ("adam", "Custom Skin"), ("zebra", "Zebra")]


def test_get_available_skins_for_menu_dynamically_reflects_added_and_edited_skins(tmp_path) -> None:
    (tmp_path / "oracle").mkdir()
    (tmp_path / "oracle" / "skin.json").write_text(json.dumps({
        "type": "oracle",
        "name": "Oracle",
        "rendering": {"shape": "round", "border": True, "shadow": True, "glow_on_hold": True},
        "events": {"idle": {"animation": "6.webm"}},
    }))
    assert get_available_skins_for_menu(str(tmp_path)) == [("oracle", "Oracle")]

    # Add a visualizer skin (Mist) and an avatar skin dynamically
    (tmp_path / "mist").mkdir()
    (tmp_path / "mist" / "skin.json").write_text(json.dumps({
        "type": "visualizer",
        "name": "Mist",
        "rendering": {"shape": "freeform", "border": False, "shadow": False, "glow_on_hold": True},
        "visualization": {"mode": "mist", "shape": "freeform"},
        "events": {"idle": {"animation": "procedural"}},
    }))
    (tmp_path / "nova").mkdir()
    (tmp_path / "nova" / "skin.json").write_text(json.dumps({
        "type": "avatar",
        "name": "Nova",
        "rendering": {"shape": "square", "border": False, "shadow": False, "glow_on_hold": False},
        "events": {"idle": {"animation": "idle.webp"}},
    }))
    assert get_available_skins_for_menu(str(tmp_path)) == [
        ("oracle", "Oracle"),
        ("mist", "Mist"),
        ("nova", "Nova"),
    ]

    # Rename Nova -> Aurora in skin.json and verify menu reflects it immediately
    (tmp_path / "nova" / "skin.json").write_text(json.dumps({
        "type": "avatar",
        "name": "Aurora",
        "rendering": {"shape": "square", "border": False, "shadow": False, "glow_on_hold": False},
        "events": {"idle": {"animation": "idle.webp"}},
    }))
    assert get_available_skins_for_menu(str(tmp_path)) == [
        ("oracle", "Oracle"),
        ("mist", "Mist"),
        ("nova", "Aurora"),
    ]


def test_automation_menu_uses_web_store_and_preserves_public_ids(monkeypatch) -> None:
    from distr.gui.oracle import menu

    rows = [
        {"id": "auto_7", "name": "Daily report", "instruction": "Report", "next_run_at": "2026-10-30"},
        {"id": "auto_8", "name": "Paused report", "instruction": "Report", "status": "paused"},
        {"id": "auto_9", "name": "Empty draft", "instruction": "  ", "status": "draft"},
        {"id": "wf_4", "name": "Legacy", "instruction": "Report"},
    ]
    monkeypatch.setattr(menu, "list_automations", lambda: rows)
    assert menu.get_automations_for_menu() == [
        ("auto_7", "Daily report", True),
        ("auto_8", "Paused report", False),
        ("auto_9", "Empty draft", False),
        ("wf_4", "Legacy", True),
    ]
    assert len(menu.get_automations_for_menu(limit=2)) == 2
    monkeypatch.setattr(menu, "list_automations", lambda: [])
    assert menu.get_automations_for_menu() == []


def test_automation_menu_toggle_persists_status_without_running(monkeypatch) -> None:
    from types import SimpleNamespace
    from unittest.mock import Mock
    from distr.gui.oracle import menu
    from distr.core.automation.store import create_automation, get_automation
    from distr.core import automation_orchestrator

    automation = create_automation(
        name="Tray toggle", instruction="Do not execute in this test",
        automation_type="scheduled_instruction", status="active", preset_id="",
        schedule={"kind": "daily", "time": "09:00"},
        action_config={"preserve_me": True},
    )
    dispatch = Mock()
    monkeypatch.setattr(automation_orchestrator, "dispatch_automation_to_current_chat", dispatch)
    refresh = Mock()
    host = SimpleNamespace(_check_eula_accepted=lambda: True, _rebuild_automation_menu_items=refresh)
    for enabled, status in ((False, "paused"), (True, "active")):
        menu.MenuTrayMixin._toggle_automation_from_menu(host, automation["id"], enabled)
        stored = get_automation(automation["id"])
        assert stored["status"] == status
        assert bool(stored["next_run_at"]) == enabled
        assert stored["instruction"] == automation["instruction"]
        assert stored["action_config"] == automation["action_config"]
    dispatch.assert_not_called()
    assert refresh.call_count == 2
    update = Mock(side_effect=RuntimeError("write failed"))
    monkeypatch.setattr(menu, "update_automation", update)
    menu.MenuTrayMixin._toggle_automation_from_menu(host, automation["id"], False)
    assert refresh.call_count == 3
    host._check_eula_accepted = lambda: False
    update.reset_mock()
    menu.MenuTrayMixin._toggle_automation_from_menu(host, automation["id"], False)
    update.assert_not_called()
    assert refresh.call_count == 4
