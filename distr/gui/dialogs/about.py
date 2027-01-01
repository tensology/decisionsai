"""
About window for DecisionsAI.

Shows app description, changelog, and credits in a tabbed layout.
"""

from distr.core.paths import IMAGES_DIR
from PySide6 import QtWidgets, QtGui, QtCore
from PySide6.QtCore import Qt
import os
import subprocess
import sys
import threading
from datetime import datetime
from html import escape
from pathlib import Path
from distr.core.i18n import get_catalog, get_ui_language, translate
from distr.gui.i18n_qt import apply_qt_layout_direction

# The Decisions chime belongs to the About window: it plays whenever the window
# opens and never overlaps, however many times it is opened and closed.
_ABOUT_AUDIO_PROCESS = None
_ABOUT_AUDIO_LOCK = threading.Lock()


def _tts_safe_text(text: str) -> str:
    """Strip punctuation the voice mangles, for the read-about path.

    Ellipses, em/en dashes and stray dots get read aloud as "dot dot dot" or cause
    odd pauses, so they become plain commas before the text reaches TTS.
    """
    import re

    clean = str(text or "")
    clean = clean.replace("\u2026", ", ")            # … ellipsis
    clean = clean.replace("\u2014", ", ").replace("\u2013", ", ")  # — –
    clean = clean.replace("\u2019", "'").replace("\u2018", "'")
    clean = clean.replace("\u201c", '"').replace("\u201d", '"')
    clean = re.sub(r"\.{2,}", ", ", clean)          # .. or ...
    clean = re.sub(r"\s+-\s+", ", ", clean)          # spaced hyphen
    clean = re.sub(r"\s+", " ", clean)
    clean = re.sub(r"\s*,\s*", ", ", clean)
    clean = re.sub(r"(?:,\s*){2,}", ", ", clean)
    clean = re.sub(r"\s+([.,!?;:])", r"\1", clean)
    return clean.strip()


def _about_sound_path() -> str:
    # distr/gui/dialogs/about.py -> project root
    return str(Path(__file__).resolve().parents[3] / "assets" / "sounds" / "decisions.mp3")


def _stop_about_audio() -> None:
    global _ABOUT_AUDIO_PROCESS
    with _ABOUT_AUDIO_LOCK:
        process, _ABOUT_AUDIO_PROCESS = _ABOUT_AUDIO_PROCESS, None
    if process is not None and process.poll() is None:
        try:
            process.terminate()
        except Exception:
            pass
    try:
        from distr.core.about_audio import clear_about_audio

        clear_about_audio()
    except Exception:
        pass


