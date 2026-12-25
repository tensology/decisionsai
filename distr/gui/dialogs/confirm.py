"""Shared centered Yes/No confirmation dialog utility for DecisionsAI.

Provides one consistent confirmation popup (centered app favicon, centered
message text, centered Yes/No buttons, ApplicationModal, always-on-top) reused
by Quit, Startup Splash close, and any other desktop confirmation prompt.

Uses a clean QDialog rather than QMessageBox so macOS NSAlert cannot override
the centered icon and text alignment.
"""

from __future__ import annotations

import os
from typing import Callable, Optional

from PySide6 import QtCore, QtGui, QtWidgets
from PySide6.QtGui import QIcon, QPixmap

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
    """Show the standard centered DecisionsAI Yes/No confirmation dialog.

    Returns ``True`` when the user chooses Yes, ``False`` otherwise.
    """
    dialog = QtWidgets.QDialog(parent)
    dialog.setObjectName("decisionsConfirmDialog")
    dialog.setWindowTitle(title)
    dialog.setWindowFlags(
        QtCore.Qt.WindowType.Dialog
        | QtCore.Qt.WindowType.WindowTitleHint
        | QtCore.Qt.WindowType.CustomizeWindowHint
        | QtCore.Qt.WindowType.WindowStaysOnTopHint
    )
    dialog.setWindowModality(QtCore.Qt.WindowModality.ApplicationModal)
    dialog.setFixedWidth(340)
    dialog.setStyleSheet(
        """
        QDialog#decisionsConfirmDialog {
            background-color: #1c1c1e;
            color: #ffffff;
            border-radius: 14px;
        }
        QLabel#decisionsConfirmText {
            color: #ffffff;
            font-size: 14px;
            font-weight: 600;
            background: transparent;
        }
        QPushButton {
            min-width: 112px;
            min-height: 30px;
            padding: 5px 16px;
            border-radius: 8px;
            font-size: 13px;
            font-weight: 600;
            background-color: #3a3a3c;
            color: #ffffff;
            border: 1px solid #4a4a4e;
        }
        QPushButton:hover {
            background-color: #48484a;
        }
        QPushButton[primary="true"] {
            background-color: #0a84ff;
            border: 1px solid #0a84ff;
            color: #ffffff;
        }
        QPushButton[primary="true"]:hover {
            background-color: #3399ff;
        }
        """
    )

    layout = QtWidgets.QVBoxLayout(dialog)
    layout.setContentsMargins(24, 22, 24, 20)
    layout.setSpacing(14)

    resolved_icon = icon_path if icon_path is not None else default_confirmation_icon_path()
    if resolved_icon:
        pm = QPixmap(resolved_icon)
        if not pm.isNull():
            dialog.setWindowIcon(QIcon(pm))
            icon_lbl = QtWidgets.QLabel(dialog)
            icon_lbl.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
            icon_lbl.setStyleSheet("background: transparent;")
            icon_lbl.setPixmap(
                pm.scaled(
                    52,
                    52,
                    QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                    QtCore.Qt.TransformationMode.SmoothTransformation,
                )
            )
            layout.addWidget(icon_lbl, 0, QtCore.Qt.AlignmentFlag.AlignHCenter)

    text_lbl = QtWidgets.QLabel(message, dialog)
    text_lbl.setObjectName("decisionsConfirmText")
    text_lbl.setWordWrap(True)
    text_lbl.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
    layout.addWidget(text_lbl)

    btn_row = QtWidgets.QHBoxLayout()
    btn_row.setSpacing(10)
    btn_row.addStretch()

    no_btn = QtWidgets.QPushButton("No", dialog)
    yes_btn = QtWidgets.QPushButton("Yes", dialog)
    yes_btn.setProperty("primary", bool(default_yes))
    no_btn.setProperty("primary", not bool(default_yes))
    if default_yes:
        yes_btn.setDefault(True)
        yes_btn.setAutoDefault(True)
    else:
        no_btn.setDefault(True)
        no_btn.setAutoDefault(True)

    no_btn.clicked.connect(dialog.reject)
    yes_btn.clicked.connect(dialog.accept)

    btn_row.addWidget(no_btn)
    btn_row.addWidget(yes_btn)
    btn_row.addStretch()
    layout.addLayout(btn_row)

    dialog.adjustSize()
    # Center on the parent window if visible, otherwise primary screen
    if parent is not None and parent.isVisible():
        pg = parent.frameGeometry()
        dialog.move(
            pg.center().x() - dialog.width() // 2,
            pg.center().y() - dialog.height() // 2,
        )
    else:
        screen = QtWidgets.QApplication.primaryScreen()
        if screen is not None:
            sg = screen.availableGeometry()
            dialog.move(
                sg.center().x() - dialog.width() // 2,
                sg.center().y() - dialog.height() // 2,
            )

    confirmed = dialog.exec() == QtWidgets.QDialog.DialogCode.Accepted
    if confirmed and callable(on_yes):
        on_yes()
    elif not confirmed and callable(on_no):
        on_no()
    return confirmed
