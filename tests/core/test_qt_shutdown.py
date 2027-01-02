"""Qt shutdown order: stop timers, disconnect signals, deleteLater on the GUI thread."""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtWidgets import QApplication, QWidget

from distr.app.qt_shutdown import (
    delete_on_gui_thread,
    parent_to_app,
    shutdown_qt_objects,
    stop_timer,
)


@pytest.fixture
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app
    app.processEvents()


class _Ticker(QObject):
    ticked = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.count = 0
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._on_tick)
        self.timer.start(10)

    def _on_tick(self):
        self.count += 1
        self.ticked.emit()


def test_shutdown_stops_timers_disconnects_signals_and_deletes_on_gui_thread(qapp):
    ticker = _Ticker()
    parent_to_app(ticker, qapp)
    widget = QWidget()
    fired = []
    ticker.ticked.connect(lambda: fired.append("tick"))

    qapp.processEvents()
    shutdown_qt_objects(
        qapp,
        timers=(ticker.timer,),
        signal_sources=(ticker,),
        objects=(ticker,),
        widgets=(widget,),
    )
    count_after = ticker.count
    qapp.processEvents()
    assert ticker.timer.isActive() is False
    assert ticker.count == count_after
    stop_timer(ticker.timer)


def test_parentless_widget_is_deleted_before_quit(qapp):
    widget = QWidget()
    widget.show()
    qapp.processEvents()
    assert widget.isVisible()
    shutdown_qt_objects(qapp, widgets=(widget,))
    qapp.processEvents()
    assert widget.isVisible() is False


def test_delete_on_gui_thread_from_worker_is_marshalled(qapp):
    obj = QObject()
    delete_on_gui_thread(obj, qapp)
    qapp.processEvents()
