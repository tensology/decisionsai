"""Test-mode workers must not initialize macOS application services."""

import ctypes

from distr.core import macos_background


def test_test_mode_skips_dock_native_calls(monkeypatch):
    monkeypatch.setenv("DECISIONS_TEST_MODE", "1")
    monkeypatch.setattr(macos_background.sys, "platform", "darwin")
    monkeypatch.setattr(macos_background, "_DOCK_HIDDEN", False)
    calls = []

    def forbidden(*args, **kwargs):
        calls.append(args)
        raise AssertionError("test worker attempted native application initialization")

    monkeypatch.setattr(ctypes, "CDLL", forbidden)
    macos_background.hide_process_from_dock()
    assert calls == []
    assert macos_background._DOCK_HIDDEN is False
