"""Regression & contract tests for system/music volume, machine controls, and cleaned-up toolage."""

from __future__ import annotations

from unittest.mock import patch

from distr.core.agent.services.llm.fast_action_detector import ActionType, FastActionDetector
from distr.core.agent.services.llm.text_utils import humanize_tool_completion
from distr.core.agent.services.llm.tool_format import convert_tools_to_openai_format
from distr.core.agent.tool_relevance import intent_tool_names
from distr.core.agent.tools.chat.open_page import _PAGE_MAP, _confirmation_for_path
from distr.core.agent.tools.input.special_keys import SpecialKeyTool
from distr.core.agent.tools.loader import _get_tool_class, _get_tool_definitions
from distr.core.agent.tools.media.media_control import MediaControlTool
from distr.core.agent.tools.system.machine_control import MachineControlTool


def test_fast_action_detects_exact_and_max_volume_prompts():
    det = FastActionDetector()

    for phrase in (
        "Can you make the volume max out?",
        "Can you increase the volume so that it's max on my Mac?",
        "Max out the volume",
        "Set volume to 100%",
    ):
        res = det.detect(phrase)
        assert res.action_type == ActionType.MEDIA_CONTROL, phrase
        assert res.tool_name == "media_control", phrase
        assert res.tool_args["action"] == "set_volume", phrase
        assert res.tool_args["level"] == 100, phrase

    sp = det.detect("Set Spotify volume to 40%")
    assert sp.tool_name == "media_control"
    assert sp.tool_args["action"] == "set_volume"
    assert sp.tool_args["level"] == 40
    assert sp.tool_args["volume_target"] == "spotify"

    unmute = det.detect("Unmute my Mac")
    assert unmute.tool_name == "media_control"
    assert unmute.tool_args["action"] == "unmute"
    assert unmute.tool_args["volume_target"] == "system"

    mute_sp = det.detect("Mute Spotify")
    assert mute_sp.tool_name == "media_control"
    assert mute_sp.tool_args["action"] == "mute"
    assert mute_sp.tool_args["volume_target"] == "spotify"

    check_vol = det.detect("What's my volume at?")
    assert check_vol.tool_name == "media_control"
    assert check_vol.tool_args["action"] == "get_volume"


def test_media_control_sets_system_and_spotify_volume_independently():
    tool = MediaControlTool()
    scripts: list[str] = []

    def fake_osascript(script: str, timeout: float = 6.0):
        scripts.append(script)
        if 'application "Spotify" is running' in script:
            return True, "true"
        if 'tell application "Spotify"' in script and "set sound volume to 40" in script:
            return True, "40"
        if "get volume settings" in script and "set volume output volume 100" in script:
            return True, "100"
        if "get volume settings" in script:
            return True, "63,false"
        if "set volume output muted true" in script:
            return True, ""
        if "set volume output muted false" in script:
            return True, ""
        return True, ""

    with patch("distr.core.agent.tools.media.media_control.sys.platform", "darwin"), patch.object(
        MediaControlTool, "_run_osascript", side_effect=fake_osascript
    ):
        out_sys = tool._run(action="set_volume", level=100, volume_target="system")
        assert "100%" in out_sys
        assert humanize_tool_completion("media_control", out_sys) == out_sys

        out_sp = tool._run(action="set_volume", level=40, volume_target="spotify")
        assert "Spotify" in out_sp and "40%" in out_sp
        assert humanize_tool_completion("media_control", out_sp) == out_sp

        out_mute = tool._run(action="mute", volume_target="system")
        assert "Muted your Mac" in out_mute

        out_unmute = tool._run(action="unmute", volume_target="system")
        assert "Unmuted your Mac" in out_unmute


def test_fast_action_and_relevance_for_machine_controls():
    det = FastActionDetector()

    b = det.detect("Set brightness to 75%")
    assert b.action_type == ActionType.MACHINE_CONTROL
    assert b.tool_name == "machine_control"
    assert b.tool_args["action"] == "set_brightness"
    assert b.tool_args["level"] == 75

    dm = det.detect("Turn on dark mode")
    assert dm.tool_name == "machine_control"
    assert dm.tool_args["action"] == "dark_mode_on"

    batt = det.detect("What's my battery at?")
    assert batt.tool_name == "machine_control"
    assert batt.tool_args["action"] == "battery"

    disk = det.detect("How much disk space do I have left?")
    assert disk.tool_name == "machine_control"
    assert disk.tool_args["action"] == "disk_space"

    lock = det.detect("Lock my Mac")
    assert lock.tool_name == "machine_control"
    assert lock.tool_args["action"] == "lock_screen"

    assert "media_control" in intent_tool_names("Can you make the volume max out?")
    assert "machine_control" in intent_tool_names("Dim the screen brightness")
    assert "window_management" in intent_tool_names("Move this window to the second screen")


def test_machine_control_disk_and_humanization():
    tool = MachineControlTool()
    disk_out = tool._run(action="disk_space")
    assert "GB free" in disk_out
    assert humanize_tool_completion("machine_control", disk_out) == disk_out


def test_unloaded_tools_now_loaded_and_schemas_populated():
    defs = _get_tool_definitions()
    class_names = {name for name, _ in defs}
    for required in ("WindowManagementTool", "MachineControlTool", "AvatarSizeTool", "VoicePlayerTool"):
        assert required in class_names, f"{required} missing from _get_tool_definitions"

    by_tool_name = {}
    for cls_name, kwargs in defs:
        if cls_name in {
            "MediaControlTool",
            "MachineControlTool",
            "ShortcutTool",
            "SendFileToTelegramTool",
            "AvatarSizeTool",
            "VoicePlayerTool",
            "WindowManagementTool",
            "CreateProjectFromFolderTool",
            "CreateCursorTicketTool",
        }:
            inst = _get_tool_class(cls_name)(**kwargs)
            by_tool_name[inst.name] = convert_tools_to_openai_format([inst])[0]["function"]["parameters"]

    media_props = by_tool_name["media_control"]["properties"]
    assert "level" in media_props and "volume_target" in media_props
    assert "set_volume" in media_props["action"]["enum"]
    assert "unmute" in media_props["action"]["enum"]
    assert "get_volume" in media_props["action"]["enum"]

    assert "action" in by_tool_name["machine_control"]["properties"]
    assert "level" in by_tool_name["machine_control"]["properties"]
    assert "file_path" in by_tool_name["send_file_to_telegram"]["properties"]
    assert "action" in by_tool_name["resize_avatar"]["properties"]
    assert "action" in by_tool_name["voice_player"]["properties"]
    assert "folder_path" in by_tool_name["create_project_from_folder"]["properties"]
    assert "instruction" in by_tool_name["create_cursor_ticket"]["properties"]
    assert "minimize" in by_tool_name["keyboard_shortcut"]["properties"]["shortcut"]["enum"]


def test_open_page_fixes_snippets_and_retired_workflows():
    assert _PAGE_MAP["snippets"] == "/snippets/"
    assert _PAGE_MAP["workflows"] == "/development/"
    assert _confirmation_for_path("/snippets/") == "I've opened Snippets in your browser."


def test_special_key_delegates_macos_media_keys():
    with patch("distr.core.agent.tools.input.special_keys.sys.platform", "darwin"), patch.object(
        MediaControlTool, "_run", return_value="Turned your Mac volume up to 75%."
    ) as mock_run:
        out = SpecialKeyTool()._run(key="volumeup")
        assert "75%" in out
        mock_run.assert_called_once()
