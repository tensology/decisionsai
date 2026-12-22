"""Basejump permission and single-watcher readiness diagnostics (`doctor --json`).

Wire format (`{"status", "checks", "next_steps"}`) adapted from DeskDive
(`src/doctor.rs`, MIT OR Apache-2.0, Copyright (c) 2026 DeskDive contributors).
Never requests or grants OS permissions, never installs binaries, and never
starts a background watcher or event tap.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Callable, Optional


def _check_macos_accessibility() -> tuple[bool, str, str]:
    if sys.platform != "darwin":
        return True, f"not macOS ({sys.platform})", ""
    try:
        import ApplicationServices as AS  # type: ignore

        ok = bool(AS.AXIsProcessTrusted())
        return (
            ok,
            "granted" if ok else "not granted for current process",
            "" if ok else "System Settings -> Privacy & Security -> Accessibility -> enable host app/terminal",
        )
    except Exception as exc:
        return False, f"unavailable ({type(exc).__name__})", "Verify PyObjC ApplicationServices is installed"


def _check_macos_screen_recording() -> tuple[bool, str, str]:
    if sys.platform != "darwin":
        return True, f"not macOS ({sys.platform})", ""
    try:
        import Quartz  # type: ignore

        preflight = getattr(Quartz, "CGPreflightScreenCaptureAccess", None)
        if preflight is None:
            return True, "preflight API unavailable (assuming granted)", ""
        ok = bool(preflight())
        return (
            ok,
            "granted" if ok else "not granted for current process",
            "" if ok else "System Settings -> Privacy & Security -> Screen & System Audio Recording -> enable host app/terminal",
        )
    except Exception as exc:
        return False, f"unavailable ({type(exc).__name__})", "Verify PyObjC Quartz is installed"


def _check_ane_ocr_binary() -> tuple[bool, str, str]:
    try:
        from distr.core.agent.services.live.ane_grounder import is_ane_grounder_available

        ok = bool(is_ane_grounder_available())
        return (
            ok,
            "ready (local Apple Vision ANE OCR)" if ok else "not built or unavailable (optional)",
            "" if ok else "Optional: build native/ane_ocr with `swift build -c release`",
        )
    except Exception as exc:
        return False, f"check failed ({type(exc).__name__})", ""


def run_basejump_doctor(
    *,
    active_event_taps: int = 0,
    active_screen_watchers: int = 0,
    accessibility_probe: Optional[Callable[[], tuple[bool, str, str]]] = None,
    screen_recording_probe: Optional[Callable[[], tuple[bool, str, str]]] = None,
    ane_probe: Optional[Callable[[], tuple[bool, str, str]]] = None,
) -> dict[str, Any]:
    """Run read-only Basejump host readiness and single-watcher checks."""
    checks: list[dict[str, Any]] = []

    def _add(name: str, ok: bool, detail: str, fix: str = "", *, optional: bool = False) -> None:
        checks.append(
            {
                "name": name,
                "ok": bool(ok),
                "optional": bool(optional),
                "detail": str(detail),
                "fix": (None if (ok or not fix) else str(fix)),
            }
        )

    ax_ok, ax_det, ax_fix = (accessibility_probe or _check_macos_accessibility)()
    _add("accessibility_permission", ax_ok, ax_det, ax_fix)

    sr_ok, sr_det, sr_fix = (screen_recording_probe or _check_macos_screen_recording)()
    _add("screen_recording_permission", sr_ok, sr_det, sr_fix)

    # Criterion 6: No second always-on screen watcher or event tap alongside our existing one.
    tap_ok = int(active_event_taps) <= 1
    _add(
        "single_event_tap",
        tap_ok,
        f"{int(active_event_taps)} active keyboard event tap(s) (max 1)",
        "" if tap_ok else "Stop duplicate CGEventTap / external watcher before starting Basejump",
    )

    watcher_ok = int(active_screen_watchers) <= 1
    _add(
        "single_screen_watcher",
        watcher_ok,
        f"{int(active_screen_watchers)} active screen watcher(s) (max 1)",
        "" if watcher_ok else "Stop external screen capture daemon (e.g. Freefall/DeskDive) so it does not collide with Basejump",
    )

    ane_ok, ane_det, ane_fix = (ane_probe or _check_ane_ocr_binary)()
    _add("ane_ocr_grounder", ane_ok, ane_det, ane_fix, optional=True)

    next_steps: list[str] = []
    for c in checks:
        if not c["ok"] and not c["optional"] and c.get("fix") and c["fix"] not in next_steps:
            next_steps.append(str(c["fix"]))

    has_required_issue = any((not c["ok"]) and (not c["optional"]) for c in checks)
    return {
        "status": "issues" if has_required_issue else "ok",
        "platform": sys.platform,
        "checks": checks,
        "next_steps": next_steps,
    }


def main(argv: Optional[list[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in args
    report = run_basejump_doctor()
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        print(f"Basejump Doctor: {report['status'].upper()} ({report['platform']})")
        for c in report["checks"]:
            mark = "PASS" if c["ok"] else ("WARN" if c["optional"] else "FAIL")
            print(f"  [{mark}] {c['name']}: {c['detail']}")
            if c.get("fix"):
                print(f"         fix: {c['fix']}")
    return 0 if report["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
