"""macOS desktop permission setup dialog - styled with canonical `--studio-*` tokens and focus auto-refresh."""

from __future__ import annotations

import logging

from PySide6 import QtWidgets
from PySide6.QtCore import Qt

from distr.core.macos_permissions import (
    collect_permission_report,
    mark_permissions_setup_dismissed,
    open_privacy_pane,
    permissions_setup_needed,
    request_python_permission,
    user_facing_permission_failures,
)

logger = logging.getLogger(__name__)

# Canonical DecisionsAI `--studio-*` contract from design-system.html
_STUDIO_DIALOG_STYLE = """
    QDialog {
        background-color: #0d1642;
        color: #ececf1;
    }
    QLabel {
        color: #ececf1;
        background: transparent;
        border: none;
        font-size: 13px;
    }
    QLabel#mutedIntro {
        color: #a5acc5;
        font-size: 13px;
    }
    QLabel#itemDetail {
        color: #a5acc5;
        font-size: 12px;
    }
    QLabel#badgeWarn {
        background-color: rgba(245, 158, 11, 0.16);
        color: #fbbf24;
        border: 1px solid rgba(245, 158, 11, 0.38);
        border-radius: 6px;
        padding: 3px 9px;
        font-size: 11px;
        font-weight: 600;
    }
    QLabel#badgeOk {
        background-color: rgba(34, 197, 94, 0.16);
        color: #4ade80;
        border: 1px solid rgba(34, 197, 94, 0.38);
        border-radius: 6px;
        padding: 3px 9px;
        font-size: 11px;
        font-weight: 600;
    }
    QScrollBar:vertical {
        background: transparent;
        width: 8px;
        margin: 2px 0 2px 4px;
    }
    QScrollBar::handle:vertical {
        background: rgba(255, 255, 255, 0.22);
        border-radius: 4px;
        min-height: 24px;
    }
    QScrollBar::handle:vertical:hover {
        background: rgba(255, 255, 255, 0.34);
    }
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
        height: 0px;
    }
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {
        background: transparent;
    }
    QFrame#itemFrame {
        background-color: #1b2140;
        border: 1px solid rgba(255, 255, 255, 0.12);
        border-radius: 10px;
    }
    QPushButton {
        background-color: #28315e;
        color: #ececf1;
        border: 1px solid rgba(255, 255, 255, 0.20);
        border-radius: 8px;
        padding: 7px 14px;
        font-size: 13px;
        font-weight: 600;
    }
    QPushButton:hover {
        background-color: #323d73;
    }
    QPushButton:focus {
        border: 2px solid #f97316;
    }
    QPushButton#ghostBtn {
        background-color: transparent;
        color: #a5acc5;
        border: 1px solid rgba(255, 255, 255, 0.12);
    }
    QPushButton#ghostBtn:hover {
        color: #ececf1;
        background-color: #1b2140;
    }
    QPushButton#primaryBtn {
        background-color: #f97316;
        color: #0d1642;
        border: 1px solid #f97316;
    }
    QPushButton#primaryBtn:hover {
        background-color: #fb923c;
        border-color: #fb923c;
    }
"""


