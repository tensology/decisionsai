"""Decisions Live fixes: multi-display click/drag/scroll without display_id, press_keys, VPIO suspend."""
from __future__ import annotations

import asyncio
import logging
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from distr.gui.oracle.live_panel import LiveDisplayOption
from distr.gui.oracle.live_runtime import PointerConfinementError, map_action_to_opted_in_displays

# the owner's real arrangement: LG left, DELL main, MacBook right.
LG = LiveDisplayOption("5", "LG", 1920, 1080, -1920, 158, is_primary=False, scale_factor=1.0)
DELL = LiveDisplayOption("3", "DELL", 1920, 1080, 0, 0, is_primary=True, scale_factor=1.0)
MAC = LiveDisplayOption("1", "MacBook", 1512, 982, 1920, 281, is_primary=False, scale_factor=2.0)
THREE = (LG, DELL, MAC)
# union: x=-1920, y=0, w=5352, h=1263


def test_logged_click_without_display_id_maps_into_composite_frame():
    m = map_action_to_opted_in_displays("click", {"action": "click", "norm_x": 0.405, "norm_y": 0.028}, THREE)
    # -1920 + floor(0.405*5352) = -1920 + 2167 = 247 ; floor(0.028*1263) = 35 -> DELL
    assert (m["x"], m["y"]) == (247, 35)
    assert m["display_id"] == "3"


def test_composite_click_on_left_and_right_displays():
    # LG spans x -1920..0, y 158..1238. Composite x fraction for desktop -960: (-960+1920)/5352
    nx = (-960 + 1920) / 5352
    ny = (500) / 1263
    m = map_action_to_opted_in_displays("click", {"norm_x": nx, "norm_y": ny}, THREE)
    assert m["display_id"] == "5" and abs(m["x"] + 960) <= 1 and abs(m["y"] - 500) <= 1
    nx = (2500 + 1920) / 5352
    ny = 600 / 1263
    m = map_action_to_opted_in_displays("right_click", {"norm_x": nx, "norm_y": ny}, THREE)
    assert m["display_id"] == "1" and abs(m["x"] - 2500) <= 1 and abs(m["y"] - 600) <= 1


def test_composite_drag_and_scroll_without_display_id():
    d = map_action_to_opted_in_displays(
        "drag",
        {"from_norm_x": 0.405, "from_norm_y": 0.028, "to_norm_x": 0.5, "to_norm_y": 0.5},
        THREE,
    )
    assert (d["from_x"], d["from_y"]) == (247, 35)
    assert (d["to_x"], d["to_y"]) == (-1920 + int(0.5 * 5352), int(0.5 * 1263))
    s = map_action_to_opted_in_displays("scroll", {"direction": "down", "norm_x": 0.405, "norm_y": 0.028}, THREE)
    assert (s["x"], s["y"]) == (247, 35) and s["display_id"] == "3"
    s2 = map_action_to_opted_in_displays("scroll", {"direction": "down"}, THREE)
    assert s2["x"] == -1920 + int(0.5 * 5352)


def test_cross_display_drag_uses_union_bounds():
    d = map_action_to_opted_in_displays(
        "drag",
        {"from_norm_x": 0.1, "from_norm_y": 0.5, "to_norm_x": 0.5, "to_norm_y": 0.5},
        THREE,
    )
    assert d["from_x"] < 0 < d["to_x"]
    assert d["display_bounds"] == {"x": -1920, "y": 0, "width": 5352, "height": 1263}


def test_explicit_display_id_still_display_relative_and_unshared_rejected():
    m = map_action_to_opted_in_displays("click", {"display_id": "5", "norm_x": 0.5, "norm_y": 0.5}, THREE)
    assert m["display_id"] == "5" and (m["x"], m["y"]) == (-960, 158 + 540)
    with pytest.raises(PointerConfinementError, match="not in the opted-in"):
        map_action_to_opted_in_displays("click", {"display_id": "999", "norm_x": 0.5, "norm_y": 0.5}, THREE)


def test_single_display_without_display_id_unchanged():
    m = map_action_to_opted_in_displays("click", {"norm_x": 0.5, "norm_y": 0.5}, (DELL,))
    assert (m["x"], m["y"]) == (960, 540)


def test_composite_gap_between_displays_refused():
    # Top-right corner above the MacBook (y < 281) and right of DELL (x >= 1920) is a black gap.
    nx = (2500 + 1920) / 5352
    ny = 100 / 1263
    with pytest.raises(PointerConfinementError, match="gap"):
        map_action_to_opted_in_displays("click", {"norm_x": nx, "norm_y": ny}, THREE)


def test_tool_schema_and_prompt_describe_display_id():
    from distr.core.agent.services.live import gemini_live_desktop as g

    for name in ("click", "drag", "scroll"):
        decl = next(d for d in g.DESKTOP_LIVE_FUNCTION_DECLARATIONS if d["name"] == name)
        assert "display_id" in decl["parameters"]["properties"]
        assert "display_id" not in decl["parameters"].get("required", [])
    assert "display_id" in g.LIVE_DESKTOP_SYSTEM_INSTRUCTION


# ---------------------------------------------------------------- press_keys


