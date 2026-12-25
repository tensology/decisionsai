"""Regression tests ensuring capture_all_screens never instantiates QApplication off the main thread."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock, patch

from distr.core.agent.tools.vision.screen_capture import capture_all_screens


def test_capture_all_screens_off_main_thread_never_creates_qapplication(tmp_path: Path):
    """Reproduces the macOS SIGABRT crash when ScreenshotAnalyzer runs in a worker thread."""
    def _fake_run(cmd, **kwargs):
        if cmd and cmd[0] == "screencapture":
            out = Path(cmd[-1])
            out.write_bytes(b"\x89PNG\r\n\x1a\nfake-png-data")
            return MagicMock(returncode=0, stdout="", stderr="")
        if cmd and cmd[0] == "system_profiler":
            return MagicMock(returncode=0, stdout="Resolution: 3024 x 1964\nResolution: 2560 x 1440\n", stderr="")
        return MagicMock(returncode=0, stdout="", stderr="")

    with (
        patch("distr.core.agent.tools.vision.screen_capture.platform.system", return_value="Darwin"),
        patch("subprocess.run", side_effect=_fake_run) as mock_run,
        patch("PySide6.QtWidgets.QApplication", side_effect=AssertionError("Must not instantiate QApplication")),
    ):
        with ThreadPoolExecutor(max_workers=1) as pool:
            paths = pool.submit(capture_all_screens, str(tmp_path)).result(timeout=10)

    assert len(paths) >= 1
    assert all(Path(p).is_file() for p in paths)
    sc_calls = [c.args[0] for c in mock_run.call_args_list if c.args and c.args[0][0] == "screencapture"]
    assert sc_calls and sc_calls[0][:3] == ["screencapture", "-x", "-D"]
