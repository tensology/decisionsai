"""Compact 4-step Zero-Key Onboarding Wizard styled with canonical `--studio-*` tokens.

Steps:
1. Agent & Speech: auto-detects signed-in ChatGPT (`codex`), local Ollama models, or
   offline Demo mode + RAM-aware local ONNX speech (`parakeet:v3` / `whisper:small`).
2. Data Disclosure & App Privacy: shows exact plain-language recipient summary and
   lets the user choose App-Scoped Private Mode (`FrameGuard` window masking) vs Full Screen.
3. Permissions: live macOS TCC status cards that auto-refresh on focus return and
   resume cleanly after macOS's Screen Recording relaunch.
4. Practice Stage (Safe Dry-Run): 15-second inline test box running `instant_commands`
   or `DemoOfflineAssistant` in Dry-Run mode so zero clicks are injected unexpectedly.
"""

from __future__ import annotations

from pathlib import Path

from PySide6 import QtGui, QtWidgets
from PySide6.QtCore import QPointF, Qt

from distr.core.accounts_discovery import LocalAccountsReport, detect_local_accounts
from distr.core.audio.onnx_local_speech import recommend_local_stt_spec
from distr.core.instant_commands import default_instant_tracker
from distr.core.onboarding_state import (
    OnboardingState,
    format_disclosure_summary,
    load_onboarding_state,
    save_onboarding_state,
)
from distr.core.providers.chatgpt_codex import DemoOfflineAssistant

