"""Oracle global hotkeys, player positioning, drag handlers, and recording actions."""
from PySide6.QtCore import QTimer, QParallelAnimationGroup, QPropertyAnimation, QEasingCurve, Qt, QPoint, Property
from distr.core.utils import load_settings_from_db, save_settings_to_db, get_screens_hash
from distr.core.appearance_defaults import (
    DEFAULT_ORACLE_SIZE_PX,
    DEFAULT_PLAYER_LOCKED,
    DEFAULT_PLAYER_PROPORTION,
    DEFAULT_PLAYER_WIDTH_PX,
)
from distr.core.paths import AVATARS_DIR, ORACLE_DIR
from distr.core.db import get_session, ScreenPosition, Chat
from distr.core.signals import signal_manager
from distr.core.skin_config import EventResponse, MIN_SKIN_SIZE_SCALE, MAX_SKIN_SIZE_SCALE
from distr.core.skin_discovery import get_skin_by_name
from distr.core.skin_migration import migrate_selected_oracle
from distr.core.hotkeys import (
    CHORD_MODIFIERS,
    VALID_HOTKEY_KEYS,
    DEFAULTS as HOTKEY_DEFAULTS,
)
from distr.gui.oracle.animation_player import AnimationPlayer
from distr.gui.oracle.chat_bubble import ChatBubbleWidget
from distr.gui.oracle.event_dispatcher import EventHookDispatcher
from distr.gui.oracle.file_drop import FileDropMixin
from distr.gui.oracle.global_ptt_hotkey import GlobalPttHotkeyListener
from distr.gui.oracle.glow_engine import GlowEngine
from distr.gui.oracle.hidden_voice_indicator import HiddenVoiceIndicator
from distr.gui.oracle.menu import MenuTrayMixin, get_available_skins_for_menu
from distr.gui.oracle.lifecycle import LifecycleMixin
from distr.gui.oracle.render_strategy import create_renderer
from PySide6 import QtWidgets, QtGui, QtCore
import sys
from PySide6.QtWidgets import QApplication
import logging
import os
import platform
import time


logger = logging.getLogger(__name__)

_DICTATION_HOTKEY_REPRESS_DEBOUNCE_S = 0.25


