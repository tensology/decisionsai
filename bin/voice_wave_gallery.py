"""Clickable gallery of voice visualiser options.

    python bin/voice_wave_gallery.py

Each option renders live in a player-shaped pill with a number pin on the left.
Click a row (or press 1-5) to pick one; the selection is printed to stdout and
shown at the bottom. Esc closes.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import QPointF, QRectF, Qt  # noqa: E402
from PySide6.QtGui import QColor, QFont, QIcon, QPainter  # noqa: E402
from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

from distr.core.paths import ICONS_DIR  # noqa: E402
from distr.gui.voice_wave import STYLES, VoiceWaveDisplay  # noqa: E402

# The three intertwining weaves plus the self-mutating variant.
OPTIONS = STYLES[:4]

PILL_W, PILL_H = 300, 60
RADIUS = 30
ROW_GAP = 16
PAD_TOP = 52
PAD_LEFT = 16
PIN_SIZE = 30
LABEL_GAP = 14
LABEL_W = 128
PREVIEW_FPS_MS = 50

BG = QColor(11, 11, 13)
INK = QColor(233, 233, 238)
DIM = QColor(138, 138, 150)
ACCENT = QColor(0, 224, 144)
SELECTED_FILL = QColor(32, 32, 38)


class Pill(QWidget):
    """Player-shaped preview: black rounded pill with the real stop icon."""

    def __init__(self, style_index: int, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(PILL_W, PILL_H)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.wave = VoiceWaveDisplay(self, style_index=style_index)
        self.wave.setGeometry(0, 0, PILL_W, PILL_H)
        self.wave.set_frame_interval(PREVIEW_FPS_MS)
        self.wave.start()
        self._icon = QIcon(os.path.join(ICONS_DIR, "stop.png"))

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(0, 0, 0))
        painter.drawRoundedRect(self.rect(), RADIUS, RADIUS)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
        if not self._icon.isNull():
            self._icon.paint(painter, PILL_W - 40, 14, 32, 32)
        painter.end()


class Gallery(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Voice visualiser options")
        self.setFixedSize(
            PAD_LEFT + PIN_SIZE + LABEL_GAP + PILL_W + LABEL_GAP + LABEL_W + PAD_LEFT,
            PAD_TOP + len(OPTIONS) * (PILL_H + ROW_GAP) + 34,
        )
        self.selected = 0
        self._rows: list[Pill] = []
        for index, _style in enumerate(OPTIONS):
            pill = Pill(index, self)
            pill.move(PAD_LEFT + PIN_SIZE + LABEL_GAP, PAD_TOP + index * (PILL_H + ROW_GAP))
            pill.setCursor(Qt.CursorShape.PointingHandCursor)
            self._rows.append(pill)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    # -- input -------------------------------------------------------------
    def _row_at(self, y: int) -> int | None:
        for index in range(len(OPTIONS)):
            top = PAD_TOP + index * (PILL_H + ROW_GAP)
            if top - ROW_GAP // 2 <= y <= top + PILL_H + ROW_GAP // 2:
                return index
        return None

    def mousePressEvent(self, event) -> None:  # noqa: N802
        index = self._row_at(int(event.position().y()))
        if index is not None:
            self.select(index)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() == Qt.Key.Key_Escape:
            self.close()
            return
        text = event.text()
        if text.isdigit():
            index = int(text) - 1
            if 0 <= index < len(OPTIONS):
                self.select(index)

    def select(self, index: int) -> None:
        self.selected = index
        style = OPTIONS[index]
        print(f"SELECTED {index + 1}: {style.label} ({style.key})", flush=True)
        self.update()

    # -- painting ----------------------------------------------------------
    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(), BG)

        title = QFont()
        title.setPointSize(13)
        title.setBold(True)
        painter.setFont(title)
        painter.setPen(INK)
        painter.drawText(PAD_LEFT, 30, "Pick a voice visualiser")

        hint = QFont()
        hint.setPointSize(10)
        painter.setFont(hint)
        painter.setPen(DIM)
        painter.drawText(PAD_LEFT, 44, "Click a row or press its number. Esc closes.")

        for index, style in enumerate(OPTIONS):
            top = PAD_TOP + index * (PILL_H + ROW_GAP)
            chosen = index == self.selected

            pin = QRectF(PAD_LEFT, top + (PILL_H - PIN_SIZE) / 2.0, PIN_SIZE, PIN_SIZE)
            if chosen:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(ACCENT)
                painter.drawRoundedRect(pin, 9, 9)
                painter.setPen(QColor(8, 8, 10))
            else:
                painter.setPen(QColor(70, 70, 82))
                painter.setBrush(SELECTED_FILL)
                painter.drawRoundedRect(pin, 9, 9)
                painter.setPen(INK)

            number = QFont()
            number.setPointSize(12)
            number.setBold(True)
            painter.setFont(number)
            painter.drawText(pin, Qt.AlignmentFlag.AlignCenter, str(index + 1))

            label_x = PAD_LEFT + PIN_SIZE + LABEL_GAP + PILL_W + LABEL_GAP
            label = QFont()
            label.setPointSize(11)
            label.setBold(chosen)
            painter.setFont(label)
            painter.setPen(INK if chosen else DIM)
            painter.drawText(
                QPointF(label_x, top + PILL_H / 2.0 + 4),
                style.label,
            )

            if chosen:
                painter.setPen(QColor(0, 224, 144, 120))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRoundedRect(
                    QRectF(PAD_LEFT + PIN_SIZE + LABEL_GAP - 3, top - 3, PILL_W + 6, PILL_H + 6),
                    RADIUS + 3,
                    RADIUS + 3,
                )

        footer = QFont()
        footer.setPointSize(11)
        footer.setBold(True)
        painter.setFont(footer)
        painter.setPen(ACCENT)
        style = OPTIONS[self.selected]
        painter.drawText(
            PAD_LEFT,
            self.height() - 12,
            f"Selected: {self.selected + 1} — {style.label}",
        )
        painter.end()


def main() -> None:
    app = QApplication(sys.argv)
    gallery = Gallery()
    gallery.show()
    gallery.raise_()
    gallery.activateWindow()
    gallery.setFocus()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()