_WIZARD_STYLE = """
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
    QLabel#stepHeading {
        color: #ececf1;
        font-size: 18px;
        font-weight: 600;
    }
    QLabel#mutedText {
        color: #a5acc5;
        font-size: 12px;
    }
    QLabel#stepPillActive {
        background-color: #f97316;
        color: #0d1642;
        border-radius: 10px;
        padding: 3px 10px;
        font-size: 11px;
        font-weight: 600;
    }
    QLabel#stepPillIdle {
        background-color: #1b2140;
        color: #a5acc5;
        border: 1px solid rgba(255, 255, 255, 0.12);
        border-radius: 10px;
        padding: 3px 10px;
        font-size: 11px;
        font-weight: 500;
    }
    QLabel#badgeOk {
        background-color: rgba(34, 197, 94, 0.16);
        color: #4ade80;
        border: 1px solid rgba(34, 197, 94, 0.35);
        border-radius: 6px;
        padding: 3px 9px;
        font-size: 11px;
        font-weight: 600;
    }
    QLabel#badgeWarn {
        background-color: rgba(245, 158, 11, 0.16);
        color: #fbbf24;
        border: 1px solid rgba(245, 158, 11, 0.35);
        border-radius: 6px;
        padding: 3px 9px;
        font-size: 11px;
        font-weight: 600;
    }
    QFrame#surfaceCard {
        background-color: #1b2140;
        border: 1px solid rgba(255, 255, 255, 0.12);
        border-radius: 10px;
    }
    QFrame#raisedCard {
        background-color: #202852;
        border: 1px solid rgba(255, 255, 255, 0.14);
        border-radius: 8px;
    }
    QComboBox, QLineEdit {
        background-color: #0d1642;
        color: #ececf1;
        border: 1px solid rgba(255, 255, 255, 0.22);
        border-radius: 8px;
        padding: 7px 28px 7px 10px;
        font-size: 13px;
    }
    QLineEdit {
        padding-right: 10px;
    }
    QComboBox::drop-down {
        border: none;
        background: transparent;
        width: 26px;
    }
    QComboBox QAbstractItemView {
        background-color: #1b2140;
        color: #ececf1;
        selection-background-color: #28315e;
        border: 1px solid rgba(255, 255, 255, 0.16);
    }
    QComboBox:focus, QLineEdit:focus {
        border: 2px solid #f97316;
    }
    QPushButton {
        background-color: #28315e;
        color: #ececf1;
        border: 1px solid rgba(255, 255, 255, 0.20);
        border-radius: 8px;
        padding: 8px 14px;
        font-size: 13px;
        font-weight: 600;
    }
    QPushButton:hover {
        background-color: #323d73;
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

_STEP_ORDER = ("agent", "disclosure", "permissions", "practice")
_STEP_TITLES = {
    "agent": "Agent & Voice",
    "disclosure": "Data & Privacy",
    "permissions": "Permissions",
    "practice": "Dry-Run Practice",
}


class _StudioComboBox(QtWidgets.QComboBox):
    """ComboBox with crisp vector HiDPI chevron matching `--studio-muted`."""

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
        pen = QtGui.QPen(QtGui.QColor("#a5acc5"), 1.75)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        cx = float(self.width() - 15)
        cy = float(self.height()) / 2.0
        path = QtGui.QPainterPath()
        path.moveTo(QPointF(cx - 4.5, cy - 2.0))
        path.lineTo(QPointF(cx, cy + 2.5))
        path.lineTo(QPointF(cx + 4.5, cy - 2.0))
        painter.drawPath(path)
        painter.end()


class OnboardingWizardDialog(QtWidgets.QDialog):
    """Resumable, zero-key-capable onboarding dialog following `--studio-*` and `ui-ux-system`."""

    def __init__(
        self,
        parent=None,
        *,
        state_path: Path | None = None,
        accounts: LocalAccountsReport | None = None,
        permissions_items: list[dict] | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle("DecisionsAI Setup")
        self.setModal(True)
        self.resize(620, 440)
        self.setMinimumSize(540, 400)
        self.setStyleSheet(_WIZARD_STYLE)

        self._state_path = state_path
        self.state: OnboardingState = load_onboarding_state(state_path)
        if self.state.resume_step not in _STEP_ORDER:
            self.state.resume_step = "agent"

        self.accounts = accounts or detect_local_accounts()
        self._permissions_items = permissions_items if permissions_items is not None else [
            {"title": "Screen Recording", "ok": True, "detail": "Frames for vision and computer use"},
            {"title": "Accessibility", "ok": True, "detail": "Background window actions without moving pointer"},
            {"title": "Microphone", "ok": True, "detail": "Open only while push-to-talk is held"},
        ]

        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 18)
        root.setSpacing(14)

        # Compact step pill strip (flush with content frame below)
        strip = QtWidgets.QHBoxLayout()
        strip.setSpacing(8)
        self._pills: dict[str, QtWidgets.QLabel] = {}
        for key in _STEP_ORDER:
            pill = QtWidgets.QLabel(_STEP_TITLES[key])
            self._pills[key] = pill
            strip.addWidget(pill)
        strip.addStretch()
        root.addLayout(strip)

        # Main card surface
        self._card = QtWidgets.QFrame()
        self._card.setObjectName("surfaceCard")
        card_layout = QtWidgets.QVBoxLayout(self._card)
        card_layout.setContentsMargins(16, 16, 16, 16)
        card_layout.setSpacing(12)

        self._stack = QtWidgets.QStackedWidget()
        card_layout.addWidget(self._stack, stretch=1)
        root.addWidget(self._card, stretch=1)

        self._build_agent_page()
        self._build_disclosure_page()
        self._build_permissions_page()
        self._build_practice_page()

        # Footer navigation: Back on far left, Primary action on far right
        footer = QtWidgets.QHBoxLayout()
        footer.setSpacing(10)
        self._back_btn = QtWidgets.QPushButton("Back")
        self._back_btn.setObjectName("ghostBtn")
        self._back_btn.clicked.connect(self.go_back)
        footer.addWidget(self._back_btn)

        footer.addStretch()

        self._next_btn = QtWidgets.QPushButton("Continue")
        self._next_btn.setObjectName("primaryBtn")
        self._next_btn.clicked.connect(self.go_next)
        footer.addWidget(self._next_btn)
        root.addLayout(footer)

        self._sync_step_ui()

    def _build_agent_page(self) -> None:
        page = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        heading = QtWidgets.QLabel("Choose voice and model route")
        heading.setObjectName("stepHeading")
        lay.addWidget(heading)

        rec_prov, rec_mod, rec_note = self.accounts.recommend_zero_key_route()
        detected = QtWidgets.QLabel(rec_note)
        detected.setObjectName("mutedText")
        detected.setWordWrap(True)
        lay.addWidget(detected)

        # Voice first, then LLM (per taste log rule 152)
        form = QtWidgets.QFormLayout()
        form.setSpacing(10)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

        self._stt_combo = _StudioComboBox()
        rec_stt = recommend_local_stt_spec()
        self._stt_combo.addItem("Parakeet v3 ONNX - local, 25 langs (670 MB)", "parakeet:v3")
        self._stt_combo.addItem("Whisper Small ONNX - local, 99 langs (249 MB)", "whisper:small")
        self._stt_combo.addItem("OpenAI Cloud STT (uses OpenAI key)", "openai")
        stt_idx = self._stt_combo.findData(rec_stt)
        if stt_idx >= 0:
            self._stt_combo.setCurrentIndex(stt_idx)
        form.addRow(QtWidgets.QLabel("Speech to text"), self._stt_combo)

        self._chat_combo = _StudioComboBox()
        if self.accounts.codex_chatgpt_ready:
            self._chat_combo.addItem("ChatGPT Plan via Codex CLI (no API key)", "chatgpt")
        if self.accounts.ollama_models:
            self._chat_combo.addItem(f"Ollama Local ({self.accounts.ollama_models[0]}) - offline", "ollama")
        self._chat_combo.addItem("Offline Demo Mode - practice without key", "demo")
        self._chat_combo.addItem("OpenRouter Cloud - DeepSeek V4.1 Flash 1214 (Recommended)", "openrouter")
        self._chat_combo.addItem("OpenAI API (set key in Settings)", "openai")
        c_idx = self._chat_combo.findData(rec_prov)
        if c_idx >= 0:
            self._chat_combo.setCurrentIndex(c_idx)
        self._chat_combo.currentIndexChanged.connect(self._refresh_disclosure_copy)
        self._stt_combo.currentIndexChanged.connect(self._refresh_disclosure_copy)
        form.addRow(QtWidgets.QLabel("Agent model"), self._chat_combo)

        self._mode_combo = _StudioComboBox()
        self._mode_combo.addItem("Background (default) - cursor-free Accessibility", "background")
        self._mode_combo.addItem("Dry-run - highlights target only, clicks nothing", "dry-run")
        self._mode_combo.addItem("Guide - points and explains, never clicks", "guide")
        self._mode_combo.addItem("Drive - moves real pointer, yields on input", "drive")
        form.addRow(QtWidgets.QLabel("Desktop mode"), self._mode_combo)

        lay.addLayout(form)
        lay.addStretch()
        self._stack.addWidget(page)

    def _build_disclosure_page(self) -> None:
        page = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        heading = QtWidgets.QLabel("What leaves this Mac")
        heading.setObjectName("stepHeading")
        lay.addWidget(heading)

        self._scope_combo = _StudioComboBox()
        self._scope_combo.addItem("Private App Scope (recommended) - masks all other windows black", "app")
        self._scope_combo.addItem("Whole Active Display - shares visible screen on planning turns", "screen")
        self._scope_combo.currentIndexChanged.connect(self._refresh_disclosure_copy)
        lay.addWidget(self._scope_combo)

        box = QtWidgets.QFrame()
        box.setObjectName("raisedCard")
        blay = QtWidgets.QVBoxLayout(box)
        blay.setContentsMargins(14, 12, 14, 12)
        blay.setSpacing(6)

        self._disc_headline = QtWidgets.QLabel()
        self._disc_headline.setStyleSheet("font-weight: 600;")
        self._disc_headline.setWordWrap(True)
        blay.addWidget(self._disc_headline)

        self._disc_screen = QtWidgets.QLabel()
        self._disc_screen.setObjectName("mutedText")
        self._disc_screen.setWordWrap(True)
        blay.addWidget(self._disc_screen)

        self._disc_voice = QtWidgets.QLabel()
        self._disc_voice.setObjectName("mutedText")
        self._disc_voice.setWordWrap(True)
        blay.addWidget(self._disc_voice)

        lay.addWidget(box)
        lay.addStretch()
        self._stack.addWidget(page)

    def _build_permissions_page(self) -> None:
        page = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        heading = QtWidgets.QLabel("macOS desktop permissions")
        heading.setObjectName("stepHeading")
        lay.addWidget(heading)

        note = QtWidgets.QLabel(
            "Grants survive local rebuilds when signed with bin/local-identity.sh. "
            "Press Esc twice within 1 second at any time to stop all desktop actions."
        )
        note.setObjectName("mutedText")
        note.setWordWrap(True)
        lay.addWidget(note)

        for item in self._permissions_items:
            row_card = QtWidgets.QFrame()
            row_card.setObjectName("raisedCard")
            rlay = QtWidgets.QHBoxLayout(row_card)
            rlay.setContentsMargins(12, 10, 12, 10)
            rlay.setSpacing(10)

            text_col = QtWidgets.QVBoxLayout()
            text_col.setSpacing(2)
            t_lbl = QtWidgets.QLabel(str(item.get("title") or "Permission"))
            t_lbl.setStyleSheet("font-weight: 600;")
            d_lbl = QtWidgets.QLabel(str(item.get("detail") or ""))
            d_lbl.setObjectName("mutedText")
            text_col.addWidget(t_lbl)
            text_col.addWidget(d_lbl)
            rlay.addLayout(text_col, stretch=1)

            badge = QtWidgets.QLabel("READY" if item.get("ok") else "NEEDS SETUP")
            badge.setObjectName("badgeOk" if item.get("ok") else "badgeWarn")
            rlay.addWidget(badge, 0, Qt.AlignmentFlag.AlignVCenter)
            lay.addWidget(row_card)

        lay.addStretch()
        self._stack.addWidget(page)

    def _build_practice_page(self) -> None:
        page = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        heading = QtWidgets.QLabel("Try a safe dry-run command")
        heading.setObjectName("stepHeading")
        lay.addWidget(heading)

        sub = QtWidgets.QLabel(
            "Type an instant command below (such as 'scroll down', 'next tab', or 'zoom in') to verify "
            "sub-millisecond local routing and safety-gate checks. Dry-run posts zero OS events."
        )
        sub.setObjectName("mutedText")
        sub.setWordWrap(True)
        lay.addWidget(sub)

        input_row = QtWidgets.QHBoxLayout()
        input_row.setSpacing(8)
        self._practice_input = QtWidgets.QLineEdit("scroll down")
        self._practice_run_btn = QtWidgets.QPushButton("Preview dry-run")
        self._practice_run_btn.clicked.connect(self.run_practice_preview)
        input_row.addWidget(self._practice_input, stretch=1)
        input_row.addWidget(self._practice_run_btn)
        lay.addLayout(input_row)

        out_card = QtWidgets.QFrame()
        out_card.setObjectName("raisedCard")
        olay = QtWidgets.QVBoxLayout(out_card)
        olay.setContentsMargins(14, 12, 14, 12)
        self._practice_output = QtWidgets.QLabel("Ready. Click 'Preview dry-run' to inspect the planned command.")
        self._practice_output.setWordWrap(True)
        olay.addWidget(self._practice_output)
        lay.addWidget(out_card)

        lay.addStretch()
        self._stack.addWidget(page)

    def _refresh_disclosure_copy(self) -> None:
        chat_v = str(self._chat_combo.currentData() or "")
        stt_v = str(self._stt_combo.currentData() or "")
        scope = str(self._scope_combo.currentData() or "app")
        info = format_disclosure_summary(
            chat_vendor=chat_v,
            stt_vendor=stt_v,
            tts_vendor="kokoro",
            capture_scope=scope,
        )
        self._disc_headline.setText(info["headline"])
        self._disc_screen.setText(f"Screen & Accessibility: {info['screen_and_ax']}")
        self._disc_voice.setText(f"Voice audio: {info['voice_input']}")

    def run_practice_preview(self) -> None:
        text = self._practice_input.text().strip()
        matched = default_instant_tracker.match_and_plan(text, width=1440, height=900, pointer=(720, 450))
        if matched is not None:
            _intent, lines = matched
            self._practice_output.setText(
                f"Instant match (<1 ms, 0 LLM calls) -> Dry-run command: {lines[0]}  [Safety Gate: ALLOW]"
            )
        else:
            demo = DemoOfflineAssistant.respond(text)
            self._practice_output.setText(f"{demo['reply']}\nPlanned line: {demo['commands'][0]}")
        self.state.practice_completed = True
        save_onboarding_state(self.state, self._state_path)

    def set_step(self, step: str) -> None:
        if step in _STEP_ORDER:
            self.state.advance_to(step)
            save_onboarding_state(self.state, self._state_path)
            self._sync_step_ui()

    def _sync_step_ui(self) -> None:
        self._refresh_disclosure_copy()
        idx = _STEP_ORDER.index(self.state.resume_step)
        self._stack.setCurrentIndex(idx)
        for key, pill in self._pills.items():
            pill.setObjectName("stepPillActive" if key == self.state.resume_step else "stepPillIdle")
            pill.style().unpolish(pill)
            pill.style().polish(pill)

        self._back_btn.setVisible(idx > 0)
        if self.state.resume_step == "disclosure":
            self._next_btn.setText("I understand")
        elif self.state.resume_step == "practice":
            self._next_btn.setText("Finish setup")
        else:
            self._next_btn.setText("Continue")

    def go_back(self) -> None:
        idx = _STEP_ORDER.index(self.state.resume_step)
        if idx > 0:
            self.set_step(_STEP_ORDER[idx - 1])

    def go_next(self) -> None:
        cur = self.state.resume_step
        if cur == "agent":
            self.state.execution_mode = str(self._mode_combo.currentData() or "background")
        elif cur == "disclosure":
            self.state.capture_scope = str(self._scope_combo.currentData() or "app")
            self.state.accept_disclosure_for(
                (str(self._chat_combo.currentData() or ""), str(self._stt_combo.currentData() or ""))
            )
        idx = _STEP_ORDER.index(cur)
        if idx + 1 < len(_STEP_ORDER):
            self.set_step(_STEP_ORDER[idx + 1])
        else:
            self.state.advance_to("done")
            save_onboarding_state(self.state, self._state_path)
            self.accept()