@pytest.mark.parametrize(
    "keys,expected",
    [
        ("cmd,3", (["cmd"], ["3"])),
        ("cmd+3", (["cmd"], ["3"])),
        ("command+3", (["cmd"], ["3"])),
        ("command,3", (["cmd"], ["3"])),
        (["cmd", "3"], (["cmd"], ["3"])),
        ("ctrl+c", (["ctrl"], ["c"])),
        ("enter", ([], ["enter"])),
        ("return", ([], ["enter"])),
        ("escape", ([], ["escape"])),
        ("esc", ([], ["escape"])),
        ("tab", ([], ["tab"])),
        ("cmd+shift+z", (["cmd", "shift"], ["z"])),
    ],
)
def test_normalize_press_keys(keys, expected):
    from distr.core.agent.services.live.gemini_live_desktop import normalize_press_keys

    assert normalize_press_keys(keys) == expected


def test_live_press_keys_runs_in_decisions_process_on_macos(monkeypatch):
    import platform
    from distr.core.agent.services.live import gemini_live_desktop as g

    if platform.system() != "Darwin":
        pytest.skip("macOS only")
    posted = []
    monkeypatch.setattr(g, "_post_macos_keys", lambda mods, keys: posted.append((mods, keys)) or {"success": True})

    def sidecar(*a, **k):
        raise AssertionError("sidecar press_keys must not be used on macOS")

    for keys in ("cmd,3", "cmd+3", "command+3", ["cmd", "3"], "ctrl+c", "enter", "escape", "tab"):
        res = g.execute_live_desktop_tool("press_keys", {"keys": keys}, sidecar_caller=sidecar)
        assert res["ok"] is True, (keys, res)
    assert posted[0] == (["cmd"], ["3"])
    assert posted[4] == (["ctrl"], ["c"])
    assert posted[5] == ([], ["enter"])


def test_macos_key_event_construction_does_not_post():
    """Build (not post) the CGEvents for cmd+3 to prove key codes and flags resolve."""
    import platform

    if platform.system() != "Darwin":
        pytest.skip("macOS only")
    import Quartz
    from distr.core.integrations.telegram.remote_control_input_mixin import _MAC_KEYCODES

    assert _MAC_KEYCODES["3"] == 20
    ev = Quartz.CGEventCreateKeyboardEvent(None, 20, True)
    assert ev is not None
    Quartz.CGEventSetFlags(ev, Quartz.kCGEventFlagMaskCommand)
    assert Quartz.CGEventGetFlags(ev) & Quartz.kCGEventFlagMaskCommand


# ---------------------------------------------------------------- VPIO suspend / resume


class _Proc:
    def __init__(self):
        self.returncode = None


class _SlowTransport:
    def __init__(self, delay):
        self._proc = _Proc()
        self.delay = delay
        self.calls = []
        self._live_suspended = False

    async def suspend_for_live(self):
        was = self._proc is not None and self._proc.returncode is None
        await asyncio.sleep(self.delay)
        self._proc = None
        self._live_suspended = True
        self.calls.append("suspend")
        return was

    async def resume_after_live(self, restart=True):
        self.calls.append(("resume", restart))


class _LoopThread:
    def __enter__(self):
        self.loop = asyncio.new_event_loop()
        self.t = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.t.start()
        return self.loop

    def __exit__(self, *a):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.t.join(2)
        self.loop.close()


def test_suspend_timeout_still_remembers_helper_was_running(monkeypatch, tmp_path):
    from distr.core.agent import command_handler as ch

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(ch, "_cmd_interrupt_tts", lambda s, p: None)
    monkeypatch.setattr(ch, "_cmd_set_listening", lambda s, p: setattr(s, "is_listening", bool(p.get("enabled"))))
    real = ch._run_on_audio_loop

    def short_timeout(session, factory, timeout=3.0):
        return real(session, factory, timeout=0.2)

    monkeypatch.setattr(ch, "_run_on_audio_loop", short_timeout)
    with _LoopThread() as loop:
        tr = _SlowTransport(delay=0.6)
        s = SimpleNamespace(is_listening=True, transport=tr, runner=SimpleNamespace(_loop=loop), logger=logging.getLogger("t"))
        ch._cmd_suspend_for_live(s, {"token": "t1"})
        assert s._live_suspend_state["helper_was_running"] is True
        import time

        time.sleep(0.8)
        ch._cmd_resume_after_live(s, {})
        assert ("resume", True) in tr.calls


def test_suspend_when_helper_not_running_does_not_restart(monkeypatch, tmp_path):
    from distr.core.agent import command_handler as ch

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(ch, "_cmd_interrupt_tts", lambda s, p: None)
    monkeypatch.setattr(ch, "_cmd_set_listening", lambda s, p: setattr(s, "is_listening", bool(p.get("enabled"))))
    with _LoopThread() as loop:
        tr = _SlowTransport(delay=0.0)
        tr._proc = None
        s = SimpleNamespace(is_listening=True, transport=tr, runner=SimpleNamespace(_loop=loop), logger=logging.getLogger("t"))
        ch._cmd_suspend_for_live(s, {})
        assert s._live_suspend_state["helper_was_running"] is False
        ch._cmd_resume_after_live(s, {})
        assert ("resume", False) in tr.calls