class MacOSPermissionsDialog(QtWidgets.QDialog):
    """Guide the user through macOS privacy toggles, auto-refreshing when switching back from System Settings."""

    def __init__(self, parent=None, *, initial_report: dict | None = None, start_sidecar: bool = True):
        super().__init__(parent)
        self.setWindowTitle("Allow DecisionsAI on this Mac")
        self.setModal(True)
        self.setMinimumWidth(540)
        self.setMinimumHeight(340)
        self.resize(560, 470)
        self.setStyleSheet(_STUDIO_DIALOG_STYLE)
        self.setWindowFlags(
            Qt.WindowType.Dialog
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowTitleHint
            | Qt.WindowType.WindowCloseButtonHint
        )

        self._start_sidecar = start_sidecar
        self._report: dict = initial_report or {}
        self._items_layout: QtWidgets.QVBoxLayout | None = None
        self._was_inactive = False

        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 18)
        root.setSpacing(12)

        intro = QtWidgets.QLabel(
            "Enable the permissions below in System Settings so DecisionsAI can capture frames, "
            "act inside windows, and hear push-to-talk. Switching back here refreshes status automatically. "
            "After granting Screen Recording, macOS asks to reopen DecisionsAI and resumes right where you left off."
        )
        intro.setObjectName("mutedIntro")
        intro.setWordWrap(True)
        root.addWidget(intro)

        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        self._items_host = QtWidgets.QWidget()
        self._items_host.setStyleSheet("background: transparent;")
        self._items_layout = QtWidgets.QVBoxLayout(self._items_host)
        self._items_layout.setContentsMargins(0, 0, 0, 0)
        self._items_layout.setSpacing(10)
        scroll.setWidget(self._items_host)
        root.addWidget(scroll, stretch=1)

        actions = QtWidgets.QHBoxLayout()
        actions.setSpacing(10)

        self._continue_btn = QtWidgets.QPushButton("Skip for now")
        self._continue_btn.setObjectName("ghostBtn")
        self._continue_btn.clicked.connect(self._continue)
        actions.addWidget(self._continue_btn)

        actions.addStretch()

        self._check_btn = QtWidgets.QPushButton("Refresh")
        self._check_btn.clicked.connect(self._reload)
        actions.addWidget(self._check_btn)

        self._open_all_btn = QtWidgets.QPushButton("Open System Settings")
        self._open_all_btn.setObjectName("primaryBtn")
        self._open_all_btn.clicked.connect(self._open_all_missing)
        actions.addWidget(self._open_all_btn)

        root.addLayout(actions)

        app = QtWidgets.QApplication.instance()
        if app is not None and hasattr(app, "applicationStateChanged"):
            app.applicationStateChanged.connect(self._on_app_state_changed)

        if initial_report is not None:
            self._render_report(initial_report)
        else:
            self._reload()

    def _on_app_state_changed(self, state: Qt.ApplicationState) -> None:
        if state != Qt.ApplicationState.ApplicationActive:
            self._was_inactive = True
            return
        if self.isVisible() and self._was_inactive:
            self._was_inactive = False
            self._reload()

    def _continue(self) -> None:
        mark_permissions_setup_dismissed()
        self.accept()

    def _clear_items(self) -> None:
        if not self._items_layout:
            return
        while self._items_layout.count():
            child = self._items_layout.takeAt(0)
            if child.widget():
                child.widget().deleteLater()

    def _reload(self) -> None:
        try:
            from distr.core.onboarding_state import load_onboarding_state, save_onboarding_state

            st = load_onboarding_state()
            if not st.completed and st.resume_step != "permissions":
                st.advance_to("permissions")
                save_onboarding_state(st)
        except Exception:
            pass

        report = collect_permission_report(start_sidecar=self._start_sidecar)
        self._render_report(report)

    def _render_report(self, report: dict) -> None:
        self._report = report
        if not permissions_setup_needed(self._report):
            mark_permissions_setup_dismissed()
            self.accept()
            return

        self._clear_items()
        failures = user_facing_permission_failures(self._report)
        if not failures:
            mark_permissions_setup_dismissed()
            self.accept()
            return

        for item in failures:
            self._items_layout.addWidget(self._build_item_row(item))
        self._items_layout.addStretch()

    def _build_item_row(self, item: dict) -> QtWidgets.QFrame:
        frame = QtWidgets.QFrame()
        frame.setObjectName("itemFrame")
        layout = QtWidgets.QVBoxLayout(frame)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(6)

        header = QtWidgets.QHBoxLayout()
        title = QtWidgets.QLabel(item.get("title") or item.get("id") or "Permission")
        title.setStyleSheet("font-weight: 600; font-size: 13px;")
        header.addWidget(title, stretch=1)

        status = QtWidgets.QLabel("NEEDS SETUP")
        status.setObjectName("badgeWarn")
        header.addWidget(status, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(header)

        if item.get("detail"):
            detail = QtWidgets.QLabel(str(item["detail"]))
            detail.setObjectName("itemDetail")
            detail.setWordWrap(True)
            layout.addWidget(detail)

        if item.get("enable_in_settings") and item.get("enable_in_settings") != item.get("detail"):
            hint = QtWidgets.QLabel(str(item["enable_in_settings"]))
            hint.setObjectName("itemDetail")
            hint.setWordWrap(True)
            layout.addWidget(hint)

        pane = item.get("settings_pane")
        can_prompt = bool(item.get("can_prompt") and item.get("prompt_target"))
        if pane or can_prompt:
            row = QtWidgets.QHBoxLayout()
            row.setSpacing(8)
            if pane:
                open_btn = QtWidgets.QPushButton("Open pane")
                open_btn.clicked.connect(lambda _=False, p=pane: open_privacy_pane(str(p)))
                row.addWidget(open_btn)
            if can_prompt:
                prompt_btn = QtWidgets.QPushButton("Prompt now")
                target = str(item["prompt_target"])

                def _prompt(_checked=False, t=target) -> None:
                    request_python_permission(t)
                    self._reload()

                prompt_btn.clicked.connect(_prompt)
                row.addWidget(prompt_btn)
            row.addStretch()
            layout.addLayout(row)

        return frame

    def _open_all_missing(self) -> None:
        opened: set[str] = set()
        for item in user_facing_permission_failures(self._report):
            panes = item.get("settings_panes") or []
            if not panes and item.get("settings_pane"):
                panes = [item["settings_pane"]]
            for pane in panes:
                key = str(pane)
                if key not in opened:
                    open_privacy_pane(key)
                    opened.add(key)


def offer_macos_permissions_setup(parent=None) -> bool:
    """Show the setup dialog only when desktop permissions are still incomplete."""
    import platform

    if platform.system() != "Darwin":
        return True

    report = collect_permission_report(start_sidecar=True)
    if not permissions_setup_needed(report):
        logger.debug("macOS permissions complete - skipping setup dialog")
        return True

    dlg = MacOSPermissionsDialog(parent, initial_report=report)
    dlg.exec()
    return not permissions_setup_needed(collect_permission_report(start_sidecar=False))
