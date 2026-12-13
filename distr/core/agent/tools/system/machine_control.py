"""Native macOS / desktop machine controls (brightness, dark mode, battery, Wi-Fi, system health, lock/sleep)."""

from __future__ import annotations

import ctypes
import logging
import re
import shutil
import subprocess
import sys
from typing import Any, Optional

from langchain.tools import BaseTool
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

_SETTINGS_PANES = {
    "sound": "x-apple.systempreferences:com.apple.Sound-Settings.extension",
    "audio": "x-apple.systempreferences:com.apple.Sound-Settings.extension",
    "display": "x-apple.systempreferences:com.apple.Displays-Settings.extension",
    "displays": "x-apple.systempreferences:com.apple.Displays-Settings.extension",
    "brightness": "x-apple.systempreferences:com.apple.Displays-Settings.extension",
    "wifi": "x-apple.systempreferences:com.apple.wifi-settings-extension",
    "wi-fi": "x-apple.systempreferences:com.apple.wifi-settings-extension",
    "bluetooth": "x-apple.systempreferences:com.apple.BluetoothSettings",
    "battery": "x-apple.systempreferences:com.apple.Battery-Settings.extension",
    "privacy": "x-apple.systempreferences:com.apple.settings.PrivacySecurity.extension",
    "keyboard": "x-apple.systempreferences:com.apple.Keyboard-Settings.extension",
    "notifications": "x-apple.systempreferences:com.apple.Notifications-Settings.extension",
    "appearance": "x-apple.systempreferences:com.apple.Appearance-Settings.extension",
}


class MachineControlInput(BaseModel):
    action: str = Field(
        default="",
        description=(
            "Action to run: set_brightness, brightness_up, brightness_down, get_brightness, "
            "dark_mode_on, dark_mode_off, dark_mode_toggle, dark_mode_status, "
            "battery, machine_status, disk_space, disk_hygiene, memory, cpu, "
            "wifi_status, wifi_on, wifi_off, bluetooth_status, "
            "open_app, quit_app, list_running_apps, active_app, "
            "lock_screen, sleep_display, open_system_settings"
        ),
    )
    level: Optional[int] = Field(
        default=None,
        description="Percentage 0-100 for set_brightness (e.g. 100 for max, 50 for half).",
    )
    pane: str = Field(
        default="",
        description="System Settings pane name for open_system_settings (sound, displays, wifi, bluetooth, battery, privacy, keyboard).",
    )
    app_name: str = Field(
        default="",
        description="Application name for open_app or quit_app (e.g. 'Spotify', 'Slack', 'Finder').",
    )
    text: str = Field(default="", description="Original user request text.")


def _run_cmd(cmd: list[str], timeout: float = 5.0) -> tuple[bool, str]:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if proc.returncode == 0:
            return True, (proc.stdout or "").strip()
        return False, (proc.stderr or proc.stdout or "").strip()
    except Exception as exc:
        return False, str(exc)


