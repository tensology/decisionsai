"""Shared native Yes/No confirmation dialog utility for DecisionsAI.

Provides one consistent, macOS AppKit-safe confirmation popup (app favicon,
Yes/No buttons, ApplicationModal, always-on-top) reused by Quit, Startup Splash
close, and any other desktop confirmation prompt.
"""

from __future__ import annotations

import os
from typing import Callable, Optional

from PyQt6 import QtCore, QtWidgets
from PyQt6.QtGui import QIcon, QPixmap

from distr.core.paths import ASSETS_DIR, ICONS_DIR


def default_confirmation_icon_path() -> Optional[str]:
    """Return the DecisionsAI favicon path for confirmation popups, falling back to tray icon."""
    for candidate in (
        os.path.join(ASSETS_DIR, "icons", "favicon.png"),
        os.path.join(ASSETS_DIR, "icons", "decisions.ico"),
        os.path.join(ICONS_DIR, "tray.png"),
    ):
        if os.path.isfile(candidate):
            return candidate
    return None


def confirm_yes_no(
    title: str,
    message: str,
    *,
    default_yes: bool = False,
    parent: Optional[QtWidgets.QWidget] = None,
    on_yes: Optional[Callable[[], object]] = None,
    on_no: Optional[Callable[[], object]] = None,
    icon_path: Optional[str] = None,
) -> bool:
    """Show the standard DecisionsAI Yes/No confirmation dialog.

    Uses a plain ``QMessageBox`` (never repositioning inside ``showEvent``) so
    macOS AppKit centers it safely inside its native ``NSAlert`` run loop.
    Returns ``True`` when the user chooses Yes, ``False`` otherwise.
    """
    msg = QtWidgets.QMessageBox(parent)
    msg.setWindowTitle(title)
    msg.setText(message)
    msg.setIcon(QtWidgets.QMessageBox.Icon.NoIcon)

    resolved_icon = icon_path if icon_path is not None else default_confirmation_icon_path()
    if resolved_icon:
        pm = QPixmap(resolved_icon)
        if not pm.isNull():
            scaled = pm.scaled(
                48,
                48,
                QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                QtCore.Qt.TransformationMode.SmoothTransformation,
            )
            msg.setIconPixmap(scaled)
            msg.setWindowIcon(QIcon(pm))

    msg.setStandardButtons(
        QtWidgets.QMessageBox.StandardButton.Yes
        | QtWidgets.QMessageBox.StandardButton.No
    )
    msg.setDefaultButton(
        QtWidgets.QMessageBox.StandardButton.Yes
        if default_yes
        else QtWidgets.QMessageBox.StandardButton.No
    )
    msg.setWindowModality(QtCore.Qt.WindowModality.ApplicationModal)
    msg.setWindowFlag(QtCore.Qt.WindowType.WindowStaysOnTopHint, True)

    confirmed = msg.exec() == QtWidgets.QMessageBox.StandardButton.Yes
    if confirmed and callable(on_yes):
        on_yes()
    elif not confirmed and callable(on_no):
        on_no()
    return confirmed
