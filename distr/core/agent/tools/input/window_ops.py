"""
Named-window ops via the sidecar: list, focus, launch, set bounds / snap.

These are OS-API verbs. Prefer them over clicking title bars.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from langchain.tools import BaseTool

from distr.core.agent.services.computer_use_context import record_action, record_observation

logger = logging.getLogger(__name__)

_SIDECAR_TIMEOUT = 20


def _call_sidecar(tool: str, params: dict, timeout: int = _SIDECAR_TIMEOUT) -> dict:
    from distr.core.agent.tools.input.sidecar_http import call_sidecar_tool

    return call_sidecar_tool(tool, params, timeout=timeout)


def _as_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or value == "":
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def format_window_list(windows: list[dict]) -> str:
    """Compact list_windows output for the LLM."""
    if not windows:
        return "No windows found."
    lines = [f"Found {len(windows)} window(s):"]
    for w in windows[:40]:
        fg = " [foreground]" if w.get("is_foreground") else ""
        lines.append(
            f"  window_id={w.get('window_id')} pid={w.get('pid')} {w.get('process_name') or '?'} "
            f"title={str(w.get('title') or '')!r} "
            f"bounds=({w.get('left')},{w.get('top')})-({w.get('right')},{w.get('bottom')}){fg}"
        )
    if len(windows) > 40:
        lines.append(f"  ... ({len(windows) - 40} more not shown)")
    return "\n".join(lines)


def resolve_window_pid(
    pid: Any = 0,
    process_name: str = "",
    title: str = "",
    app_name: str = "",
) -> tuple[int, dict]:
    """
    Resolve a window to pid using list_windows.

    Matches process_name/app_name against process_name or title (substring, case-insensitive).
    """
    resolved = _as_int(pid)
    needle = (process_name or app_name or "").strip().lower()
    title_needle = (title or "").strip().lower()
    if resolved and not needle and not title_needle:
        return resolved, {}

    result = _call_sidecar("list_windows", {})
    windows = result.get("windows") or []
    if not isinstance(windows, list):
        windows = []

    if resolved:
        for w in windows:
            if _as_int(w.get("pid")) == resolved:
                return resolved, w
        return resolved, {}

    if not needle and not title_needle:
        foreground = [w for w in windows if bool(w.get("is_foreground"))]
        if not foreground:
            raise ValueError("no live foreground window found")
        chosen = foreground[0]
        chosen_pid = _as_int(chosen.get("pid"))
        if chosen_pid <= 0:
            raise ValueError("foreground window has no process id")
        return chosen_pid, chosen

    matches: list[dict] = []
    for w in windows:
        pn = str(w.get("process_name") or "").lower()
        tt = str(w.get("title") or "").lower()
        if needle and needle not in pn and needle not in tt:
            continue
        if title_needle and title_needle not in tt:
            continue
        matches.append(w)
    if not matches:
        raise ValueError(
            f"no window matching process_name={process_name or app_name!r} title={title!r}"
        )
    matches.sort(key=lambda w: (not bool(w.get("is_foreground")),))
    chosen = matches[0]
    return _as_int(chosen.get("pid")), chosen



# ---------------------------------------------------------------------------
# Decisions Live focus_window resolution (macOS-aware)
# ---------------------------------------------------------------------------

_OPEN_APPS_CAP = 15


def _norm_app_name(value: Any) -> str:
    import unicodedata

    text = unicodedata.normalize("NFKC", str(value or ""))
    text = "".join(ch for ch in text if ch.isprintable())
    return " ".join(text.replace("\u200e", "").split()).strip().lower()


def macos_running_apps() -> list[dict]:
    """Running regular (Dock) macOS apps: pid, name, bundle id. Read-only; empty off macOS."""
    try:
        from AppKit import NSWorkspace
    except Exception:
        return []
    apps: list[dict] = []
    try:
        for app in NSWorkspace.sharedWorkspace().runningApplications() or []:
            try:
                if int(app.activationPolicy()) != 0:
                    continue
                apps.append(
                    {
                        "pid": int(app.processIdentifier()),
                        "process_name": str(app.localizedName() or ""),
                        "bundle_id": str(app.bundleIdentifier() or ""),
                        "active": bool(app.isActive()),
                    }
                )
            except Exception:
                continue
    except Exception:
        return []
    return apps


def _app_match_score(needle: str, name: str, bundle_id: str = "") -> int:
    """Higher is better; 0 = no match. Exact > prefix/word > substring > all words present."""
    n = _norm_app_name(needle)
    if not n:
        return 0
    best = 0
    candidates = [_norm_app_name(name)]
    b = _norm_app_name(bundle_id)
    if b:
        candidates.append(b)
        candidates.append(b.rsplit(".", 1)[-1])
    for c in candidates:
        if not c:
            continue
        if c == n:
            best = max(best, 100)
        elif c.startswith(n + " ") or c.endswith(" " + n) or (" " + n + " ") in (" " + c + " "):
            best = max(best, 80)
        elif n in c:
            best = max(best, 60)
        else:
            words = [w for w in n.replace("-", " ").split() if w not in ("app", "the")]
            if words and all(w in c for w in words):
                best = max(best, 50)
    return best


def visible_app_names(windows: list[dict], cap: int = _OPEN_APPS_CAP) -> list[str]:
    names: list[str] = []
    for w in windows or []:
        name = "".join(ch for ch in str(w.get("process_name") or "") if ch.isprintable()).strip()
        if name and name not in names:
            names.append(name)
        if len(names) >= cap:
            break
    return names


def resolve_live_focus_target(
    process_name: str = "",
    title: str = "",
    *,
    windows: Optional[list[dict]] = None,
    apps: Optional[list[dict]] = None,
) -> dict:
    """Resolve a Live focus_window request.

    Matches case-insensitively against on-screen window owner/app names, window titles and
    bundle ids, then against running macOS apps (so an app that is running but has no
    on-screen window, e.g. minimised or on another Space, can still be brought forward).

    Returns {"pid", "name", "source"} on success, or {"pid": 0, "error", "open_apps"} on miss.
    """
    needle = (process_name or "").strip()
    title_needle = _norm_app_name(title)
    if windows is None:
        try:
            result = _call_sidecar("list_windows", {})
            windows = result.get("windows") or []
        except Exception:
            windows = []
    if not isinstance(windows, list):
        windows = []
    if apps is None:
        apps = macos_running_apps()
    bundle_by_pid = {_as_int(a.get("pid")): str(a.get("bundle_id") or "") for a in apps or []}
    open_apps = visible_app_names(windows)
    for a in apps or []:
        name = "".join(ch for ch in str(a.get("process_name") or "") if ch.isprintable()).strip()
        if name and name not in open_apps and len(open_apps) < _OPEN_APPS_CAP:
            open_apps.append(name)

    if not needle and not title_needle:
        for w in windows:
            if bool(w.get("is_foreground")) and _as_int(w.get("pid")) > 0:
                return {"pid": _as_int(w.get("pid")), "name": str(w.get("process_name") or ""), "source": "foreground"}

    best: Optional[tuple[int, int, dict, str]] = None
    for order, w in enumerate(windows):
        pid = _as_int(w.get("pid"))
        if pid <= 0:
            continue
        tt = _norm_app_name(w.get("title"))
        if title_needle and title_needle not in tt:
            continue
        score = _app_match_score(needle, str(w.get("process_name") or ""), bundle_by_pid.get(pid, "")) if needle else 40
        if needle and score == 0 and _norm_app_name(needle) in tt:
            score = 30
        if score == 0:
            continue
        rank = (score, 1 if bool(w.get("is_foreground")) else 0)
        if best is None or rank > (best[0], best[1]):
            best = (rank[0], rank[1], w, "window")

    if best is None and needle and not title_needle:
        for a in apps or []:
            pid = _as_int(a.get("pid"))
            if pid <= 0:
                continue
            score = _app_match_score(needle, str(a.get("process_name") or ""), str(a.get("bundle_id") or ""))
            if score == 0:
                continue
            rank = (score, 1 if bool(a.get("active")) else 0)
            if best is None or rank > (best[0], best[1]):
                best = (rank[0], rank[1], a, "running_app")

    if best is None:
        listed = ", ".join(open_apps) if open_apps else "none"
        return {
            "pid": 0,
            "error": (
                f"no window or running app matching process_name={process_name!r} title={title!r}. "
                f"Currently open apps: {listed}. If the target is visible on screen, click it directly."
            ),
            "open_apps": open_apps,
        }
    chosen = best[2]
    return {
        "pid": _as_int(chosen.get("pid")),
        "name": "".join(ch for ch in str(chosen.get("process_name") or "") if ch.isprintable()).strip(),
        "source": best[3],
    }

class ListWindowsTool(BaseTool):
    name: str = "list_windows"
    description: str = (
        "List visible desktop windows with pid, process_name, title, and bounds. "
        "Use this before focus_window or set_window_bounds when the user names an app "
        "(Terminal, Chrome, TextEdit). Prefer this over screenshots for window layout."
    )

    def _run(self, **kwargs) -> str:
        try:
            result = _call_sidecar("list_windows", {})
            windows = result.get("windows") or []
            record_observation(
                source="window_ops",
                details={"tool": "list_windows", "count": len(windows)},
            )
            return format_window_list(windows)
        except RuntimeError as e:
            return f"Error: {e}"
        except Exception as e:
            logger.error("list_windows failed: %s", e, exc_info=True)
            return f"Error: {e}"


class FocusWindowTool(BaseTool):
    name: str = "focus_window"
    description: str = (
        "Bring a window to the foreground. Provide pid from list_windows, "
        "or process_name/app_name/title (e.g. process_name='Terminal')."
    )

    def _run(
        self,
        pid: int = 0,
        process_name: str = "",
        app_name: str = "",
        title: str = "",
        **kwargs,
    ) -> str:
        try:
            resolved, window = resolve_window_pid(pid, process_name, title, app_name)
            result = _call_sidecar("focus_window", {"pid": resolved})
            if result.get("success"):
                record_action("focus_window", "success", {"pid": resolved})
                label = window.get("process_name") or window.get("title") or resolved
                return f"Focused pid={resolved} ({label})"
            return f"Focus failed for pid={resolved}: {result}"
        except (RuntimeError, ValueError) as e:
            return f"Error: {e}"
        except Exception as e:
            logger.error("focus_window failed: %s", e, exc_info=True)
            return f"Error: {e}"


class LaunchAppTool(BaseTool):
    name: str = "launch_app"
    description: str = (
        "Launch an application by name or path. "
        "Example: launch_app(executable='Terminal') or launch_app(executable='TextEdit')."
    )

    def _run(self, executable: str = "", app_name: str = "", **kwargs) -> str:
        app = (executable or app_name or "").strip()
        if not app:
            return "Error: executable is required (e.g. Terminal, TextEdit, Google Chrome)"
        try:
            from distr.core.actions.desktop import APP_ALIASES

            app = APP_ALIASES.get(" ".join(app.lower().split()), app)
            result = _call_sidecar("launch_app", {"executable": app})
            if result.get("success"):
                record_action("launch_app", "success", {"executable": app, "pid": result.get("pid")})
                extra = f" pid={result.get('pid')}" if result.get("pid") else ""
                return f"Launched {app}{extra}"
            return f"Launch failed: {result}"
        except RuntimeError as e:
            return f"Error: {e}"
        except Exception as e:
            logger.error("launch_app failed: %s", e, exc_info=True)
            return f"Error: {e}"


class SetWindowBoundsTool(BaseTool):
    name: str = "set_window_bounds"
    description: str = (
        "Move and/or resize a window using OS APIs (not mouse drag). "
        "Identify it with pid, process_name, app_name, or title. "
        "Either pass snap='left'|'right'|'center'|'maximize', or explicit x,y,w,h. "
        "Pass screen as a zero-based display index when targeting another monitor. "
        "Example: set_window_bounds(process_name='Terminal', snap='left')"
    )

    def _run(
        self,
        pid: int = 0,
        process_name: str = "",
        app_name: str = "",
        title: str = "",
        snap: str = "",
        x: int = 0,
        y: int = 0,
        w: int = 0,
        h: int = 0,
        screen: int = 0,
        **kwargs,
    ) -> str:
        try:
            resolved, window = resolve_window_pid(pid, process_name, title, app_name)
            params: dict = {"pid": resolved, "screen": _as_int(screen)}
            if snap:
                params["snap"] = snap.strip().lower()
            else:
                params["x"] = _as_int(x)
                params["y"] = _as_int(y)
                params["w"] = _as_int(w)
                params["h"] = _as_int(h)
            result = _call_sidecar("set_window_bounds", params)
            if result.get("success"):
                record_action("set_window_bounds", "success", result)
                label = window.get("process_name") or window.get("title") or resolved
                return (
                    f"Moved {label} pid={resolved} to "
                    f"({result.get('x')},{result.get('y')} {result.get('w')}x{result.get('h')})"
                    + (f" snap={result.get('snap')}" if result.get("snap") else "")
                )
            return f"set_window_bounds failed: {result}"
        except (RuntimeError, ValueError) as e:
            return f"Error: {e}"
        except Exception as e:
            logger.error("set_window_bounds failed: %s", e, exc_info=True)
            return f"Error: {e}"
