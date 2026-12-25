"""Preview the new voice waveform inside the real PlayerWindow.

    python bin/preview_voice_wave.py                  # live player pill, Esc to close
    python bin/preview_voice_wave.py --capture /tmp/w --frames 240 --scale 3

``--capture`` drives the waveform deterministically (no timers) and writes PNG
frames, so the effect can be inspected headlessly or turned into a gif/mp4.
"""

from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import QSize, Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from distr.gui.player import PlayerWindow  # noqa: E402


def capture(outdir: str, frames: int, scale: int, fps: int) -> None:
    os.makedirs(outdir, exist_ok=True)
    app = QApplication(sys.argv)
    player = PlayerWindow()
    player.show_window()
    player.voice_wave.pause()          # drive it by hand instead of by timer
    dt = 1.0 / fps
    for i in range(frames):
        if i > 0:
            player.voice_wave.advance(dt)
        image = player.grab().toImage()
        if scale != 1:
            image = image.scaled(
                QSize(image.width() * scale, image.height() * scale),
                Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        image.save(os.path.join(outdir, f"frame_{i:04d}.png"))
    app.quit()
    print(f"wrote {frames} frames to {outdir}")


def live() -> None:
    app = QApplication(sys.argv)
    player = PlayerWindow()
    player.show_window()
    player.on_player_play()

    original = player.keyPressEvent

    def close_on_escape(event):
        if event.key() == Qt.Key.Key_Escape:
            player.close()
            app.quit()
            return
        original(event)

    player.keyPressEvent = close_on_escape  # type: ignore[method-assign]
    sys.exit(app.exec())


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--capture")
    parser.add_argument("--frames", type=int, default=240)
    parser.add_argument("--fps", type=int, default=30)
    parser.add_argument("--scale", type=int, default=3)
    args = parser.parse_args()
    if args.capture:
        capture(args.capture, args.frames, args.scale, args.fps)
    else:
        live()