class OracleHotkeyPositionMixin:
    def _invalidate_hotkey_action_combos_cache(self) -> None:
        self._hotkey_action_combos_cache = None

    def _get_hotkey_action_combos(self) -> dict[str, tuple[str, str]]:
        cached = getattr(self, "_hotkey_action_combos_cache", None)
        if cached is not None:
            return cached

        try:
            current_settings = load_settings_from_db()
        except Exception:
            current_settings = self.settings

        combos = {
            "skin_prev": (
                str(current_settings.get("skin_nav_hotkey_previous_modifier", HOTKEY_DEFAULTS["skin_nav_hotkey_previous_modifier"])).strip().lower(),
                str(current_settings.get("skin_nav_hotkey_previous_key", HOTKEY_DEFAULTS["skin_nav_hotkey_previous_key"])).strip().lower(),
            ),
            "skin_next": (
                str(current_settings.get("skin_nav_hotkey_next_modifier", HOTKEY_DEFAULTS["skin_nav_hotkey_next_modifier"])).strip().lower(),
                str(current_settings.get("skin_nav_hotkey_next_key", HOTKEY_DEFAULTS["skin_nav_hotkey_next_key"])).strip().lower(),
            ),
            "open_chat": (
                str(current_settings.get("web_hotkey_chat_modifier", HOTKEY_DEFAULTS["web_hotkey_chat_modifier"])).strip().lower(),
                str(current_settings.get("web_hotkey_chat_key", HOTKEY_DEFAULTS["web_hotkey_chat_key"])).strip().lower(),
            ),
            "open_projects": (
                str(current_settings.get("web_hotkey_projects_modifier", HOTKEY_DEFAULTS["web_hotkey_projects_modifier"])).strip().lower(),
                str(current_settings.get("web_hotkey_projects_key", HOTKEY_DEFAULTS["web_hotkey_projects_key"])).strip().lower(),
            ),
            "open_actions": (
                str(current_settings.get("web_hotkey_actions_modifier", HOTKEY_DEFAULTS["web_hotkey_actions_modifier"])).strip().lower(),
                str(current_settings.get("web_hotkey_actions_key", HOTKEY_DEFAULTS["web_hotkey_actions_key"])).strip().lower(),
            ),
            "open_snippets": (
                str(current_settings.get("web_hotkey_snippets_modifier", HOTKEY_DEFAULTS["web_hotkey_snippets_modifier"])).strip().lower(),
                str(current_settings.get("web_hotkey_snippets_key", HOTKEY_DEFAULTS["web_hotkey_snippets_key"])).strip().lower(),
            ),
            "open_workflows": (
                str(current_settings.get("web_hotkey_workflows_modifier", HOTKEY_DEFAULTS["web_hotkey_workflows_modifier"])).strip().lower(),
                str(current_settings.get("web_hotkey_workflows_key", HOTKEY_DEFAULTS["web_hotkey_workflows_key"])).strip().lower(),
            ),
            "open_automations": (
                str(current_settings.get("web_hotkey_automations_modifier", HOTKEY_DEFAULTS["web_hotkey_automations_modifier"])).strip().lower(),
                str(current_settings.get("web_hotkey_automations_key", HOTKEY_DEFAULTS["web_hotkey_automations_key"])).strip().lower(),
            ),
            "open_ticket_board": (
                str(current_settings.get("web_hotkey_ticket_board_modifier", HOTKEY_DEFAULTS["web_hotkey_ticket_board_modifier"])).strip().lower(),
                str(current_settings.get("web_hotkey_ticket_board_key", HOTKEY_DEFAULTS["web_hotkey_ticket_board_key"])).strip().lower(),
            ),
            "open_preferences": (
                str(current_settings.get("web_hotkey_preferences_modifier", HOTKEY_DEFAULTS["web_hotkey_preferences_modifier"])).strip().lower(),
                str(current_settings.get("web_hotkey_preferences_key", HOTKEY_DEFAULTS["web_hotkey_preferences_key"])).strip().lower(),
            ),
        }
        skin_select_modifier = str(current_settings.get("skin_select_hotkey_modifier", HOTKEY_DEFAULTS["skin_select_hotkey_modifier"])).strip().lower()
        for idx in range(1, 10):
            combos[f"skin_select_{idx}"] = (skin_select_modifier, str(idx))
        try:
            from distr.core.db import Snippet

            with get_session() as session:
                snippets = (
                    session.query(Snippet.id, Snippet.remote_hotkey)
                    .filter(Snippet.remote_hotkey.isnot(None))
                    .filter(Snippet.remote_hotkey != "")
                    .all()
                )
            for snippet_id, remote_hotkey in snippets:
                combo = self._snippet_remote_hotkey_to_global_combo(remote_hotkey)
                if combo:
                    combos[f"paste_snippet_{snippet_id}"] = combo
        except Exception as exc:
            logger.debug("[HOTKEY] Failed to load snippet hotkeys: %s", exc)
        self._hotkey_action_combos_cache = combos
        return combos

    @staticmethod
    def _snippet_remote_hotkey_to_global_combo(remote_hotkey: str | None) -> tuple[str, str] | None:
        from distr.core.hotkeys import parse_remote_hotkey

        combo = parse_remote_hotkey(remote_hotkey)
        if not combo:
            return None
        modifier, key = combo
        # Snippet storage uses short arrow names; the global listener emits *_arrow.
        key_aliases = {
            "left": "left_arrow",
            "right": "right_arrow",
            "up": "up_arrow",
            "down": "down_arrow",
            "esc": "escape",
        }
        return (modifier, key_aliases.get(str(key or "").strip().lower(), str(key or "").strip().lower()))

    def _get_skin_shortcut_order(self) -> list[str]:
        return [folder for folder, _ in get_available_skins_for_menu(AVATARS_DIR)]

    def _cycle_avatar_skin(self, delta: int):
        order = self._get_skin_shortcut_order()
        avatars = [name for name in order if name != "oracle"]
        if not avatars:
            return
        current = str(self._skin_folder or "").strip().lower()
        if current not in avatars:
            target = avatars[0]
        else:
            idx = avatars.index(current)
            target = avatars[(idx + delta) % len(avatars)]
        from distr.core.services.settings_service import update_oracle_skin
        update_oracle_skin(target)

    def _select_skin_by_shortcut_index(self, index: int):
        order = self._get_skin_shortcut_order()
        if index < 1 or index > len(order):
            return
        target = order[index - 1]
        from distr.core.services.settings_service import update_oracle_skin
        update_oracle_skin(target)

    def _on_global_hotkey_action(self, action_name: str):
        if action_name == "skin_prev":
            if self._skin_folder == "oracle":
                self.cycle_oracle_previous()
            else:
                self._cycle_avatar_skin(-1)
            return
        if action_name == "skin_next":
            if self._skin_folder == "oracle":
                self.cycle_oracle()
            else:
                self._cycle_avatar_skin(1)
            return
        if action_name.startswith("skin_select_"):
            try:
                index = int(action_name.rsplit("_", 1)[-1])
            except Exception:
                index = 0
            if index > 0:
                self._select_skin_by_shortcut_index(index)
            return
        if action_name == "open_chat":
            self._open_web_url("/agents/")
            return
        if action_name == "open_projects":
            self._open_web_url("/projects/")
            return
        if action_name == "open_actions":
            self._open_web_url("/actions/")
            return
        if action_name == "open_snippets":
            self._open_web_url("/skills/")
            return
        if action_name == "open_workflows":
            self._open_web_url("/workflows/")
            return
        if action_name == "open_automations":
            self._open_web_url("/development/automations/")
            return
        if action_name == "open_ticket_board":
            self._open_web_url("/tickets/")
            return
        if action_name == "open_preferences":
            self._open_web_url("/settings")
            return
        if action_name.startswith("paste_snippet_"):
            try:
                snippet_id = int(action_name.rsplit("_", 1)[-1])
            except Exception:
                logger.warning("[HOTKEY] Invalid snippet action name: %s", action_name)
                return
            self._paste_snippet_by_hotkey(snippet_id)

    def _paste_snippet_by_hotkey(self, snippet_id: int, *, restore_focus: bool = False) -> None:
        try:
            from distr.core.db import Snippet
            from distr.core.agent.tools.clipboard.clipboard_actions import set_clipboard_content
            from distr.core.actions.desktop import (
                activate_app,
                get_remembered_external_frontmost_app,
            )

            with get_session() as session:
                snippet = session.query(Snippet).filter(Snippet.id == snippet_id).first()
                text = (snippet.description or "") if snippet else ""
            if not text:
                logger.warning("[HOTKEY] Snippet %s is empty or missing; nothing to paste", snippet_id)
                return
            if not set_clipboard_content(text):
                logger.warning("[HOTKEY] Failed to write snippet %s to clipboard", snippet_id)
                return
            if restore_focus:
                target_app = get_remembered_external_frontmost_app()
                if target_app:
                    activate_app(target_app)
                    time.sleep(0.18)
            import pyautogui

            modifier = "command" if platform.system() == "Darwin" else "ctrl"
            time.sleep(0.08)
            pyautogui.hotkey(modifier, "v")
            logger.info(
                "[HOTKEY] Pasted snippet %s via %s",
                snippet_id,
                "tray menu" if restore_focus else "global hotkey",
            )
        except Exception as exc:
            logger.warning("[HOTKEY] Failed to paste snippet %s: %s", snippet_id, exc, exc_info=True)


    def on_move_event(self, event):
        super().moveEvent(event)
        # When oracle moves, position the player window directly (we know our position)
        if hasattr(self, 'player_window') and self.player_window:
            self.position_player_window()
    
    def position_player_window(self, animate=False):
        """Position the player window relative to this oracle window"""
        try:
            if not hasattr(self, 'player_window') or not self.player_window:
                return

            if not self.isVisible():
                return

            # CRITICAL: Always use total_size for dimensions - it's calculated from settings and always accurate
            # The window geometry might not be accurate on initial load
            # Defensive programming: check if total_size is properly initialized
            if not hasattr(self, 'total_size'):
                logger.debug("[Oracle] Cannot position player - total_size attribute missing")
                return

            # Check if total_size is a valid integer
            if not isinstance(self.total_size, int) or self.total_size <= 0:
                logger.debug(f"[Oracle] Cannot position player - total_size is invalid: {self.total_size} (type: {type(self.total_size)})")
                return

            # Ensure window is properly sized before positioning
            current_size = self.size()
            if current_size.width() != self.total_size or current_size.height() != self.total_size:
                logger.debug(f"[Oracle] Window size incorrect ({current_size.width()}x{current_size.height()}), setting to total_size: {self.total_size}")
                self.setFixedSize(self.total_size, self.total_size)

            oracle_width = self.total_size
            oracle_height = self.total_size

            # Use the rendered avatar width, including the skin's padding.
            try:
                from distr.gui.player import pill_scale_for_avatar

                if not hasattr(self, "_voice_player_prefs") or not self._voice_player_prefs:
                    try:
                        from distr.core.settings import load_settings_from_db

                        stored = load_settings_from_db()
                    except Exception:
                        stored = self.settings or {}
                    self._voice_player_prefs = {
                        "proportion": float(stored.get("voice_player_proportion") or DEFAULT_PLAYER_PROPORTION),
                        "px": int(stored.get("voice_player_px", DEFAULT_PLAYER_WIDTH_PX) or 0),
                        "locked": bool(stored.get("voice_player_locked", DEFAULT_PLAYER_LOCKED)),
                    }
                prefs = self._voice_player_prefs
                target_scale = pill_scale_for_avatar(
                    oracle_width,
                    prefs["proportion"],
                    prefs["locked"],
                    prefs["px"],
                )
            except Exception:
                target_scale = 1.0
            self.player_window.set_ui_scale(target_scale)

            # Get global position of Oracle content top-left - most accurate method
            # mapToGlobal(QPoint(0,0)) returns the screen coordinate of the client area top-left
            try:
                oracle_global_pos = self.mapToGlobal(QtCore.QPoint(0, 0))
                oracle_x = oracle_global_pos.x()
                oracle_y = oracle_global_pos.y()
            except Exception as e:
                logger.error(f"[Oracle] Error getting global position: {e}")
                # Fallback to pos()
                oracle_pos = self.pos()
                oracle_x = oracle_pos.x()
                oracle_y = oracle_pos.y()

            # Calculate center from position and total_size (always accurate)
            oracle_center_y = oracle_y + (oracle_height / 2.0)
            oracle_center = QtCore.QPoint(oracle_x + oracle_width // 2, int(oracle_center_y))

            logger.debug(f"[Oracle] Positioning player: oracle at ({oracle_x}, {oracle_y}), size {oracle_width}x{oracle_height}, center_y={oracle_center_y}")

            # Size comes from the pill itself, which scaled with the avatar.
            player_width = self.player_window.width()
            player_height = self.player_window.height()
            # Sits close to the avatar: 8 px at the reference size, scaling with
            # the pill rather than sitting a thumb's width away.
            gap = max(4, int(round(8 * (player_width / 300.0))))

            # Get the screen that contains the oracle window
            screen = QApplication.screenAt(oracle_center)
            if not screen:
                screen = QApplication.primaryScreen()

            screen_geo = screen.geometry()

            # Calculate player position: to the right of oracle, vertically centered
            oracle_right = oracle_x + oracle_width
            x = oracle_right + gap

            # Position player vertically centered on oracle
            y = int(oracle_center_y - (player_height / 2.0))

            # If it would go off screen, position to the left instead
            if x + player_width > screen_geo.right():
                x = oracle_x - player_width - gap

            # Ensure within screen bounds
            x = max(screen_geo.left(), min(x, screen_geo.right() - player_width))
            y = max(screen_geo.top(), min(y, screen_geo.bottom() - player_height))

            # Position and size the player window (while it's hidden)
            # using setGeometry is more robust than move() for initial placement
            if animate and self.player_window.isVisible():
                if hasattr(self, 'player_pos_anim'):
                    self.player_pos_anim.stop()

                self.player_pos_anim = QPropertyAnimation(self.player_window, b"pos")
                self.player_pos_anim.setDuration(200)
                self.player_pos_anim.setStartValue(self.player_window.pos())
                self.player_pos_anim.setEndValue(QtCore.QPoint(x, y))
                self.player_pos_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
                self.player_pos_anim.start()
            else:
                self.player_window.setGeometry(x, y, player_width, player_height)

            logger.debug(
                "[Oracle] Positioned player at (%s, %s) size %sx%s | oracle %sx%s at (%s, %s)",
                x, y, player_width, player_height, oracle_width, oracle_height, oracle_x, oracle_y,
            )

        except Exception as e:
            logger.error(f"[Oracle] Error in position_player_window: {e}")
            import traceback
            traceback.print_exc()
            # Continue silently - this is not a critical error

    def show_about_window(self):
        """Show the About window if EULA is accepted"""
        # Check if EULA is accepted
        if not self._check_eula_accepted():
            return
        
        # Position the about window relative to the oracle window
        self.about_window.center_on_screen(self)
        self.about_window.show()
        self.about_window.raise_()
        self.about_window.activateWindow()


    def show_settings_web(self, _retry_count=0, _max_retries=6):
        """Open the web-based settings page in the default browser"""
        try:
            from distr.gui.web.server import get_unified_server
            import webbrowser

            unified_server = get_unified_server()
            if unified_server and unified_server.is_ready():
                settings_url = unified_server.get_settings_url()
                webbrowser.open(settings_url)
                logger.info(f"Opened web settings at {settings_url}")
            else:
                if _retry_count < _max_retries:
                    if _retry_count == 0:
                        logger.info("Unified server not ready yet; retrying settings open...")
                    QTimer.singleShot(
                        500,
                        lambda: self.show_settings_web(_retry_count=_retry_count + 1, _max_retries=_max_retries),
                    )
                    return
                logger.warning("Unified server is not ready, cannot open web settings")
                from PySide6.QtWidgets import QMessageBox
                QMessageBox.warning(
                    self,
                    "Server Not Ready",
                    "The web server is still starting. Please try again in a moment.",
                    QMessageBox.StandardButton.Ok
                )
        except Exception as e:
            logger.error(f"Failed to open web settings: {e}", exc_info=True)

    def _open_web_url(self, path, _retry_count=0, _max_retries=6):
        """Open a path on the unified web server in the default browser."""
        try:
            from distr.gui.web.server import get_unified_server
            import webbrowser
            unified_server = get_unified_server()
            if unified_server and unified_server.is_ready():
                url = f"{unified_server.get_url()}{path}" if path.startswith("/") else f"{unified_server.get_url()}/{path}"
                webbrowser.open(url)
                logger.info("Opened unified web page: %s", path.split('#', 1)[0].split('?', 1)[0])
            else:
                if _retry_count < _max_retries:
                    if _retry_count == 0:
                        logger.info("Unified server not ready yet; retrying local page open")
                    QTimer.singleShot(
                        500,
                        lambda: self._open_web_url(path, _retry_count=_retry_count + 1, _max_retries=_max_retries),
                    )
                    return
                logger.warning("Unified server is not ready, cannot open web URL")
                from PySide6.QtWidgets import QMessageBox
                QMessageBox.warning(
                    self,
                    "Server Not Ready",
                    "The web server is still starting. Please try again in a moment.",
                    QMessageBox.StandardButton.Ok
                )
        except Exception as e:
            logger.error(f"Failed to open web URL: {e}", exc_info=True)

    def show_oracle(self):
        self.oracle_visible = True
        self.settings['oracle_visible'] = True
        save_settings_to_db({'oracle_visible': True})
        self._hidden_voice_indicator.set_oracle_hidden(False)
        logger.debug(f"Oracle shown. self.isVisible(): {self.isVisible()}, oracle_visible: {self.oracle_visible}")
        QTimer.singleShot(0, self.show)
        QTimer.singleShot(0, self.gif_label.show)
        QTimer.singleShot(50, self.raise_)
        if platform.system() == 'Darwin':
            QTimer.singleShot(100, self._ensure_macos_on_top)
        # Position player window after oracle is shown and settled
        QTimer.singleShot(500, self._position_player_after_show)

    def showEvent(self, event):
        """Keep cursor feedback mutually exclusive with the visible Oracle."""
        super().showEvent(event)
        self._suppress_hidden_voice_indicator()

    def _suppress_hidden_voice_indicator(self) -> None:
        """Hide cursor feedback whenever the Oracle is actually visible."""
        self._hidden_voice_indicator.set_oracle_hidden(False)
        self._hidden_voice_indicator.set_state(None)

    def _ensure_macos_on_top(self):
        """Use NSWindow API to force floating window level on macOS."""
        try:
            from AppKit import NSApp
            win_id = int(self.winId())
            for ns_window in NSApp.windows():
                if ns_window.windowNumber() == win_id:
                    # NSFloatingWindowLevel = 3 (CGWindowLevelForKey kCGFloatingWindowLevelKey)
                    ns_window.setLevel_(3)
                    break
        except Exception:
            # Fallback to Qt raise
            self.raise_()
    
    def _position_player_after_show(self):
        """Position player window after oracle has been shown and settled"""
        try:
            if self.isVisible() and hasattr(self, 'player_window') and self.player_window:
                # CRITICAL: Ensure window is properly sized before positioning
                # Force the window to use total_size if it's not already set
                if hasattr(self, 'total_size') and isinstance(self.total_size, int) and self.total_size > 0:
                    current_size = self.size()
                    if current_size.width() != self.total_size or current_size.height() != self.total_size:
                        logger.debug(f"[Oracle] Window size incorrect ({current_size.width()}x{current_size.height()}), setting to total_size: {self.total_size}")
                        self.setFixedSize(self.total_size, self.total_size)
                        QApplication.processEvents()
                else:
                    logger.debug(f"[Oracle] Cannot position player - total_size is invalid: {getattr(self, 'total_size', 'missing')}")
                    return

                # Force update to ensure geometry is accurate
                self.update()
                QApplication.processEvents()
                self.repaint()
                QApplication.processEvents()
                # Wait a bit more for geometry to settle
                QTimer.singleShot(100, lambda: self.position_player_window())
            QTimer.singleShot(10, self.update)
            QTimer.singleShot(20, self.update_menu)
        except Exception as e:
            logger.error(f"[Oracle] Error in _position_player_after_show: {e}")
            import traceback
            traceback.print_exc()

    def hide_oracle(self):
        self.oracle_visible = False
        self.settings['oracle_visible'] = False
        save_settings_to_db({'oracle_visible': False})
        logger.debug(f"Oracle hidden. self.isVisible(): {self.isVisible()}, oracle_visible: {self.oracle_visible}")
        if hasattr(self, '_chat_bubble'):
            self._chat_bubble.hide_bubble()
        if hasattr(self, 'player_window') and self.player_window:
            if hasattr(self.player_window, 'hide_window_immediate'):
                self.player_window.hide_window_immediate()
            else:
                self.player_window.hide()
        def _hide_and_sync_indicator():
            self.hide()
            self._hidden_voice_indicator.set_oracle_hidden(True)
            self._sync_hidden_voice_indicator()

        QTimer.singleShot(0, _hide_and_sync_indicator)
        QTimer.singleShot(10, self.update_menu)

    def set_hidden_tts_active(self, active: bool) -> None:
        """Track audible speech without reopening a hidden Oracle."""
        self._hidden_tts_active = active
        self._sync_hidden_voice_indicator()

    def _effective_glow_response(self, response):
        """Pick which glow to apply for the visible hook.

        The hands-free glow is a mode indicator, so a non-glowing hook
        (thinking, tts_response, talking) must not stop it — that caused the
        breathing animation to restart on every TTS start. A hook with its own
        glow (ptt_active, dictation, file_drop) still wins.
        """
        if response is not None and response.glow:
            return response
        if not bool(getattr(self, "is_hands_free", False)):
            return response
        get_response = getattr(self._event_dispatcher, "get_event_response", None)
        if callable(get_response):
            ambient = get_response("hands_free_listening")
            if ambient is not None and ambient.glow:
                return ambient
        return response

    def _apply_ambient_hands_free_glow(self) -> None:
        """Keep the continuous-mode indicator glowing whenever hands-free is on.

        The hands-free glow is a *mode* indicator, not a speech indicator. A
        hook whose response has glow disabled (thinking, tts_response, talking)
        must not switch it off. Only a hook that carries its own glow
        (ptt_active, dictation, file_drop_success, ...) may take over while it
        is visible; the continuous-mode glow resumes when it ends.
        """
        glow_engine = getattr(self, "_glow_engine", None)
        get_response = getattr(self._event_dispatcher, "get_event_response", None)
        if glow_engine is None or not callable(get_response):
            return
        if not bool(getattr(self, "is_hands_free", False)):
            return
        hands_free = get_response("hands_free_listening")
        if hands_free is None or not hands_free.glow:
            return
        visible = self._event_dispatcher.get_current_hook()
        if visible != "hands_free_listening":
            visible_response = get_response(visible)
            if visible_response is not None and visible_response.glow:
                # Another indicator (PTT, dictation, file drop) owns the glow now.
                return
        glow_engine.apply(hands_free)

    def _refresh_visible_glow(self) -> None:
        """Re-apply the visible hook's glow, or clear it when the hook has none.

        Called after a hands-free mode change so a glow left by the previous
        mode cannot stick when the newly visible hook has no glow of its own.
        """
        glow_engine = getattr(self, "_glow_engine", None)
        get_response = getattr(self._event_dispatcher, "get_event_response", None)
        if glow_engine is None or not callable(get_response):
            return
        current = self._event_dispatcher.get_current_hook()
        response = get_response(current)
        if response is not None and response.glow:
            glow_engine.apply(response)
            self._apply_ambient_hands_free_glow()
        else:
            glow_engine.stop()

    def _sync_hidden_voice_indicator(self, hook: str | None = None) -> None:
        """Show voice feedback beside the pointer only while the Oracle is hidden."""
        if self.oracle_visible or self.isVisible():
            self._suppress_hidden_voice_indicator()
            return

        current_hook = hook or self._event_dispatcher.get_current_hook()
        if (
            current_hook in {"dictation", "ticket_dictation"}
            and bool(getattr(self, "_dictation_hotkey_active", False))
        ):
            state = "dictating"
        elif current_hook == "hands_free_listening":
            state = "hands_free"
        elif current_hook == "ptt_active":
            state = "listening"
        elif bool(getattr(self, "_hidden_dictation_processing", False)):
            state = "loading"
        elif self._hidden_tts_active:
            state = "speaking"
        elif current_hook == "thinking":
            state = "thinking"
        else:
            state = "idle"
        self._hidden_voice_indicator.set_state(state)

    # Standard window size for settings/about dialogs
    STANDARD_WINDOW_WIDTH = 1000
    STANDARD_WINDOW_HEIGHT = 600
    

    def handle_new_chat(self):
        """Start a conversation and open it in Agents."""
        # Check if EULA is accepted
        if not self._check_eula_accepted():
            return
        
        # Send interruption signal to stop TTS/LLM before creating new chat
        # Use interrupt_tts instead of push_to_talk to avoid interfering with STT
        # This interrupts only TTS/LLM, not STT, so STT can continue after chat is created
        try:
            logger.info("Oracle: New chat requested - interrupting TTS/LLM before creating new chat")
            signal_manager.interrupt_tts.emit()
        except Exception as e:
            logger.error(f"Error emitting interrupt_tts signal: {e}")
        
        # Start the conversation in Agents.
        # Development threads are created only by Development actions.
        try:
            if self.chat_manager:
                new_chat_id = self.chat_manager.create_chat("New conversation", is_new=True)
                self._open_web_url(f"/agents/?id={int(new_chat_id)}")
                logger.info("Oracle: Created chat %s and opened Agents", new_chat_id)
            else:
                logger.warning("Oracle: Cannot create new chat - chat_manager not available")
        except Exception as e:
            logger.error(f"Oracle: Error creating new chat: {e}", exc_info=True)
    

    def show_chat_window(self, center_on_screen=False):
        """Open Agents in the browser."""
        if self._check_eula_accepted():
            self._open_web_url("/agents/")

    def _has_unsubmitted_new_chat(self):
        """Check if there's a new chat that hasn't been submitted yet (no messages)"""
        try:
            session = get_session()
            try:
                # Find any chat that is_new=True and has no content
                unsubmitted_chat = session.query(Chat).filter(
                    Chat.is_new == True,
                    Chat.parent_id.is_(None)
                ).first()
                
                if unsubmitted_chat:
                    # Check if it has any content (filter out hidden children)
                    visible_children = [c for c in (unsubmitted_chat.children or []) if not (hasattr(c, 'is_hidden') and c.is_hidden)] if unsubmitted_chat.children else []
                    has_content = bool(
                        (unsubmitted_chat.input and unsubmitted_chat.input.strip()) or
                        (unsubmitted_chat.response and unsubmitted_chat.response.strip()) or
                        len(visible_children) > 0
                    )
                    # Return True if it's new and has no content
                    return not has_content
                return False
            finally:
                session.close()
        except Exception as e:
            logger.error(f"Error checking for unsubmitted new chat: {e}")
            return False

    # Add this new method
    def closeEvent(self, event):
        if self.settings.get('restore_position'):
            self.save_current_position()
        event.accept()

    @Property(QtGui.QColor)
    def shadow_color(self):
        return self._shadow_color

    @shadow_color.setter
    def shadow_color(self, color):
        self._shadow_color = color
        self.update()




    


    def reset_color_animation(self):
        """Reset glow to off state immediately."""
        self.animation_group.stop()
        self._glow_engine.stop()
        self._shadow_color = QtGui.QColor(0, 0, 0, 0)
        self.update()


    
    def _trigger_drop_success_glow(self):
        """Trigger file drop success visual via skin system."""
        self._event_dispatcher.fire_hook("file_drop_success", trigger="oracle:file_drop_success")
        QTimer.singleShot(4000, self._finish_drop_success_glow)

    def _finish_drop_success_glow(self):
        """End temporary file-drop hook and clear any lingering drop glow."""
        was_drop_hook = self._event_dispatcher.get_current_hook() == "file_drop_success"
        self._event_dispatcher.revert_hook(
            "file_drop_success",
            trigger="oracle:file_drop_success_timer",
        )
        if was_drop_hook:
            return

        # fade/breathing styles loop forever; if another hook preempted file_drop_success
        # without turning glow off, the white drop ring would otherwise stick.
        current_hook = self._event_dispatcher.get_current_hook()
        response = self._event_dispatcher.get_event_response(current_hook)
        if response is None or not response.glow:
            self._glow_engine.stop()
            self._shadow_color = QtGui.QColor(0, 0, 0, 0)
            self.update()

    

    def check_screen_changes(self):
        """Handle screen configuration changes"""        
        new_hash = get_screens_hash()
        if new_hash != self.current_screens_hash:
            logger = logging.getLogger(__name__)
            logger.info("\n=== Screen Configuration Changed ===")
            logger.info(f"Old hash: {self.current_screens_hash}")
            logger.info(f"New hash: {new_hash}")
            
            # Update screen info cache immediately when hardware changes are detected
            try:
                app = QtWidgets.QApplication.instance()
                if app and hasattr(app, '_update_screen_info_cache'):
                    logger.info("Updating screen info cache due to hardware change")
                    app._update_screen_info_cache()
                else:
                    # Fallback: update cache directly
                    from distr.core.screen_utils import get_all_screens_info, update_screen_info_cache
                    screen_info_list = get_all_screens_info()
                    update_screen_info_cache(screen_info_list)
                    logger.debug(f"Updated screen info cache directly with {len(screen_info_list)} screen(s)")
            except Exception as e:
                logger.error(f"Error updating screen info cache: {e}", exc_info=True)
                        
            # Update hash after saving position
            self.current_screens_hash = new_hash
                
            with get_session() as session:
                position = session.query(ScreenPosition).filter_by(
                    screens_id=self.current_screens_hash,
                ).first()
                                        
                if position:
                    logger.info(f"Restoring oracle position: ({position.pos_x}, {position.pos_y})")
                    saved_x, saved_y = int(position.pos_x), int(position.pos_y)
                    from PySide6.QtCore import QTimer
                    QTimer.singleShot(0, lambda: self.move(saved_x, saved_y))
                    
                    # Update cache again after moving to ensure current screen is correct
                    try:
                        app = QtWidgets.QApplication.instance()
                        if app and hasattr(app, '_update_screen_info_cache'):
                            app._update_screen_info_cache()
                    except Exception as e:
                        logger.debug(f"Error updating cache after move: {e}")


        
    def reload_settings(self):
        self.settings = load_settings_from_db()


    def save_current_position(self):
        """Save the current window position"""
        # Don't save position during exit
        if hasattr(self, 'is_exiting') and self.is_exiting:
            return
            
        pos = self.pos()
        current_screen = QApplication.screenAt(pos + QPoint(self.total_size // 2, self.total_size // 2))
        
        if not current_screen:
            logger.debug("Could not determine current screen")
            return
        
        screens_id = get_screens_hash()
                
        with get_session() as session:
            # Only look for screens_id since it's the primary key
            position = session.query(ScreenPosition).filter_by(screens_id=screens_id).first()
            
            if position:
                # Update existing record
                position.screen_name = current_screen.name()
                position.pos_x = pos.x() 
                position.pos_y = pos.y() 
            else:
                # Create new record
                position = ScreenPosition(
                    screens_id=screens_id,
                    screen_name=current_screen.name(),
                    pos_x=pos.x(),
                    pos_y=pos.y()
                )
                session.add(position)
            
            try:
                session.commit()
                logger.debug(f"Saved position for {current_screen.name()} in configuration {screens_id}")
            except Exception as e:
                session.rollback()
                logger.error(f"Failed to save position: {e}")
                raise


    def restore_screen_position(self):
        """Restore the window position from saved settings"""
        logger.debug("\n=== Starting position restoration ===")
        screens_id = get_screens_hash()

        with get_session() as session:
            position = session.query(ScreenPosition).filter_by(screens_id=screens_id).first()

            if position:
                saved_x = int(position.pos_x)
                saved_y = int(position.pos_y)
                logger.debug(f"Found saved position for {position.screen_name}: ({saved_x}, {saved_y})")
                # Defer the move until after the window is fully shown so Qt doesn't
                # apply availableGeometry constraints that shift the position by the
                # menu bar height (~20-24px on macOS).
                from PySide6.QtCore import QTimer
                QTimer.singleShot(0, lambda: self.move(saved_x, saved_y))
            else:
                logger.debug("No saved position found")
                self.set_default_position()


    def set_default_position(self, screen=None):
        """Set the default position on the specified screen or primary screen"""
        if not screen:
            screen = QApplication.primaryScreen()
        
        screen_geo = screen.geometry()
        # Position at bottom left
        x = screen_geo.left() + 20
        y = screen_geo.bottom() - self.total_size - 20
        self.move(x, y)

    def mouseDoubleClickEvent(self, event):
        """Handle double click behavior based on hands-free mode"""
        if event.button() == Qt.MouseButton.LeftButton:
            if not self.is_hands_free:
                # When hands-free is OFF, double-click enables drag mode
                logging.info("[ORACLE] Double-click detected - resetting border color (non-hands-free)")
                # Reset border colors immediately on double-click
                self._apply_immediate_release_visual()
                self.dragging = True
                self.offset = event.position().toPoint()
            else:
                # When hands-free is ON, double-click opens chat window
                # Don't reset glow - keep the animation running
                logging.info("[ORACLE] Double-click detected - opening chat window (hands-free mode, keeping glow)")
                if self._check_eula_accepted():
                    self.show_chat_window(center_on_screen=True)
            event.accept()
        else:
            super().mouseDoubleClickEvent(event)

    def update_chat_id_menu(self, chat_id):
        """Update Oracle menu with chat info"""
        if self._updating_menu:
            return

        try:
            self._updating_menu = True
            logger.debug(f"Oracle: Updating menu with chat ID: {chat_id}")
            self._update_chat_id_display(chat_id)
            if self.menu:
                self.menu.update()
            if self.tray_icon and self.tray_icon.contextMenu():
                self.tray_icon.contextMenu().update()
        finally:
            self._updating_menu = False

    def handle_position_change(self, position):
        """Handle position changes from settings window"""
        if position == "Custom":
            return  # Don't change position for custom

        screen = QApplication.primaryScreen()
        screen_geo = screen.geometry()
        window_size = self.size()

        positions = {
            "Top Left": (screen_geo.left(), screen_geo.top()),
            "Top Right": (screen_geo.right() - window_size.width(), screen_geo.top()),
            "Middle Left": (screen_geo.left(), screen_geo.center().y() - window_size.height() // 2),
            "Middle Right": (screen_geo.right() - window_size.width(), screen_geo.center().y() - window_size.height() // 2),
            "Bottom Left": (screen_geo.left(), screen_geo.bottom() - window_size.height()),
            "Bottom Right": (screen_geo.right() - window_size.width(), screen_geo.bottom() - window_size.height())
        }

        if position in positions:
            x, y = positions[position]
            self.move(x, y)
            if self.settings.get('restore_position'):
                self.save_current_position()

    def update_size(self, new_size):
        """Update the oracle size while maintaining proportions"""
        self.content_size = new_size
        self._apply_skin_geometry()

        # Reload the current animation at the new size so frames rescale
        if self._skin_config:
            current_hook = self._event_dispatcher.get_current_hook() or "idle"
            response = self._skin_config.events.get(current_hook) or self._skin_config.events.get("idle")
            if response:
                self._play_animation(response)

        # Force a repaint
        self.update()

        # Save the new size to settings and per-skin store
        settings = load_settings_from_db()
        settings['sphere_size'] = new_size
        save_settings_to_db(settings)
        try:
            from distr.core.db.skin_sizes import set_skin_size
            if self._skin_folder:
                set_skin_size(self._skin_folder, new_size)
        except Exception:
            pass
        logging.debug(f"Updated oracle size to: {new_size}px")

        # Reposition player window
        self.position_player_window(animate=True)

    def _check_eula_accepted(self):
        """Check if EULA is accepted and show EULA window if not"""
        settings = load_settings_from_db()
        eula_accepted = settings.get('accepted_eula', False)
        
        if not eula_accepted:
            # Show a message to the user about accepting EULA
            QtWidgets.QMessageBox.information(
                self,
                "EULA Acceptance Required",
                "You need to accept the End User License Agreement to use this feature.\n\nOpening EULA window.",
                QtWidgets.QMessageBox.StandardButton.Ok
            )
            
            # Show EULA window
            if self.eula_window:
                self.eula_window.show()
                self.eula_window.raise_()
                self.eula_window.activateWindow()
            return False
            
        return True
    
    def on_dictation_started(self):
        """Handle dictation started signal"""
        hotkey_started = bool(getattr(self, "_dictation_started_from_hotkey", False))
        hotkey_active = bool(getattr(self, "_dictation_hotkey_active", False))
        hotkey_deadline = float(getattr(self, "_dictation_started_from_hotkey_deadline", 0.0) or 0.0)
        if hotkey_started and (hotkey_active or time.monotonic() <= hotkey_deadline):
            self._dictation_started_from_hotkey = False
            logging.debug("[ORACLE] Dictation started signal ignored — hotkey path already handled visual state")
            return
        self._dictation_started_from_hotkey = False
        if getattr(self, "is_dictating", False):
            logging.debug("[ORACLE] Dictation started signal ignored — already dictating")
            return
        logging.info("[ORACLE] Dictation started")
        self.is_dictating = True
        self._update_dictation_menu_state()
        
        # Skin system handles the visual (yellow glow for oracle, working.webm for avatars)
        self._event_dispatcher.fire_hook("dictation", trigger="oracle:dictation_started")

    def _on_hands_free_mode_changed(self, enabled: bool):
        """Handle hands-free mode changed signal (from agent during dictation)"""
        if enabled:
            if not self.is_hands_free:
                self.enable_hands_free(notify_agent=False)
        else:
            if self.is_hands_free:
                self.disable_hands_free(
                    persist=not self.is_dictating,
                    notify_agent=False,
                )
    
    def on_dictation_stopped(self):
        """Handle dictation stopped signal"""
        logging.info("[ORACLE] Dictation stopped")
        self.is_dictating = False
        self._update_dictation_menu_state()
        
        # Skin system reverts to previous state
        self._event_dispatcher.revert_hook("dictation", trigger="oracle:dictation_stopped")
        if self._event_dispatcher.get_current_hook() == "ptt_active":
            logging.warning("[ORACLE] stale ptt_active after dictation stopped — deactivating")
            self._event_dispatcher.revert_hook("ptt_active", trigger="oracle:dictation_stopped_stale_ptt")

        self._reconcile_interaction_visual_state("dictation_stopped")

    def on_dictation_processing_started(self):
        """Show loading only while a large dictated block is being pasted."""
        self._hidden_dictation_processing = True
        self._sync_hidden_voice_indicator()

    def on_dictation_processing_finished(self):
        """Return a hidden Oracle indicator to its current resting state after insertion."""
        self._hidden_dictation_processing = False
        self._sync_hidden_voice_indicator()
    
    def stop_dictating(self):
        """Stop dictation from menu"""
        if self.is_dictating:
            # Send command to agent to stop dictation
            # The agent will process this and emit dictation_stopped event
            app = QtWidgets.QApplication.instance()
            if hasattr(app, '_send_command_to_agent'):
                app._send_command_to_agent('stop_dictation', {})
                logging.info("[ORACLE] Stop dictating command sent to agent")
            else:
                # Fallback: emit signal directly (less reliable)
                signal_manager.dictation_stopped.emit()
                logging.info("[ORACLE] Stop dictating requested from menu (fallback)")
    
    def _update_dictation_menu_state(self):
        """Update the dictation menu items based on current dictation state"""
        def _apply():
            if hasattr(self, 'stop_dictating_action') and self.stop_dictating_action:
                self.stop_dictating_action.setVisible(self.is_dictating)
                self.stop_dictating_action.setEnabled(self.is_dictating)
        if sys.platform == 'darwin':
            from PySide6.QtCore import QTimer
            QTimer.singleShot(0, _apply)
        else:
            _apply()

    def _update_recording_menu_state(self):
        """Update the recording menu items based on current recording state (recorder host)."""
        def _apply():
            is_recording = self._is_recording_active()
            if hasattr(self, 'record_action_action') and self.record_action_action:
                self.record_action_action.setVisible(not is_recording)
                self.record_action_action.setEnabled(not is_recording)
            if hasattr(self, 'stop_recording_action') and self.stop_recording_action:
                self.stop_recording_action.setVisible(is_recording)
                self.stop_recording_action.setEnabled(is_recording)
        if sys.platform == 'darwin':
            from PySide6.QtCore import QTimer
            QTimer.singleShot(0, _apply)
        else:
            _apply()
    
    def _on_recording_started(self, action_id):
        """
        Handle recording started signal.
        
        When recording starts:
        - Update tray icon to tray-recording.png
        - Update menu state to show "Stop Recording" option
        """
        logger.info(f"Oracle: Recording started signal received for action {action_id}")
        self._update_recording_menu_state()
        # Update tray icon to show recording state
        self._update_tray_icon()
        # Update tray menu if it exists
        if hasattr(self, 'tray_icon') and self.tray_icon:
            try:
                # macOS: avoid recreating the tray icon during recording;
                # setContextMenu from a signal handler can trigger AppKit abort.
                if sys.platform != 'darwin':
                    self.create_tray_icon()
            except Exception as e:
                logger.debug(f"Could not update tray menu: {e}")
    
    def _on_recording_stopped(self, action_id):
        """
        Handle recording stopped signal.
        
        When recording stops:
        - Restore tray icon based on listening state (tray.png if listening, tray-disabled.png if not)
        - Update menu state to show "Start Recording" option
        - Reset the _recording_just_stopped flag after a delay (allows menu on next click)
        """
        logger.info(f"Oracle: Recording stopped signal received for action {action_id}")
        self._update_recording_menu_state()
        # Restore tray icon based on listening state
        self._update_tray_icon()
        # Update tray menu if it exists
        if hasattr(self, 'tray_icon') and self.tray_icon:
            try:
                # macOS: avoid recreating the tray icon during recording;
                # setContextMenu from a signal handler can trigger AppKit abort.
                if sys.platform != 'darwin':
                    self.create_tray_icon()
            except Exception as e:
                logger.debug(f"Could not update tray menu: {e}")
        
        # Reset the flag after a delay - this ensures the next click after stopping will show menu
        # The flag is set when user clicks to stop, and reset here after recording actually stops
        from PySide6.QtCore import QTimer
        QTimer.singleShot(500, lambda: setattr(self, '_recording_just_stopped', False))
    
    def start_recording_action(self):
        """Start recording from context menu; headless recorder host handles it."""
        if not self._check_eula_accepted():
            return
        signal_manager.start_action_recording.emit()
    
    def stop_recording_action_handler(self):
        """Stop recording from context menu; headless recorder host handles it."""
        signal_manager.stop_action_recording.emit()
        self._update_recording_menu_state()
