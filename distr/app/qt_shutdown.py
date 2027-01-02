"""Deterministic Qt shutdown helpers.

QObjects, QTimers, and signal sources must be stopped and destroyed on the GUI
thread. Parentless widgets that outlive QApplication, or callbacks that fire
after deleteLater, are a common source of QObject-destructor SIGSEGV.
"""

from __future__ import annotations

import logging
from typing import Any, Iterable

logger = logging.getLogger(__name__)


def on_gui_thread(app: Any | None = None) -> bool:
    """Return True when the caller is on the Qt GUI thread."""
    try:
        from PySide6.QtCore import QThread
        from PySide6.QtWidgets import QApplication
    except Exception:
        return True
    instance = app if app is not None else QApplication.instance()
    if instance is None:
        return True
    try:
        return QThread.currentThread() == instance.thread()
    except Exception:
        return True


def stop_timer(timer: Any) -> None:
    """Stop a QTimer if it is still alive."""
    if timer is None:
        return
    try:
        stop = getattr(timer, "stop", None)
        if callable(stop):
            stop()
    except RuntimeError:
        pass
    except Exception:
        logger.debug("Failed to stop Qt timer", exc_info=True)


def disconnect_signals(source: Any) -> None:
    """Disconnect every signal on a QObject, ignoring already-deleted wrappers."""
    if source is None:
        return
    try:
        disconnect = getattr(source, "disconnect", None)
        if callable(disconnect):
            disconnect()
            return
    except (TypeError, RuntimeError):
        pass
    except Exception:
        logger.debug("Failed to disconnect Qt signals", exc_info=True)
    meta = getattr(source, "metaObject", None)
    if not callable(meta):
        return
    try:
        obj_meta = source.metaObject()
        for index in range(obj_meta.methodCount()):
            method = obj_meta.method(index)
            if method.methodType() == method.MethodType.Signal:
                try:
                    source.disconnect(method.name().data().decode())
                except Exception:
                    pass
    except Exception:
        logger.debug("Failed to walk Qt signals for disconnect", exc_info=True)


def delete_on_gui_thread(obj: Any, app: Any | None = None) -> None:
    """Schedule QObject deletion on the GUI thread."""
    if obj is None:
        return
    try:
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication
    except Exception:
        return
    instance = app if app is not None else QApplication.instance()

    def _delete() -> None:
        try:
            delete_later = getattr(obj, "deleteLater", None)
            if callable(delete_later):
                delete_later()
        except RuntimeError:
            pass
        except Exception:
            logger.debug("deleteLater failed during Qt shutdown", exc_info=True)

    if instance is None or on_gui_thread(instance):
        _delete()
        return
    try:
        QTimer.singleShot(0, instance, _delete)
    except Exception:
        logger.debug("Could not marshal deleteLater onto the GUI thread", exc_info=True)


def parent_to_app(obj: Any, app: Any) -> None:
    """Give a parentless QObject the application as its owner."""
    if obj is None or app is None:
        return
    try:
        if getattr(obj, "parent", lambda: None)() is None:
            obj.setParent(app)
    except Exception:
        logger.debug("Could not parent Qt object to the application", exc_info=True)


def shutdown_qt_objects(
    app: Any,
    *,
    timers: Iterable[Any] = (),
    signal_sources: Iterable[Any] = (),
    objects: Iterable[Any] = (),
    widgets: Iterable[Any] = (),
) -> None:
    """Stop timers, disconnect signals, then deleteLater on the GUI thread.

    Call this before QApplication.quit(). The caller still owns process-level
    cleanup (child processes, IPC, databases).
    """
    for timer in timers:
        stop_timer(timer)
    for source in signal_sources:
        disconnect_signals(source)
    for widget in widgets:
        if widget is None:
            continue
        try:
            hide = getattr(widget, "hide", None)
            if callable(hide):
                hide()
        except Exception:
            pass
        delete_on_gui_thread(widget, app)
    for obj in objects:
        delete_on_gui_thread(obj, app)
    try:
        process = getattr(app, "processEvents", None)
        if callable(process):
            process()
    except Exception:
        logger.debug("processEvents failed during Qt shutdown", exc_info=True)