def _play_about_audio() -> None:
    """Play the Decisions chime for this About open, restarting cleanly (no overlap)."""
    global _ABOUT_AUDIO_PROCESS
    try:
        path = _about_sound_path()
        if not os.path.isfile(path):
            return
        if sys.platform == "darwin":
            command = ["afplay", path]
        elif sys.platform.startswith("linux"):
            command = ["paplay", path]
        elif sys.platform == "win32":
            command = ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", path]
        else:
            return
        _stop_about_audio()
        with _ABOUT_AUDIO_LOCK:
            _ABOUT_AUDIO_PROCESS = subprocess.Popen(
                command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
        # Let the TTS pipeline know so it waits rather than talking over the chime.
        from distr.core.about_audio import mark_about_audio_started

        mark_about_audio_started()
    except Exception:
        pass

# Shared typography for About / Changelog / Credits tab bodies
_TAB_FONT_FAMILY = "Arial, sans-serif"
_TAB_FONT_SIZE_PX = 14
_TAB_LINE_HEIGHT = 1.5
_TAB_LINE_HEIGHT_PX = round(_TAB_FONT_SIZE_PX * _TAB_LINE_HEIGHT)
_TAB_PADDING_PX = 20
_TAB_TEXT_COLOR = "#ffffff"
_TAB_MUTED_COLOR = "#b7c6de"
_TAB_LINK_COLOR = "#5aa9ff"
_TAB_PANEL_BG = "#172542"  # DecisionsAI dropdown blue so active tab and content area stand out cleanly
_TAB_INACTIVE_BG = "#0c1526"
_TAB_BORDER_COLOR = "#2d4166"


def _tab_line_height_css() -> str:
    """Qt rich text applies line-height most reliably as pixels on block elements."""
    return f"{_TAB_LINE_HEIGHT_PX}px"


def _tab_body_stylesheet() -> str:
    return f"""
            QTextBrowser {{
                background-color: {_TAB_PANEL_BG};
                color: {_TAB_TEXT_COLOR};
                border: none;
                padding: 14px 6px 14px 18px;
                font-size: {_TAB_FONT_SIZE_PX}px;
                line-height: {_tab_line_height_css()};
                font-family: {_TAB_FONT_FAMILY};
            }}
            QTextBrowser QScrollBar:vertical {{
                background: {_TAB_PANEL_BG};
                width: 10px;
                margin: 4px 2px 4px 2px;
                border: none;
            }}
            QTextBrowser QScrollBar::handle:vertical {{
                background: #2f466e;
                min-height: 28px;
                border-radius: 5px;
            }}
            QTextBrowser QScrollBar::handle:vertical:hover {{
                background: #426196;
            }}
            QTextBrowser QScrollBar::add-line:vertical,
            QTextBrowser QScrollBar::sub-line:vertical {{
                height: 0px;
                border: none;
                background: none;
            }}
            QTextBrowser QScrollBar::add-page:vertical,
            QTextBrowser QScrollBar::sub-page:vertical {{
                background: none;
            }}
            QTextBrowser a {{
                color: {_TAB_LINK_COLOR};
                text-decoration: underline;
            }}
            QTextBrowser a:visited {{
                color: {_TAB_LINK_COLOR};
            }}
        """


def _html_paragraph(inner_html: str, *, margin: str = "10px 0", muted: bool = False) -> str:
    color = _TAB_MUTED_COLOR if muted else _TAB_TEXT_COLOR
    return (
        f'<p style="margin: {margin}; font-size: {_TAB_FONT_SIZE_PX}px; '
        f'line-height: {_tab_line_height_css()}; font-weight: 400; font-family: {_TAB_FONT_FAMILY}; '
        f'color: {color};">{inner_html}</p>'
    )


def _tr(text: str) -> str:
    """Translate an About-dialog string into the active UI language (falls back to English)."""
    return get_catalog()["phrases"].get(text, text)


def _html_section_title(text: str) -> str:
    return (
        f'<p style="margin: 16px 0 8px 0; font-size: {_TAB_FONT_SIZE_PX}px; '
        f'line-height: {_tab_line_height_css()}; font-weight: 600; font-family: {_TAB_FONT_FAMILY}; '
        f'color: #cccccc;">{text}</p>'
    )


def _html_link(url: str, label: str) -> str:
    return f'<a href="{url}" style="color:{_TAB_LINK_COLOR}; text-decoration: underline;">{label}</a>'


def _wrap_tab_html(inner_html: str, direction: str = "ltr") -> str:
    return (
        f'<div dir="{direction}" style="color: {_TAB_TEXT_COLOR}; font-family: {_TAB_FONT_FAMILY}; '
        f'font-size: {_TAB_FONT_SIZE_PX}px; line-height: {_tab_line_height_css()};">{inner_html}</div>'
    )


def _configure_tab_browser(browser: QtWidgets.QTextBrowser) -> None:
    """Apply shared tab typography to a QTextBrowser instance."""
    browser.setStyleSheet(_tab_body_stylesheet())
    browser.document().setDocumentMargin(2)
    browser.document().setDefaultStyleSheet(
        f"body, div, p, li {{ font-family: {_TAB_FONT_FAMILY}; font-size: {_TAB_FONT_SIZE_PX}px; "
        f"line-height: {_tab_line_height_css()}; color: {_TAB_TEXT_COLOR}; }}"
        f"a {{ color: {_TAB_LINK_COLOR}; text-decoration: underline; }}"
    )


def _embed_browser_with_back(tab_layout: QtWidgets.QVBoxLayout, browser: QtWidgets.QTextBrowser) -> None:
    """Place a QTextBrowser in a tab with an in-content Back control when history exists."""
    browser.setOpenExternalLinks(True)
    browser.setOpenLinks(True)

    nav = QtWidgets.QWidget()
    nav.setStyleSheet(f"background-color: {_TAB_PANEL_BG};")
    nav.setVisible(False)
    nav_layout = QtWidgets.QHBoxLayout(nav)
    nav_layout.setContentsMargins(12, 8, 12, 0)
    nav_layout.setSpacing(8)

    back_button = QtWidgets.QPushButton("Back")
    back_button.setFixedWidth(72)
    back_button.setStyleSheet("""
        QPushButton {
            background-color: #2a3a4c;
            color: #ffffff;
            border: 1px solid #3a4a5c;
            border-radius: 4px;
            padding: 4px 12px;
            font-size: 13px;
        }
        QPushButton:disabled {
            color: #667788;
            border-color: #2a3a4c;
        }
        QPushButton:hover:enabled {
            background-color: #3a4a5c;
        }
    """)
    back_button.clicked.connect(browser.backward)
    browser.backwardAvailable.connect(nav.setVisible)
    browser.backwardAvailable.connect(back_button.setEnabled)

    nav_layout.addWidget(back_button)
    nav_layout.addStretch()
    tab_layout.addWidget(nav)
    tab_layout.addWidget(browser)


# ===========================================
# 1. Main Window
# ===========================================
class AboutWindow(QtWidgets.QMainWindow):
    """
    Main about window implementation displaying application information.
    
    Provides a comprehensive view of the application's description,
    credits, and additional information in a styled window.
    """

    locale_changed = QtCore.Signal(str)

    def __init__(self, parent=None):
        """
        Initialize the about window with all components.
        
        Args:
            parent (QWidget, optional): Parent widget
        """
        super().__init__(parent)
        self._suppress_next_audio = False
        self._setup_window()
        self._create_layout()
        self._setup_content()
        self.locale_changed.connect(self._refresh_locale)
        self._refresh_locale(get_ui_language())
        self.center_on_screen()

    def suppress_next_audio(self) -> None:
        """Skip the chime on the very next showEvent (used right after the startup splash video)."""
        self._suppress_next_audio = True

    def bring_to_front(self) -> None:
        """Raise and focus the About window (including macOS foreground activation after splash exit)."""
        self.raise_()
        self.activateWindow()
        if sys.platform == "darwin":
            try:
                from PySide6.QtGui import QGuiApplication

                if QGuiApplication.platformName() == "cocoa":
                    import objc
                    from AppKit import NSApplication

                    NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
                    ns_view = objc.objc_object(c_void_p=int(self.winId()))
                    if ns_view is not None and hasattr(ns_view, "window"):
                        ns_win = ns_view.window()
                        if ns_win is not None:
                            ns_win.makeKeyAndOrderFront_(None)
            except Exception:
                pass

    def _setup_window(self):
        """Configure main window properties and styling."""
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_DeleteOnClose, False)
        self.setWindowTitle(_tr("About DecisionsAI"))
        self.setMinimumSize(1000, 650)
        self.resize(1160, 650)
        self.setStyleSheet("""
            QMainWindow, QWidget {
                background-color: #0f1a2c;
                color: #ffffff;
                font-family: Arial, sans-serif;
            }
        """)

    def _create_layout(self):
        """Create and configure the main layout structure."""
        central_widget = QtWidgets.QWidget()
        self.setCentralWidget(central_widget)

        self.main_layout = QtWidgets.QVBoxLayout(central_widget)
        self.main_layout.setContentsMargins(0, 0, 0, 0)
        self.main_layout.setSpacing(0)

        self.content_widget = QtWidgets.QWidget()
        self.content_widget.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Expanding)
        self.content_layout = QtWidgets.QHBoxLayout(self.content_widget)
        self.content_layout.setContentsMargins(0, 0, 0, 0)

    def _setup_content(self):
        """Set up the main content area with text and image."""
        self._setup_text_content()
        self._setup_image_content()
        self.main_layout.addWidget(self.content_widget)

    def _setup_text_content(self):
        """Configure and populate the text content area."""
        text_widget = QtWidgets.QWidget()
        text_widget.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Expanding)
        text_layout = QtWidgets.QVBoxLayout(text_widget)
        text_layout.setContentsMargins(42, 34, 12, 30)
        text_layout.setSpacing(14)

        # Add title with orange "AI"
        title_label = QtWidgets.QLabel("Decisions<span style='color: #ff8800;'>AI</span>")
        title_label.setStyleSheet("font-size: 48px; font-weight: 700; letter-spacing: -1px;")
        title_label.setTextFormat(QtCore.Qt.TextFormat.RichText)
        text_layout.addWidget(title_label)

        # Add modest spacing before tabbed widget
        text_layout.addSpacing(10)

        # Add tabbed widget for descriptions and credits
        self._add_tabbed_content(text_layout)

        self.content_layout.addWidget(text_widget, 2)

    def _add_tabbed_content(self, layout):
        """
        Add tabbed widget containing descriptions and credits.
        
        Args:
            layout (QVBoxLayout): Layout to add tabbed widget to
        """
        # Go up 4 levels: about.py -> dialogs -> gui -> distr -> project root
        project_root = Path(__file__).resolve().parents[3]

        # Create tabbed widget
        tab_widget = QtWidgets.QTabWidget()
        tab_widget.setStyleSheet(f"""
            QTabWidget::pane {{
                border: 1px solid {_TAB_BORDER_COLOR};
                background-color: {_TAB_PANEL_BG};
                border-top-right-radius: 6px;
                border-bottom-left-radius: 6px;
                border-bottom-right-radius: 6px;
                border-top-left-radius: 0px;
                padding: 0px;
                margin: 0px;
                top: -1px;
            }}
            QTabBar {{
                margin-left: 0px;
                padding-left: 0px;
                alignment: left;
                background: transparent;
            }}
            QTabWidget::tab-bar {{
                alignment: left;
            }}
            QTabBar::tab {{
                background-color: {_TAB_INACTIVE_BG};
                color: #9eb0cc;
                padding: 9px 22px;
                border: 1px solid #1f304d;
                border-bottom: 1px solid {_TAB_BORDER_COLOR};
                border-top-left-radius: 6px;
                border-top-right-radius: 6px;
                margin-right: 4px;
                font-size: 14px;
                font-weight: 500;
            }}
            QTabBar::tab:selected {{
                background-color: {_TAB_PANEL_BG};
                color: #ffffff;
                font-weight: 600;
                border-top: 2px solid #ff8800;
                border-left: 1px solid {_TAB_BORDER_COLOR};
                border-right: 1px solid {_TAB_BORDER_COLOR};
                border-bottom: 1px solid {_TAB_PANEL_BG};
                margin-bottom: -1px;
            }}
            QTabBar::tab:!selected:hover {{
                background-color: #132038;
                color: #e6eefc;
            }}
        """)
        
        # Force tabs to align left by setting tab bar properties
        tab_bar = tab_widget.tabBar()
        tab_bar.setExpanding(False)
        tab_bar.setUsesScrollButtons(False)
        tab_bar.setDrawBase(False)
        
        # Set tab bar to left-align by using document mode and ensuring it doesn't stretch
        tab_widget.setDocumentMode(False)
        
        # Create About tab (FIRST) - simple QTextBrowser with its own scrolling
        about_tab = QtWidgets.QWidget()
        about_tab.setStyleSheet(f"background-color: {_TAB_PANEL_BG};")
        about_tab.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Expanding)
        about_layout = QtWidgets.QVBoxLayout(about_tab)
        about_layout.setContentsMargins(0, 0, 0, 0)
        about_layout.setSpacing(0)

        about_content = QtWidgets.QTextBrowser()
        about_content.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Expanding)
        _configure_tab_browser(about_content)

        about_paragraphs_text = [
            "DecisionsAI is a free, open-source, local-first command center for your AI tools, coding agents, and desktop work. You can drive it by voice at your desk or live from your phone.",
            "Most people using AI today juggle half a dozen windows and subscriptions. Others burn their weekends trying to build a homemade Jarvis in their garage. DecisionsAI puts the whole stack under one roof with zero vendor lock-in.",
            "Keep the coding tools you already like. Run fast local models by default, and call frontier models only when a job earns it. Turn ideas into plans, tickets, boards, diff reviews, and shared memory in one workspace.",
            "At your desk, hold Option and Command to talk to the floating Oracle, or Control and Command to dictate into any app. Turn on Basejump Live for a real-time screen co-pilot.",
            "Away from your desk, link Telegram to view your live screen and approve coding runs from your phone. Everything stays local-first, safe by default, and customizable down to the skins and voices.",
        ]
        _embed_browser_with_back(about_layout, about_content)

        # Read about — centred under the copy; the agent speaks it aloud.
        read_row = QtWidgets.QHBoxLayout()
        read_row.setContentsMargins(12, 8, 12, 12)
        read_button = QtWidgets.QPushButton(_tr("Read about"))
        read_button.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        read_button.setStyleSheet(
            "QPushButton { background-color: #ff8800; color: #101820; border: none;"
            " border-radius: 6px; padding: 8px 22px; font-size: 14px; font-weight: 600; }"
            "QPushButton:hover { background-color: #ffa733; }"
            "QPushButton:pressed { background-color: #e07800; }"
        )
        self._read_button = read_button
        read_button.clicked.connect(self._on_read_about_clicked)
        # Re-enable once playback stops or finishes.
        try:
            from distr.core.signals import signal_manager

            signal_manager.player_stop.connect(self._enable_read_button)
            signal_manager.hide_player_window.connect(self._enable_read_button)
            signal_manager.interrupt_tts.connect(self._enable_read_button)
            # Direct read-alouds never touch the player window, so without this the
            # button stayed on "Reading…" after the copy had finished.
            signal_manager.read_aloud_finished.connect(self._enable_read_button)
        except Exception:
            pass
        read_row.addStretch()
        read_row.addWidget(read_button)
        read_row.addStretch()
        about_layout.addLayout(read_row)

        tab_widget.addTab(about_tab, _tr("About"))
        
        # Create Changelog tab - simple QTextBrowser with its own scrolling
        changelog_tab = QtWidgets.QWidget()
        changelog_tab.setStyleSheet(f"background-color: {_TAB_PANEL_BG};")
        changelog_tab.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Expanding)
        changelog_layout = QtWidgets.QVBoxLayout(changelog_tab)
        changelog_layout.setContentsMargins(0, 0, 0, 0)
        changelog_layout.setSpacing(0)
        
        # Use QTextBrowser directly - it handles scrolling itself
        changelog_content = QtWidgets.QTextBrowser()
        changelog_content.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Expanding)
        _configure_tab_browser(changelog_content)
        
        
        _embed_browser_with_back(changelog_layout, changelog_content)
        tab_widget.addTab(changelog_tab, _tr("Changelog"))
        
        # Create Credits tab - simple QTextBrowser like changelog
        credits_tab = QtWidgets.QWidget()
        credits_tab.setStyleSheet(f"background-color: {_TAB_PANEL_BG};")
        credits_tab.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Expanding)
        credits_layout = QtWidgets.QVBoxLayout(credits_tab)
        credits_layout.setContentsMargins(0, 0, 0, 0)
        credits_layout.setSpacing(0)
        
        # Use QTextBrowser directly - it handles scrolling itself
        credits_content = QtWidgets.QTextBrowser()
        credits_content.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Expanding)
        _configure_tab_browser(credits_content)
        
        credits_sections = {
            "The engine room": [
                ("Pipecat - real-time voice framework", "https://pipecat.ai/"),
                ("FastAPI - the relay and API surface", "https://fastapi.tiangolo.com/"),
                ("PySide6 (Qt for Python, LGPL-3.0) - this very window and desktop overlays", "https://doc.qt.io/qtforpython-6/"),
                ("Pydantic - validation that holds", "https://docs.pydantic.dev/"),
                ("Playwright - browser automation", "https://playwright.dev/"),
                ("PyAutoGUI - desktop actions", "https://pyautogui.readthedocs.io/"),
                ("Go & Apple Vision - fast native screen targeting for Basejump Live", "https://go.dev/"),
                ("FFmpeg - video stitching, audio mixing, and Cutroom export", "https://ffmpeg.org/"),
                ("Mermaid.js - live architecture and flow diagrams", "https://mermaid.js.org/"),
            ],
            "Ears and mouths": [
                ("ONNX Runtime & Parakeet - fast local speech recognition", "https://onnxruntime.ai/"),
                ("Whisper.cpp - local speech to text", "https://github.com/ggml-org/whisper.cpp"),
                ("AssemblyAI - cloud transcription", "https://www.assemblyai.com/"),
                ("Vosk - offline speech recognition", "https://alphacephei.com/vosk/"),
                ("Kokoro - local text to speech", "https://github.com/thewh1teagle/kokoro-onnx/"),
                ("ElevenLabs - cloud voices", "https://elevenlabs.io/"),
                ("Coqui TTS - voice cloning", "https://github.com/coqui-ai/TTS"),
                ("FishAudio - expressive voices", "https://fish.audio/"),
            ],
            "Brains & media": [
                ("Google Gemini - Gemini Live real-time screen & voice", "https://ai.google.dev/"),
                ("OpenAI - GPT models", "https://openai.com/"),
                ("Anthropic - Claude", "https://www.anthropic.com/"),
                ("OpenRouter - one key, many models", "https://openrouter.ai/"),
                ("Ollama - run a model at home", "https://ollama.com/"),
                ("Kie.ai & Kling AI - image and video generation", "https://kie.ai/"),
            ],
            "Pipes and plumbing": [
                ("Baileys - WhatsApp Web bridge", "https://github.com/WhiskeySockets/Baileys"),
                ("Telegram Bot API - mobile remote control", "https://core.telegram.org/bots/api"),
                ("Masko - AI design tools", "http://masko.ai/"),
            ],
        }

        animation_credits = {
            "Paarth Desai (iesight)": "https://dribbble.com/iesight/about",
            "KlausHuang": "https://dribbble.com/KlausHuang/about",
            "lavon": "https://dribbble.com/lavon89",
            "DIMUZI": "https://dribbble.com/DIMUZI/about",
            "Hicy Won": "https://www.behance.net/Hicy",
            "Krystalgy": "https://dribbble.com/Krystalgy/about",
        }

        _embed_browser_with_back(credits_layout, credits_content)
        tab_widget.addTab(credits_tab, _tr("Credits"))

        def render_tabs(lang, direction, tr):
            for index, title in enumerate(("About", "Changelog", "Credits")):
                tab_widget.setTabText(index, tr(title))
            tab_widget.setTabText(2, translate("ui.about_credits", lang))
            paragraphs = [tr(paragraph) for paragraph in about_paragraphs_text]
            self._about_text = " ".join(paragraphs)
            about_content.setHtml(_wrap_tab_html(
                "".join(_html_paragraph(escape(paragraph)) for paragraph in paragraphs), direction
            ))
            about_content.verticalScrollBar().setValue(0)

            localized = project_root / "distr" / "core" / "locales" / lang / "CHANGELOG.md"
            changelog_path = localized if localized.is_file() else project_root / "CHANGELOG.md"
            try:
                import re

                text = changelog_path.read_text(encoding="utf-8")
                sections = re.split(r'(?m)^(?=## )', text)
                text = "".join(sections[:8]).rstrip()
                text += f"\n\n[{tr('Full changelog')}](https://decisions.tensology.com/changelog?lang={lang})"
                changelog_content.setHtml(self._markdown_to_html(text, direction=direction))
            except FileNotFoundError:
                changelog_content.setPlainText(tr("Changelog file not found."))
            except OSError as error:
                changelog_content.setPlainText(f"{tr('Error loading changelog:')} {error}")

            credits = [_html_paragraph(escape(tr(
                "The whole thing stands on other people's work. Go and look at it, buy their "
                "stuff, and tell them the South Africans sent you."
            )), muted=True)]
            for section, entries in credits_sections.items():
                credits.append(_html_section_title(escape(tr(section))))
                for title, url in entries:
                    credits.append(_html_paragraph(_html_link(url, escape(tr(title))), margin="4px 0 4px 16px"))
            credits.append(_html_section_title(escape(tr("Oracle globe animation"))))
            for title, url in animation_credits.items():
                credits.append(_html_paragraph(_html_link(url, escape(title)), margin="4px 0 4px 16px"))
            credits_content.setHtml(_wrap_tab_html("".join(credits), direction))

        self._render_localized_tabs = render_tabs
        
        # Force tabs to left-align after all tabs are added
        tab_bar_layout = tab_bar.layout()
        if tab_bar_layout:
            tab_bar_layout.setAlignment(Qt.AlignmentFlag.AlignLeft)
        
        # Set size policy to allow horizontal expansion (100% width)
        size_policy = QtWidgets.QSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Expanding)
        tab_widget.setSizePolicy(size_policy)
        
        # Set minimum height for the tab container so it fills down to ~30px bottom margin
        tab_widget.setMinimumHeight(495)
        
        # Add tab widget directly to layout - it will expand to 100% width
        # The tab bar alignment is already set to left via CSS and tab_bar properties
        layout.addWidget(tab_widget)

    @QtCore.Slot(str)
    def _refresh_locale(self, lang: str) -> None:
        phrases = get_catalog(lang)["phrases"]

        def tr(text: str) -> str:
            return phrases.get(text, text)

        direction = apply_qt_layout_direction(self, lang)
        self._locale = lang
        self.setWindowTitle(tr("About DecisionsAI"))
        self._render_localized_tabs(lang, direction, tr)
        read_text_id = "ui.about_read" if self._read_button.isEnabled() else "ui.about_reading"
        self._read_button.setText(translate(read_text_id, lang))
        self._built_by_label.setText(tr("Built by tensology.com · decisions.tensology.com"))
        self._developer_label.setText(tr("Lead Developer: paulhoft.com"))
        self._version_label.setText(translate("ui.about_version", lang,
                                              version=self._version, year=self._version_year))

    def _markdown_to_html(self, markdown_text, *, direction="ltr"):
        """
        Convert markdown text to HTML for display in QTextEdit.
        
        Args:
            markdown_text (str): Markdown formatted text
            
        Returns:
            str: HTML formatted text
        """
        import re

        body = (
            f"color: {_TAB_TEXT_COLOR}; font-family: {_TAB_FONT_FAMILY}; "
            f"font-size: {_TAB_FONT_SIZE_PX}px; line-height: {_tab_line_height_css()};"
        )
        link = f"color: {_TAB_LINK_COLOR}; text-decoration: underline;"
        h1 = (
            f"color: {_TAB_LINK_COLOR}; font-size: {_TAB_FONT_SIZE_PX}px; "
            f"margin: 16px 0 8px 0; font-weight: 600; line-height: {_tab_line_height_css()};"
        )
        h2 = (
            f"color: #ff8800; font-size: {_TAB_FONT_SIZE_PX + 2}px; "
            f"margin: 22px 0 8px 0; font-weight: 700; line-height: {_tab_line_height_css()};"
        )
        h3 = (
            f"color: #6ab4ff; font-size: {_TAB_FONT_SIZE_PX}px; "
            f"margin: 12px 0 4px 0; font-weight: 600; line-height: {_tab_line_height_css()};"
        )
        h4 = (
            f"color: #6ab4ff; font-size: {_TAB_FONT_SIZE_PX}px; "
            f"margin: 10px 0 4px 0; font-weight: 600; line-height: {_tab_line_height_css()};"
        )
        li = f"margin: 4px 0; color: {_TAB_TEXT_COLOR}; line-height: {_tab_line_height_css()};"
        li_nested = f"margin: 2px 0; margin-left: 16px; color: #e0e0e0; line-height: {_tab_line_height_css()};"
        block_tag = re.compile(r"^</?(?:h[1-4]|ul|li|hr)\b", re.IGNORECASE)

        # Replace emojis with text equivalents (do this FIRST, before any other processing)
        html = markdown_text
        
        # Define emoji replacements - order matters for compound emojis
        emoji_replacements = [
            ('🎤', '[Voice]'),
            ('🤖', '[AI]'),
            ('🖱️', '[Mouse]'),
            ('🎨', '[Visual]'),
            ('📁', '[Files]'),
            ('🎬', '[Actions]'),
            ('💬', '[Chat]'),
            ('🔍', '[Search]'),
            ('🌐', '[Web]'),
            ('🎵', '[Media]'),
            ('⚙️', '[Settings]'),
            ('✅', '[OK]'),
            ('⚠️', '[Warning]'),
        ]
        
        # Replace each emoji
        for emoji, replacement in emoji_replacements:
            html = html.replace(emoji, replacement)
        
        # Convert horizontal rules
        html = re.sub(r'^---+$', r'<hr style="border: none; border-top: 1px solid #2a3a4c; margin: 20px 0;">', html, flags=re.MULTILINE)
        
        # Convert headers (must be done before other conversions)
        html = re.sub(rf'^# (.+)$', rf'<h1 style="{h1}">\1</h1>', html, flags=re.MULTILINE)
        html = re.sub(rf'^## (.+)$', rf'<h2 style="{h2}">\1</h2>', html, flags=re.MULTILINE)
        html = re.sub(rf'^### (.+)$', rf'<h3 style="{h3}">\1</h3>', html, flags=re.MULTILINE)
        html = re.sub(rf'^#### (.+)$', rf'<h4 style="{h4}">\1</h4>', html, flags=re.MULTILINE)

        # Convert links first (before bold/italic)
        html = re.sub(rf'\[([^\]]+)\]\(([^\)]+)\)', rf'<a href="\2" style="{link}">\1</a>', html)
        
        # Convert bold (after links to avoid conflicts)
        html = re.sub(r'\*\*(.+?)\*\*', r'<strong style="color: #ffffff; font-weight: bold;">\1</strong>', html)
        html = re.sub(r'__(.+?)__', r'<strong style="color: #ffffff; font-weight: bold;">\1</strong>', html)
        
        # Convert italic (after bold)
        html = re.sub(r'(?<!\*)\*([^*]+?)\*(?!\*)', r'<em style="color: #cccccc; font-style: italic;">\1</em>', html)
        html = re.sub(r'(?<!_)_([^_]+?)_(?!_)', r'<em style="color: #cccccc; font-style: italic;">\1</em>', html)
        
        # Convert inline code
        html = re.sub(r'`([^`]+?)`', r'<code style="background-color: #0f1a2c; color: #4a9eff; padding: 2px 4px; border-radius: 3px; font-family: monospace;">\1</code>', html)
        
        # Convert list items
        lines = html.split('\n')
        result = []
        in_list = False
        for line in lines:
            stripped = line.strip()
            if stripped.startswith('<li'):
                if not in_list:
                    result.append('<ul style="margin: 10px 0; padding-left: 25px;">')
                    in_list = True
                result.append(line)
            elif stripped.startswith('- ') and not stripped.startswith('- <'):
                # Handle markdown list items that weren't converted
                if not in_list:
                    result.append('<ul style="margin: 10px 0; padding-left: 25px;">')
                    in_list = True
                list_text = stripped[2:].strip()
                result.append(f'<li style="{li}">{list_text}</li>')
            else:
                if in_list:
                    result.append('</ul>')
                    in_list = False
                result.append(line)
        if in_list:
            result.append('</ul>')
        html = '\n'.join(result)
        
        # Convert remaining markdown list items
        html = re.sub(rf'^- (.+)$', rf'<li style="{li}">\1</li>', html, flags=re.MULTILINE)
        html = re.sub(rf'^  - (.+)$', rf'<li style="{li_nested}">\1</li>', html, flags=re.MULTILINE)

        # Flatten lists: no bullet dots, flush-left under section headings.
        html = re.sub(r'<ul[^>]*>', '', html)
        html = html.replace('</ul>', '')
        html = re.sub(
            r'<li[^>]*>',
            '<div style="margin: 6px 0 6px 0; color: #e6e6e6;">',
            html,
        )
        html = html.replace('</li>', '</div>')

        # Wrap prose lines in paragraphs so Qt applies line-height consistently.
        lines = html.split('\n')
        result = []
        for line in lines:
            stripped = line.strip()
            if not stripped:
                continue
            if block_tag.match(stripped):
                result.append(stripped)
            else:
                result.append(_html_paragraph(stripped))
        html = '\n'.join(result)

        html = f'<body dir="{direction}" style="{body}">{html}</body>'

        return html

    def _setup_image_content(self):
        """Configure and add the image content."""
        # Create a container widget for the right side (image + footer)
        right_side_widget = QtWidgets.QWidget()
        right_side_layout = QtWidgets.QVBoxLayout(right_side_widget)
        right_side_layout.setContentsMargins(0, 28, 0, 30)
        right_side_layout.setSpacing(0)
        
        # Add image
        self.image_label = QtWidgets.QLabel()
        avatar_path = os.path.join(IMAGES_DIR, "avatar.webp")
        pixmap = QtGui.QPixmap(avatar_path)
        image_height = int(self.height() * 0.7)
        scaled_pixmap = pixmap.scaledToHeight(image_height, QtCore.Qt.TransformationMode.SmoothTransformation)
        self.image_label.setPixmap(scaled_pixmap)
        self.image_label.setAlignment(QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter)
        right_side_layout.addWidget(self.image_label)
        right_side_layout.addStretch()
        
        # Add footer pinned to the bottom edge so it aligns with the bottom of the left tab box
        footer_widget = self._create_footer_widget()
        right_side_layout.addWidget(footer_widget)

        # Add the right side container to the content layout
        self.content_layout.addWidget(right_side_widget, 1)

    def _get_version_from_changelog(self):
        """
        Extract version from CHANGELOG.md.
        
        Returns:
            str: Version string like "2.1.9", or "Unknown" if none is found.
        """
        try:
            project_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
            changelog_path = os.path.join(project_root, "CHANGELOG.md")
            if os.path.exists(changelog_path):
                with open(changelog_path, 'r', encoding='utf-8') as f:
                    for line in f:
                        import re
                        match = re.match(r'^##\s+\[(\d+\.\d+\.\d+)\]', line)
                        if match:
                            return match.group(1)
            return "Unknown"
        except Exception:
            return "Unknown"

    def _create_footer_widget(self):
        """Create and return the footer widget with credits."""
        footer_widget = QtWidgets.QWidget()
        footer_layout = QtWidgets.QVBoxLayout(footer_widget)
        footer_layout.setContentsMargins(50, 0, 50, 0)
        footer_layout.setSpacing(6)
        footer_layout.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom)
        
        # Add footer labels - right aligned
        self._version_year = datetime.now().year
        # Get version dynamically from CHANGELOG.md
        self._version = self._get_version_from_changelog()
        self._version_label = QtWidgets.QLabel()
        self._version_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        footer_layout.addWidget(self._version_label)
        
        # Built by line with multiple links
        built_by_widget = QtWidgets.QWidget()
        built_by_layout = QtWidgets.QHBoxLayout(built_by_widget)
        built_by_layout.setContentsMargins(0, 0, 0, 0)
        built_by_layout.setSpacing(4)
        built_by_layout.addStretch()  # Push content to the right
        
        built_by_label = QtWidgets.QLabel(_tr("Built by tensology.com · decisions.tensology.com"))
        self._built_by_label = built_by_label
        built_by_label.setStyleSheet("font-size: 12px; color: #cccccc; line-height: 1.2;")
        built_by_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        built_by_layout.addWidget(built_by_label)
        
        footer_layout.addWidget(built_by_widget)
        
        # Lead Developer line
        developer_widget = QtWidgets.QWidget()
        developer_layout = QtWidgets.QHBoxLayout(developer_widget)
        developer_layout.setContentsMargins(0, 0, 0, 0)
        developer_layout.setSpacing(4)
        developer_layout.addStretch()  # Push content to the right
        
        developer_label = QtWidgets.QLabel(_tr("Lead Developer: paulhoft.com"))
        self._developer_label = developer_label
        developer_label.setStyleSheet("font-size: 12px; color: #cccccc; line-height: 1.2;")
        developer_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        developer_layout.addWidget(developer_label)
        
        footer_layout.addWidget(developer_widget)

        footer_widget.setStyleSheet("""
            QWidget {
                background-color: transparent;
            }
            QLabel {
                font-size: 12px;
                color: #cccccc;
                font-weight: 400;
                line-height: 1.2;
            }
        """)
        
        return footer_widget

    def showEvent(self, event):
        """Play the Decisions chime when About opens, unless suppressed right after the splash video."""
        super().showEvent(event)
        if getattr(self, "_suppress_next_audio", False):
            self._suppress_next_audio = False
            return
        _play_about_audio()

    def _on_read_about_clicked(self) -> None:
        """Read the About copy, greying the button out until playback stops.

        Clicking again REPLACES the current read rather than queueing another one.
        The button re-enables on player_stop, which can fire before the queued
        sentences have drained, so a second click used to enqueue the whole copy
        again behind audio that was still playing and the player lost the order
        of the stream.
        """
        button = getattr(self, "_read_button", None)
        self._stop_current_read()
        if button is not None:
            button.setEnabled(False)
            button.setText(translate("ui.about_reading", getattr(self, "_locale", None)))
            # Reusable safety timer (restarted per click so an old click never cuts a new read short).
            timer = getattr(self, "_read_safety_timer", None)
            if timer is None and isinstance(self, QtCore.QObject):
                timer = QtCore.QTimer(self)
                timer.setSingleShot(True)
                timer.timeout.connect(self._enable_read_button)
                self._read_safety_timer = timer
            if timer is not None:
                timer.start(180_000)
        self._read_about_aloud(getattr(self, "_about_text", ""))

    @staticmethod
    def _stop_current_read() -> None:
        """Stop anything currently being spoken and clear queued read-alouds."""
        try:
            from distr.core.signals import signal_manager

            signal_manager.interrupt_tts.emit()
        except Exception:
            pass

    def _enable_read_button(self) -> None:
        timer = getattr(self, "_read_safety_timer", None)
        if timer is not None and timer.isActive():
            timer.stop()
        button = getattr(self, "_read_button", None)
        if button is not None:
            button.setEnabled(True)
            button.setText(translate("ui.about_read", getattr(self, "_locale", None)))

    def _read_about_aloud(self, text: str) -> None:
        """Have the agent speak the About copy through the normal TTS path."""
        message = _tts_safe_text(text)
        if not message:
            self._enable_read_button()
            return
        try:
            from distr.core.signals import signal_manager

            signal_manager.speak_text_directly.emit(message)
        except Exception:
            self._enable_read_button()

    def closeEvent(self, event):
        """
        Handle window close events.
        
        Args:
            event (QCloseEvent): The close event
        """
        event.ignore()
        self.hide()
        _stop_about_audio()

    def center_on_screen(self, oracle_window=None):
        """Center the window on the primary screen, or position on the same screen as oracle window if provided."""
        if oracle_window and oracle_window.isVisible():
            # Get the screen that contains the oracle window
            oracle_screen = QtWidgets.QApplication.screenAt(oracle_window.geometry().center())
            if oracle_screen:
                # Get the screen geometry
                screen_geometry = oracle_screen.geometry()
                
                # Calculate center position on the oracle's screen
                center_x = screen_geometry.center().x()
                center_y = screen_geometry.center().y()
                
                # Calculate window position (centered on the oracle's screen)
                x = center_x - (self.width() // 2)
                y = center_y - (self.height() // 2)
                
                # Ensure window stays within screen bounds
                x = max(screen_geometry.left(), min(x, screen_geometry.right() - self.width()))
                y = max(screen_geometry.top(), min(y, screen_geometry.bottom() - self.height()))
                
                # Move window
                self.move(x, y)
            else:
                # Fallback: position relative to oracle window
                oracle_pos = oracle_window.pos()
                oracle_size = oracle_window.size()
                
                # Calculate position: center the about window on the oracle ball
                x = oracle_pos.x() + (oracle_size.width() // 2) - (self.width() // 2)
                y = oracle_pos.y() + (oracle_size.height() // 2) - (self.height() // 2)
                
                # Move window
                self.move(x, y)
        else:
            # Default: center on primary screen
            primary_screen = QtWidgets.QApplication.primaryScreen()
            screen_geometry = primary_screen.geometry()
            
            # Calculate center position
            center_x = screen_geometry.center().x()
            center_y = screen_geometry.center().y()
            
            # Calculate window position
            x = center_x - (self.width() // 2)
            y = center_y - (self.height() // 2)
            
            # Move window
            self.move(x, y)