def _clamp_pct(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return max(0, min(100, int(round(float(str(value).strip().rstrip("%"))))))
    except (TypeError, ValueError):
        return None


def _extract_level(text: str) -> Optional[int]:
    low = (text or "").lower()
    if re.search(r"\b(?:max(?:imum)?|full|100\s*%?|brightest)\b", low):
        return 100
    if re.search(r"\b(?:min(?:imum)?|dimmest|lowest|0\s*%)\b", low):
        return 5
    if re.search(r"\b(?:half|50\s*%)\b", low):
        return 50
    m = re.search(r"\b(?:to|at)\s+(\d{1,3})\s*(?:%|percent)?\b", low)
    if m:
        return _clamp_pct(m.group(1))
    m2 = re.search(r"\b(\d{1,3})\s*(?:%|percent)\b", low)
    if m2:
        return _clamp_pct(m2.group(1))
    return None


def _macos_get_brightness() -> Optional[int]:
    if sys.platform != "darwin":
        return None
    try:
        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        cg.CGMainDisplayID.restype = ctypes.c_uint32
        did = cg.CGMainDisplayID()
        cd = ctypes.CDLL("/System/Library/Frameworks/CoreDisplay.framework/CoreDisplay")
        cd.CoreDisplay_Display_GetUserBrightness.argtypes = [ctypes.c_uint32]
        cd.CoreDisplay_Display_GetUserBrightness.restype = ctypes.c_double
        val = float(cd.CoreDisplay_Display_GetUserBrightness(did))
        if 0.0 <= val <= 1.0:
            return max(0, min(100, int(round(val * 100))))
    except Exception as exc:
        logger.debug("CoreDisplay get brightness failed: %s", exc)
    return None


def _macos_set_brightness(pct: int) -> Optional[int]:
    if sys.platform != "darwin":
        return None
    clamped = max(0, min(100, int(pct)))
    frac = clamped / 100.0
    try:
        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        cg.CGMainDisplayID.restype = ctypes.c_uint32
        did = cg.CGMainDisplayID()
        cd = ctypes.CDLL("/System/Library/Frameworks/CoreDisplay.framework/CoreDisplay")
        cd.CoreDisplay_Display_SetUserBrightness.argtypes = [ctypes.c_uint32, ctypes.c_double]
        cd.CoreDisplay_Display_SetUserBrightness(did, ctypes.c_double(frac))
        return clamped
    except Exception as exc:
        logger.debug("CoreDisplay set brightness failed: %s", exc)
    return None


def _macos_wifi_device() -> str:
    ok, out = _run_cmd(["networksetup", "-listallhardwareports"])
    if not ok:
        return "en0"
    lines = out.splitlines()
    for i, line in enumerate(lines):
        if "wi-fi" in line.lower() or "airport" in line.lower():
            if i + 1 < len(lines) and "Device:" in lines[i + 1]:
                return lines[i + 1].split("Device:", 1)[1].strip()
    return "en0"


class MachineControlTool(BaseTool):
    """Native controls for Mac/desktop hardware and OS state."""

    name: str = "machine_control"
    description: str = (
        "Control and inspect the local Mac/machine: screen brightness (set_brightness, brightness_up, "
        "brightness_down, get_brightness), dark/night/light mode (dark_mode_on, dark_mode_off, dark_mode_toggle), "
        "battery status, CPU/RAM/disk space/hygiene (machine_status, disk_space, disk_hygiene, memory, cpu), "
        "Wi-Fi and Bluetooth status (wifi_status, wifi_on, wifi_off, bluetooth_status), "
        "macOS apps (open_app, quit_app, list_running_apps, active_app), "
        "lock_screen, sleep_display, and open_system_settings. CALL THIS TOOL directly instead of claiming you cannot."
    )
    args_schema: type[BaseModel] = MachineControlInput

    def _infer_action(self, action: str, text: str, level: Optional[int]) -> tuple[str, Optional[int]]:
        act = (action or "").strip().lower()
        lvl = _clamp_pct(level)
        low = (text or "").lower().strip()
        if lvl is None and low:
            lvl = _extract_level(low)
        if act:
            is_relative_brightness = bool(
                low and re.search(r"\b(?:by\s+\d+|(?:up|down|brighter|dimmer)\s+\d+)\b", low)
            )
            if act in {"brightness_up", "brightness_down"} and lvl is not None and not is_relative_brightness:
                return "set_brightness", lvl
            return act, lvl
        if not low:
            return "", lvl
        if any(w in low for w in ("dark mode", "night mode", "light mode", "day mode")):
            if any(w in low for w in ("light mode", "day mode", "off", "disable", "disable dark", "disable night")):
                return "dark_mode_off", lvl
            if "toggle" in low:
                return "dark_mode_toggle", lvl
            if any(w in low for w in ("is ", "status", "check")):
                return "dark_mode_status", lvl
            return "dark_mode_on", lvl
        if any(w in low for w in ("brightness", "dim the screen", "brighten the screen", "screen brighter", "screen dimmer")):
            if re.search(r"\b(?:what(?:'s|\s+is)|check|current)\b", low):
                return "get_brightness", lvl
            if lvl is not None:
                return "set_brightness", lvl
            if any(w in low for w in ("down", "dim", "darker", "lower", "decrease")):
                return "brightness_down", lvl
            return "brightness_up", lvl
        if "battery" in low:
            return "battery", lvl
        if any(w in low for w in ("clean up", "cleanup", "old installers", "downloads folder", "free up disk", "reclaim")):
            return "disk_hygiene", lvl
        if any(w in low for w in ("disk space", "storage", "hard drive space", "free space", "how much space")):
            return "disk_space", lvl
        if any(w in low for w in ("memory", "ram")):
            return "memory", lvl
        if "cpu" in low:
            return "cpu", lvl
        if any(w in low for w in ("wi-fi", "wifi")):
            if any(w in low for w in ("turn off", "disable", "disconnect")):
                return "wifi_off", lvl
            if any(w in low for w in ("turn on", "enable")):
                return "wifi_on", lvl
            return "wifi_status", lvl
        if any(w in low for w in ("lock screen", "lock my screen", "lock my mac", "lock the screen", "lock computer")):
            return "lock_screen", lvl
        if any(w in low for w in ("sleep display", "display to sleep", "turn off the screen", "screen off", "sleep the screen")):
            return "sleep_display", lvl
        if "bluetooth" in low:
            return "bluetooth_status", lvl
        if re.search(r"\b(?:what|which)\s+apps?\s+(?:are\s+)?(?:running|open)\b|\brunning\s+apps\b|\blist\s+(?:running|open)\s+apps\b", low):
            return "list_running_apps", lvl
        if re.search(r"\b(?:what|which)\s+app\s+is\s+(?:active|focused|in\s+front|frontmost)\b|\bactive\s+app\b", low):
            return "active_app", lvl
        if re.search(r"\b(?:quit|close)\s+(?:the\s+)?(?:app\s+)?[a-z0-9]", low) and not any(w in low for w in ("tab", "window", "ticket")):
            return "quit_app", lvl
        if "system settings" in low or "system preferences" in low:
            return "open_system_settings", lvl
        return "machine_status", lvl

    def _run(self, action: str = "", level: Optional[int] = None, pane: str = "", app_name: str = "", text: str = "", **kwargs: Any) -> str:
        act, lvl = self._infer_action(action, text, level)
        if not act:
            return "Error: specify a machine_control action."

        # --- Brightness ---
        if act == "get_brightness":
            cur = _macos_get_brightness()
            if cur is None:
                return "Could not read screen brightness on this display."
            return f"Screen brightness is at {cur}%."

        if act == "set_brightness":
            target = lvl if lvl is not None else 75
            applied = _macos_set_brightness(target)
            if applied is not None:
                return f"Set screen brightness to {applied}%."
            return "Could not change brightness on this display (external monitors may require hardware controls)."

        if act in {"brightness_up", "brightness_down"}:
            delta = 15 if act == "brightness_up" else -15
            cur = _macos_get_brightness()
            if cur is not None:
                applied = _macos_set_brightness(max(5, min(100, cur + delta)))
                if applied is not None:
                    word = "up" if delta > 0 else "down"
                    return f"Turned screen brightness {word} to {applied}%."
            if sys.platform == "darwin":
                code = 144 if delta > 0 else 145
                ok, _ = _run_cmd(["osascript", "-e", f'tell application "System Events" to repeat 2 times\nkey code {code}\nend repeat'])
                if ok:
                    return f"Turned screen brightness {'up' if delta > 0 else 'down'}."
            return "Could not change brightness on this display."

        # --- Dark mode ---
        if act in {"dark_mode_on", "dark_mode_off", "dark_mode_toggle", "dark_mode_status"}:
            if sys.platform != "darwin":
                return "Dark mode toggle is only supported on macOS."
            if act == "dark_mode_status":
                ok, out = _run_cmd(["osascript", "-e", 'tell application "System Events" to tell appearance preferences to return dark mode'])
                if ok:
                    return f"Dark mode is {'on' if out.lower() == 'true' else 'off'}."
                return f"Error checking dark mode: {out}"
            if act == "dark_mode_toggle":
                script = (
                    'tell application "System Events" to tell appearance preferences\n'
                    '  set dark mode to not dark mode\n'
                    '  return dark mode\n'
                    'end tell'
                )
            else:
                val = "true" if act == "dark_mode_on" else "false"
                script = (
                    'tell application "System Events" to tell appearance preferences\n'
                    f'  set dark mode to {val}\n'
                    '  return dark mode\n'
                    'end tell'
                )
            ok, out = _run_cmd(["osascript", "-e", script])
            if ok:
                return f"Switched to {'dark' if out.lower() == 'true' else 'light'} mode."
            return f"Error updating appearance: {out}"

        # --- Battery ---
        if act == "battery":
            if sys.platform == "darwin":
                ok, out = _run_cmd(["pmset", "-g", "batt"])
                if ok:
                    lines = [line.strip() for line in out.splitlines() if line.strip()]
                    source = "AC power" if "ac power" in out.lower() else "battery power"
                    m = re.search(r"(\d+)%;\s*([^;]+)", out)
                    if m:
                        pct, state = m.group(1), m.group(2).strip()
                        return f"Battery is at {pct}% ({state}) on {source}."
                    return f"Power source: {source}."
            try:
                import psutil
                batt = psutil.sensors_battery()
                if batt:
                    plugged = "plugged in" if batt.power_plugged else "on battery"
                    return f"Battery is at {int(round(batt.percent))}% ({plugged})."
            except Exception:
                pass
            return "This machine does not report a battery."

        # --- Read-only Disk & Downloads hygiene scan ---
        if act == "disk_hygiene":
            from distr.core.initiative.value_monitor import scan_disk_hygiene

            findings = scan_disk_hygiene()
            if findings:
                return " ".join(f.summary for f in findings)
            usage = shutil.disk_usage("/")
            free_gb = usage.free / (1024 ** 3)
            return f"Your disk looks healthy ({free_gb:.1f} GB free) and I did not find any large stale installers to clean up in Downloads."

        # --- Machine health: disk, memory, cpu, combined ---
        if act in {"disk_space", "memory", "cpu", "machine_status"}:
            usage = shutil.disk_usage("/")
            free_gb = usage.free / (1024 ** 3)
            total_gb = usage.total / (1024 ** 3)
            used_pct = int(round((usage.used / usage.total) * 100)) if usage.total else 0
            if act == "disk_space":
                return f"Your main drive has {free_gb:.1f} GB free out of {total_gb:.0f} GB ({used_pct}% used)."
            try:
                import psutil
                mem = psutil.virtual_memory()
                cpu_pct = psutil.cpu_percent(interval=0.15)
                if act == "memory":
                    avail_gb = mem.available / (1024 ** 3)
                    total_mem_gb = mem.total / (1024 ** 3)
                    return f"Memory is at {int(round(mem.percent))}% used, with {avail_gb:.1f} GB available out of {total_mem_gb:.0f} GB."
                if act == "cpu":
                    return f"CPU usage is around {int(round(cpu_pct))}%."
                return (
                    f"CPU is at {int(round(cpu_pct))}%, memory is at {int(round(mem.percent))}% used, "
                    f"and your main drive has {free_gb:.1f} GB free out of {total_gb:.0f} GB."
                )
            except Exception:
                return f"Your main drive has {free_gb:.1f} GB free out of {total_gb:.0f} GB ({used_pct}% used)."

        # --- Wi-Fi ---
        if act in {"wifi_status", "wifi_on", "wifi_off"}:
            if sys.platform != "darwin":
                return "Wi-Fi control is only supported on macOS right now."
            dev = _macos_wifi_device()
            if act == "wifi_status":
                ok, out = _run_cmd(["networksetup", "-getairportpower", dev])
                return out if ok else f"Error checking Wi-Fi: {out}"
            state = "on" if act == "wifi_on" else "off"
            ok, out = _run_cmd(["networksetup", "-setairportpower", dev, state])
            return f"Turned Wi-Fi {state}." if ok else f"Error toggling Wi-Fi: {out}"

        # --- Lock / Sleep Display ---
        if act == "sleep_display":
            if sys.platform == "darwin":
                ok, out = _run_cmd(["pmset", "displaysleepnow"])
                return "Put the display to sleep." if ok else f"Error putting display to sleep: {out}"
            return "Display sleep is only supported on macOS."

        if act == "lock_screen":
            if sys.platform == "darwin":
                ok, out = _run_cmd([
                    "osascript", "-e",
                    'tell application "System Events" to keystroke "q" using {control down, command down}',
                ])
                if ok:
                    return "Locked your screen."
                ok2, out2 = _run_cmd(["pmset", "displaysleepnow"])
                return "Put the display to sleep." if ok2 else f"Error locking screen: {out or out2}"
            return "Screen lock is only supported on macOS."

        # --- Bluetooth status ---
        if act == "bluetooth_status":
            if sys.platform != "darwin":
                return "Bluetooth inspection is only supported on macOS right now."
            ok, out = _run_cmd(["system_profiler", "SPBluetoothDataType", "-json"], timeout=8.0)
            if ok and out:
                try:
                    import json as _json

                    data = _json.loads(out)
                    entries = data.get("SPBluetoothDataType") or []
                    ctrl = (entries[0].get("controller_properties") or {}) if entries and isinstance(entries[0], dict) else {}
                    state = str(ctrl.get("controller_state") or "").replace("attrib_", "") or "unknown"
                    connected_raw = entries[0].get("device_connected") or [] if entries and isinstance(entries[0], dict) else []
                    connected = [next(iter(d.keys())) for d in connected_raw if isinstance(d, dict) and d]
                    if connected:
                        return f"Bluetooth is {state}. Connected devices: {', '.join(connected[:6])}."
                    return f"Bluetooth is {state}, with no connected devices."
                except Exception:
                    pass
            return "Could not read Bluetooth status on this Mac."

        # --- macOS Application controls ---
        if act == "list_running_apps":
            if sys.platform != "darwin":
                return "Listing running desktop apps is only supported on macOS right now."
            ok, out = _run_cmd([
                "osascript", "-e",
                'tell application "System Events" to get name of every application process whose background only is false',
            ])
            if ok and out:
                apps = [a.strip() for a in out.split(",") if a.strip()]
                if apps:
                    shown = ", ".join(apps[:12])
                    extra = f" and {len(apps) - 12} more" if len(apps) > 12 else ""
                    return f"Running apps: {shown}{extra}."
                return "No foreground apps are currently running."
            return f"Error listing running apps: {out}"

        if act == "active_app":
            if sys.platform != "darwin":
                return "Checking the frontmost app is only supported on macOS right now."
            ok, out = _run_cmd([
                "osascript", "-e",
                'tell application "System Events" to get name of first application process whose frontmost is true',
            ])
            return f"The currently active app is {out}." if ok and out else f"Error checking active app: {out}"

        if act in {"open_app", "quit_app"}:
            if sys.platform != "darwin":
                return f"{act} is only supported on macOS right now."
            target_app = (app_name or "").strip()
            if not target_app and text:
                m = re.search(r"\b(?:open|launch|start|quit|close)\s+(?:the\s+)?(?:app\s+)?([A-Za-z0-9][A-Za-z0-9 ._-]{0,48})", text, re.I)
                if m:
                    target_app = re.sub(r"\s+(?:please|now|for\s+me)$", "", m.group(1).strip(), flags=re.I)
            target_app = re.sub(r'["\\\n\r`$;|&]', "", target_app).strip()
            if not target_app:
                return f"Error: tell me which app to {'open' if act == 'open_app' else 'quit'}."
            if act == "open_app":
                ok, out = _run_cmd(["open", "-a", target_app])
                return f"Opened {target_app}." if ok else f"Could not open {target_app}: {out}"
            ok, out = _run_cmd(["osascript", "-e", f'tell application "{target_app}" to quit'])
            return f"Quit {target_app}." if ok else f"Could not quit {target_app}: {out}"

        # --- Open macOS System Settings pane ---
        if act == "open_system_settings":
            if sys.platform != "darwin":
                return "System Settings shortcut is only supported on macOS."
            key = (pane or "").strip().lower()
            if not key and text:
                for candidate in _SETTINGS_PANES:
                    if candidate in text.lower():
                        key = candidate
                        break
            url = _SETTINGS_PANES.get(key)
            if url:
                ok, out = _run_cmd(["open", url])
                return f"Opened System Settings ({key})." if ok else f"Error opening System Settings: {out}"
            ok, out = _run_cmd(["open", "-a", "System Settings"])
            return "Opened System Settings." if ok else f"Error opening System Settings: {out}"

        return f"Error: Unknown machine_control action '{act}'."

    async def _arun(self, action: str = "", level: Optional[int] = None, pane: str = "", app_name: str = "", text: str = "", **kwargs: Any) -> str:
        return self._run(action=action, level=level, pane=pane, app_name=app_name, text=text, **kwargs)
