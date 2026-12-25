"""PyQt desktop internationalization bridge backed by DecisionsAI's compiled locales.

Provides ``qt_t``, ``qt_tp``, and ``apply_qt_layout_direction`` so desktop
windows share the exact same ``en``, ``es``, ``fr``, ``ar`` catalogs and
automatically switch Qt layout direction to RTL when Arabic is active.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, List, Optional

from distr.core.i18n import (
    get_ui_direction,
    get_ui_language,
    translate,
    translate_plural,
)

logger = logging.getLogger(__name__)

_LANGUAGE_LISTENERS: List[Callable[[str, str], None]] = []


def qt_t(key: str, default: Optional[str] = None, lang: Optional[str] = None, **kwargs: Any) -> str:
    """Translate a UI key for PyQt desktop widgets."""
    return translate(key, lang=lang, default=default, **kwargs)


def qt_tp(
    key: str,
    count: int | float,
    default: Optional[str] = None,
    lang: Optional[str] = None,
    **kwargs: Any,
) -> str:
    """Translate a pluralized UI key for PyQt desktop widgets."""
    return translate_plural(key, count, lang=lang, default=default, **kwargs)


def apply_qt_layout_direction(target: Any, lang: Optional[str] = None) -> str:
    """Apply Qt.RightToLeft or Qt.LeftToRight on a QApplication or QWidget."""
    direction = get_ui_direction(lang)
    try:
        from PySide6.QtCore import Qt

        qt_dir = Qt.LayoutDirection.RightToLeft if direction == "rtl" else Qt.LayoutDirection.LeftToRight
        if hasattr(target, "setLayoutDirection"):
            target.setLayoutDirection(qt_dir)
    except Exception as exc:
        logger.debug("Qt layout direction skipped: %s", exc)
    return direction


def register_language_listener(callback: Callable[[str, str], None]) -> None:
    """Register a callback ``(lang, direction)`` invoked when UI language changes."""
    if callback not in _LANGUAGE_LISTENERS:
        _LANGUAGE_LISTENERS.append(callback)


def notify_qt_language_changed(lang: Optional[str] = None) -> None:
    """Notify registered desktop windows/widgets of a language or RTL switch."""
    active_lang = lang or get_ui_language()
    direction = get_ui_direction(active_lang)
    for cb in list(_LANGUAGE_LISTENERS):
        try:
            cb(active_lang, direction)
        except Exception as exc:
            logger.debug("Qt i18n listener error: %s", exc)
