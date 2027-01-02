"""Oracle skin loading, direct skin changes, event hooks, and geometry."""
from PySide6.QtCore import QTimer, QParallelAnimationGroup, QPropertyAnimation, QEasingCurve, Qt, QPoint, Property
from distr.core.utils import load_settings_from_db, save_settings_to_db, get_screens_hash
from distr.core.appearance_defaults import (
    DEFAULT_ORACLE_SIZE_PX,
    DEFAULT_PLAYER_LOCKED,
    DEFAULT_PLAYER_PROPORTION,
    DEFAULT_PLAYER_WIDTH_PX,
)
from distr.core.paths import AVATARS_DIR, ORACLE_DIR
from distr.core.signals import signal_manager
from distr.core.skin_config import EventResponse, MIN_SKIN_SIZE_SCALE, MAX_SKIN_SIZE_SCALE
from distr.core.skin_discovery import get_skin_by_name
from distr.core.skin_migration import migrate_selected_oracle
from distr.gui.oracle.animation_player import AnimationPlayer
from distr.gui.oracle.event_dispatcher import EventHookDispatcher
from distr.gui.oracle.glow_engine import GlowEngine
from distr.gui.oracle.render_strategy import create_renderer
from PySide6 import QtWidgets, QtGui, QtCore
from PySide6.QtWidgets import QApplication
import logging
import os
import time


logger = logging.getLogger(__name__)

_DICTATION_HOTKEY_REPRESS_DEBOUNCE_S = 0.25


class OracleSkinMixin:
    # ------------------------------------------------------------------
    # Skin-driven component methods
    # ------------------------------------------------------------------

    def _load_skin_config(self):
        """Load the active skin config from settings, run migration, set up components."""
        selected = self.settings.get('selected_oracle', '')
        migrated = migrate_selected_oracle(selected)
        self._skin_folder = migrated

        result = get_skin_by_name(AVATARS_DIR, migrated)
        if result is not None:
            _folder, config = result
            self._skin_config = config
        else:
            # Fallback to oracle skin
            logger.warning("Skin '%s' not found, falling back to 'oracle'", migrated)
            self._skin_folder = "oracle"
            result = get_skin_by_name(AVATARS_DIR, "oracle")
            if result is not None:
                _folder, config = result
                self._skin_config = config
            else:
                logger.error("Default oracle skin not found — skin system disabled")
                self._skin_config = None
                return

        # Set up renderer
        self._apply_saved_oracle_background(self._skin_config)
        self._render_strategy = create_renderer(self._skin_config)

        # Restore per-skin saved size on startup (the per-skin store tracks
        # the last size the user chose for each skin independently).
        try:
            from distr.core.db.skin_sizes import get_skin_size
            saved_size = get_skin_size(self._skin_folder, self._skin_config.rendering.default_size_px)
            if saved_size != self.content_size:
                self.content_size = saved_size
                save_settings_to_db({'sphere_size': saved_size})
        except Exception:
            pass

        # Apply geometry (padding, mask, container shape) for the skin type
        self._apply_skin_geometry()
        self._sync_visualizer_widget()

        # Configure dispatcher with the loaded config
        self._event_dispatcher.set_skin_config(self._skin_config)
        self._configure_lip_sync()

        # Load the idle animation (procedural visualizer and 3d skins render directly)
        if self._skin_config.type not in ("visualizer", "3d"):
            idle_resp = self._skin_config.events.get("idle")
            if idle_resp:
                self._play_animation(idle_resp)

        self._schedule_hot_animation_preload()

        logger.info("Loaded skin config: %s (type=%s)", self._skin_config.name, self._skin_config.type)

    def _schedule_hot_animation_preload(self):
        """Warm shortcut and TTS animations after startup without changing state."""
        if self._skin_config is None or self._skin_config.type != "avatar":
            return
        skin_folder = self._skin_folder
        hot_hooks = (
            "ptt_active",
            "dictation",
            "ticket_dictation",
            "hands_free_listening",
            "talking",
            "thinking",
            "recording_action",
        )
        for index, hook in enumerate(hot_hooks):
            response = self._skin_config.events.get(hook)
            if response is None:
                continue

            def _preload(resp=response, expected_folder=skin_folder, hook_name=hook):
                if self._skin_folder != expected_folder or self._skin_config is None:
                    return
                lip = getattr(self, "_lip_sync", None)
                if lip and (lip.is_active or lip.effective_animation(hook_name, resp.animation) != resp.animation):
                    return
                rendering = self._skin_config.rendering
                extract_size = int(self.content_size * max(rendering.image_scale, 1.0))
                self._animation_player.set_size(extract_size, extract_size)
                self._animation_player.set_device_pixel_ratio(self.devicePixelRatioF())
                path = os.path.join(AVATARS_DIR, expected_folder, resp.animation)
                if not os.path.exists(path):
                    return
                started = time.perf_counter()
                self._animation_player.preload(
                    path,
                    playback=resp.playback,
                    chroma_key=rendering.chroma_key,
                    chroma_threshold=rendering.chroma_threshold,
                )
                logger.info(
                    "[ORACLE] preloaded hook=%s animation=%s in %.1fms",
                    hook_name,
                    resp.animation,
                    (time.perf_counter() - started) * 1000,
                )

            QTimer.singleShot(2200 + index * 500, _preload)

    def _apply_saved_oracle_background(self, config):
        if self._skin_folder != "oracle":
            return
        from distr.core.services.settings_service import active_oracle_background

        filename = active_oracle_background()
        if filename and os.path.isfile(os.path.join(AVATARS_DIR, "oracle", filename)):
            for event in config.events.values():
                event.animation = filename

    def _on_voice_player_scale_changed(self, prefs):
        """Player-size controls changed: re-scale and reposition the live pill."""
        if isinstance(prefs, dict):
            self._voice_player_prefs = {
                "proportion": float(prefs.get("proportion") or DEFAULT_PLAYER_PROPORTION),
                "px": int(prefs.get("px", DEFAULT_PLAYER_WIDTH_PX) or 0),
                "locked": bool(prefs.get("locked", DEFAULT_PLAYER_LOCKED)),
            }
        if getattr(self, "player_window", None) and self.isVisible():
            self.position_player_window()

    def _on_skin_config_updated(self, skin_folder: str):
        """Re-read the active skin's config after it was edited in settings.

        Always refreshes the tray/context menu skin list so added, renamed, or
        removed skins appear immediately without restarting.
        """
        refresh_menu = getattr(self, "_update_skin_submenu_items", None)
        if callable(refresh_menu):
            refresh_menu()
        if skin_folder and skin_folder != self._skin_folder:
            return
        result = get_skin_by_name(AVATARS_DIR, self._skin_folder)
        if result is None:
            logger.warning("[ORACLE] skin config reload failed for '%s'", self._skin_folder)
            return
        _folder, config = result
        self._apply_saved_oracle_background(config)
        self._skin_config = config
        if getattr(self, "_event_dispatcher", None) is not None:
            self._event_dispatcher.set_skin_config(self._skin_config)
        self._configure_lip_sync()
        if self._skin_config.type == "visualizer":
            self._render_strategy = create_renderer(self._skin_config)
            self._apply_skin_geometry()
            self._sync_visualizer_widget()
            self.update()
        logger.info("[ORACLE] Skin config reloaded for '%s'", self._skin_folder)

    def _on_direct_oracle_change(self, skin_name: str):
        """Handle skin change from settings — reload config and recreate components."""
        logger.info("Direct oracle change to skin: %s", skin_name)
        migrated = migrate_selected_oracle(skin_name)

        # Track whether the skin folder is actually changing so we only
        # apply the per-skin saved size when switching to a *different* skin.
        # Re-selecting the same skin (e.g. after changing its animation in
        # settings) should preserve the user's current working size.
        previous_skin_folder = self._skin_folder
        skin_changed = (migrated != self._skin_folder)
        logger.info("Direct oracle change: skin_changed=%s previous=%s content_size=%d",
                       skin_changed, previous_skin_folder, self.content_size)

        result = get_skin_by_name(AVATARS_DIR, migrated)
        if result is None:
            logger.warning("Skin '%s' not found on change, ignoring", migrated)
            return

        _folder, config = result
        self._skin_folder = migrated
        if isinstance(getattr(self, "settings", None), dict):
            self.settings["selected_oracle"] = migrated
        app_settings = getattr(QApplication.instance(), "settings", None)
        if isinstance(app_settings, dict):
            app_settings["selected_oracle"] = migrated
        self._apply_saved_oracle_background(config)
        if not skin_changed and config == self._skin_config:
            return
        self._skin_config = config

        # Restore the saved size — only when actually switching to a different
        # skin.  Applying the per-skin size on re-select of the same skin
        # unexpectedly resizes the window (e.g. oracle per-skin size of 80px
        # overriding the current 180px working size).
        #
        # Also persist the *previous* skin's size before switching away so the
        # per-skin store stays up-to-date with the user's last chosen size.
        if skin_changed:
            try:
                from distr.core.db.skin_sizes import set_skin_size
                if previous_skin_folder:
                    set_skin_size(previous_skin_folder, self.content_size)
            except Exception:
                pass
            try:
                from distr.core.db.skin_sizes import get_skin_size
                saved_size = get_skin_size(migrated, config.rendering.default_size_px)
                if saved_size != self.content_size:
                    self.content_size = saved_size
                    save_settings_to_db({'sphere_size': saved_size})
            except Exception:
                pass

        # Recreate renderer
        self._render_strategy = create_renderer(self._skin_config)

        # Drop the previous image before a timer or a TTS stop can repaint it.
        self._last_raw_skin_pixmap = None
        self.gif_label.clear()
        self._event_dispatcher.set_skin_config(self._skin_config)
        self._configure_lip_sync()

        # Stop current glow and animation
        self._glow_engine.stop()
        self._stop_all_animation()

        hook = self._event_dispatcher.get_current_hook()
        if self._skin_config.type not in ("visualizer", "3d"):
            response = self._skin_config.events.get(hook) or self._skin_config.events.get("idle")
            if response:
                self._play_animation(response, self._lip_sync.effective_animation(hook, response.animation))
        self._schedule_hot_animation_preload()

        # No idle ring — GlowEngine + hooks own visible glow; non-zero alpha here caused a gray rim.
        self._shadow_color = QtGui.QColor(0, 0, 0, 0)

        # Apply geometry (padding, mask, container shape) for the new skin type
        self._apply_skin_geometry()
        self._sync_visualizer_widget()
        if getattr(self, "_visualizer_widget", None) is not None and self._skin_config.type == "visualizer":
            self._visualizer_widget.set_hook_state(hook)
        if getattr(self, "_character_3d_widget", None) is not None and self._skin_config.type == "3d":
            self._character_3d_widget.set_hook_state(hook)

        # Apply unfocused opacity for the new skin
        self._apply_unfocused_opacity()

        self.update()
        refresh_menu = getattr(self, "_update_skin_submenu_items", None)
        if callable(refresh_menu):
            refresh_menu()

        logger.info("Switched to skin: %s (type=%s)", self._skin_config.name, self._skin_config.type)

        try:
            from distr.core.integrations.telegram.remote_skin import notify_remote_skin_changed

            idle_resp = self._skin_config.events.get("idle")
            notify_remote_skin_changed(
                folder_name=self._skin_folder,
                skin_name=self._skin_config.name,
                skin_type=self._skin_config.type,
                idle_animation=idle_resp.animation if idle_resp else None,
            )
        except Exception:
            logger.debug("Remote skin notify skipped after direct oracle change", exc_info=True)

    def _on_event_hook_fired(self, new_hook: str, previous_hook: str):
        """Execute the Event_Response for the newly fired hook.

        This is the main integration point — when the EventHookDispatcher
        fires a hook, we look up the Event_Response and apply all its fields:
        animation, glow, show_player, show_chat_bubble.
        """
        self._sync_hidden_voice_indicator(new_hook)
        if self._skin_config is None:
            return

        response = self._event_dispatcher.get_event_response(new_hook)
        if response is None and new_hook == "ticket_dictation":
            base_response = self._event_dispatcher.get_event_response("dictation")
            response = EventResponse(
                animation=(base_response.animation if base_response else "9.webm"),
                show_player=False,
                show_chat_bubble=False,
                glow=True,
                glow_color=(168, 85, 247),
                glow_speed=900,
                glow_style="pulse",
                tray_icon="default",
                playback=(base_response.playback if base_response else "loop"),
            )
        if response is None:
            logger.info("[ORACLE] No Event_Response for hook '%s' — keeping current state", new_hook)
            self._apply_ambient_hands_free_glow()
            return

        logger.info("[ORACLE] Executing hook '%s' (prev='%s') → animation=%s, glow=%s",
                     new_hook, previous_hook, response.animation, response.glow)

        try:
            from distr.core.integrations.telegram.remote_skin import notify_remote_avatar_state

            notify_remote_avatar_state(
                folder_name=self._skin_folder,
                hook=new_hook,
                animation=response.animation,
                playback=response.playback,
            )
        except Exception:
            logger.debug("Remote avatar state notify skipped", exc_info=True)

        # 1. Check for transition animation
        transition_file = self._event_dispatcher.get_transition(previous_hook, new_hook)
        if transition_file:
            trans_path = os.path.join(AVATARS_DIR, self._skin_folder, transition_file)
            if os.path.exists(trans_path):
                # Play transition first, then switch to main animation
                # For now, play transition inline (could be async later)
                logger.debug("Playing transition: %s", transition_file)

        # 2. Switch main animation (skip if same file already playing)
        vis_widget = getattr(self, "_visualizer_widget", None)
        char3d_widget = getattr(self, "_character_3d_widget", None)
        if self._skin_config.type == "visualizer":
            if vis_widget is not None:
                vis_widget.set_hook_state(new_hook)
        elif self._skin_config.type == "3d":
            if char3d_widget is not None:
                char3d_widget.set_hook_state(new_hook)
        else:
            lip_sync = getattr(self, "_lip_sync", None)
            if lip_sync is not None:
                lip_sync.set_active_hook(new_hook)
                effective_animation = lip_sync.effective_animation(new_hook, response.animation)
            else:
                effective_animation = response.animation
            anim_path = os.path.join(AVATARS_DIR, self._skin_folder, effective_animation)
            current_anim = getattr(self, '_current_anim_path', None)
            if anim_path != current_anim:
                def play_next():
                    self._play_animation(response, animation_override=effective_animation)

                # Both ends of Jack's gestures match idle. Let his arms lower
                # after speech, while clearing lip sync immediately. A new hook
                # preempts this return through AnimationPlayer.load -> stop.
                player = getattr(self._animation_player, "_webm_player", None)
                if (self._skin_folder == "jack" and new_hook == "idle"
                        and previous_hook in ("talking", "tts_response")
                        and player is not None and player.settle_to_rest(play_next)):
                    self._current_anim_path = None
                else:
                    play_next()
            elif lip_sync is not None and getattr(self, "_last_raw_skin_pixmap", None) is not None:
                # Same base animation stays playing (e.g. idle.webm -> talking); refresh
                # the displayed frame immediately so lip-sync engages or clears cleanly.
                self._render_skin_pixmap(self._last_raw_skin_pixmap, advance_lip_sync=False)

        # 3. Apply glow via GlowEngine. When hands-free is on and this hook has
        # no glow of its own (thinking / tts_response), keep the continuous-mode
        # glow running instead of stopping it — otherwise every TTS start would
        # stop and restart the breathing animation.
        self._glow_engine.apply(self._effective_glow_response(response))
        self._apply_ambient_hands_free_glow()

        # 4. Show player window (hiding is handled by the event queue on TTS completion)
        if response.show_player:
            if hasattr(self, 'player_window') and self.player_window:
                self.position_player_window()
                signal_manager.show_player_window.emit()

        # 5. Show/hide chat bubble
        if response.show_chat_bubble:
            self._chat_bubble.show_text("...")
            self._chat_bubble.reposition(self.geometry())
        else:
            self._chat_bubble.hide_bubble()

        # 6. Update tray icon based on tray_icon field
        if response.tray_icon and response.tray_icon != "default":
            self._update_tray_icon_for_event(response.tray_icon)

    def _on_glow_updated(self, color_tuple, alpha):
        """Receive glow tick from GlowEngine and repaint the glow ring."""
        r, g, b = color_tuple
        self._shadow_color = QtGui.QColor(r, g, b, int(255 * alpha))
        self.update()

    def _configure_lip_sync(self):
        """Sync the reusable AvatarLipSync controller with the loaded skin config."""
        lip_sync = getattr(self, "_lip_sync", None)
        if lip_sync is None:
            return
        ls_cfg = self._skin_config.lip_sync if self._skin_config is not None else None
        lip_sync.configure(self._skin_folder, ls_cfg, AVATARS_DIR)
        player = getattr(self, "_animation_player", None)
        if player is not None:
            if not getattr(self, "_lip_sync_clip_connected", False):
                player.clip_loaded.connect(self._on_lip_sync_clip_loaded)
                self._lip_sync_clip_connected = True
            player.set_frame_stepper(lip_sync.step_frame if lip_sync.enabled else None)
        dispatcher = getattr(self, "_event_dispatcher", None)
        if dispatcher is not None:
            lip_sync.set_active_hook(dispatcher.get_current_hook())

    def _on_lip_sync_clip_loaded(self, clip_path: str, frames) -> None:
        lip_sync = getattr(self, "_lip_sync", None)
        if lip_sync is not None and lip_sync.enabled:
            lip_sync.bind_clip_frames(clip_path, frames)

    def push_tts_levels(self, levels, bands=None, hop_ms=20, play_at=None):
        """Feed live 20 ms TTS loudness + 3-band spectrum into avatar lip-sync and visualizer skins."""
        lip_sync = getattr(self, "_lip_sync", None)
        if lip_sync is not None:
            lip_sync.push_levels(levels, bands=bands, hop_ms=hop_ms, play_at=play_at)
        vis_widget = getattr(self, "_visualizer_widget", None)
        if vis_widget is not None and self._skin_config is not None and self._skin_config.type == "visualizer":
            vis_widget.push_tts_levels(levels, bands=bands, hop_ms=hop_ms, play_at=play_at)
        char3d_widget = getattr(self, "_character_3d_widget", None)
        if char3d_widget is not None and self._skin_config is not None and self._skin_config.type == "3d":
            char3d_widget.push_tts_levels(levels, bands=bands, hop_ms=hop_ms, play_at=play_at)

    def reset_lip_sync(self):
        """Snap mouth cleanly back to closed and calm visualizer audio when TTS playback stops."""
        vis_widget = getattr(self, "_visualizer_widget", None)
        if vis_widget is not None:
            vis_widget.reset_audio()
        char3d_widget = getattr(self, "_character_3d_widget", None)
        if char3d_widget is not None:
            char3d_widget.reset_audio()
        lip_sync = getattr(self, "_lip_sync", None)
        if lip_sync is not None:
            lip_sync.reset()
            raw = getattr(self, "_last_raw_skin_pixmap", None)
            if raw is not None and not raw.isNull():
                self._render_skin_pixmap(raw, advance_lip_sync=False)

    def _on_lip_sync_viseme_changed(self):
        """Re-composite the latest frame immediately when a viseme transitions."""
        raw = getattr(self, "_last_raw_skin_pixmap", None)
        if raw is not None and not raw.isNull():
            self._render_skin_pixmap(raw, advance_lip_sync=False)

    def _on_skin_frame_ready(self, pixmap):
        """Receive a frame from the AnimationPlayer and display it."""
        if pixmap.isNull() or self.content_size <= 0:
            logger.warning("_on_skin_frame_ready: skipped — isNull=%s content_size=%s",
                           pixmap.isNull(), self.content_size)
            return
        lip_sync = getattr(self, "_lip_sync", None)
        if lip_sync is not None:
            lip_sync.prime_tracking(pixmap)
        self._last_raw_skin_pixmap = pixmap
        self._render_skin_pixmap(pixmap, advance_lip_sync=False)

    def _render_skin_pixmap(self, pixmap, *, advance_lip_sync: bool = False):
        """Composite optional live lip-sync and paint the frame into gif_label."""
        if pixmap.isNull() or self.content_size <= 0:
            return

        lip_sync = getattr(self, "_lip_sync", None)
        if lip_sync is not None and lip_sync.is_active:
            pixmap = lip_sync.composite_frame(pixmap, advance=advance_lip_sync)

        scale = 1.0
        offset_x = 0
        offset_y = 0
        if self._skin_config and self._skin_config.rendering:
            r = self._skin_config.rendering
            scale = r.image_scale
            offset_x = r.image_offset_x
            offset_y = r.image_offset_y

        # pixmap.scaled() and copy() work in physical pixels.
        # content_size is in logical pixels, so multiply by DPR for correct sizing
        # on HiDPI / Retina displays (DPR=2 → physical = 2×logical).
        dpr = max(1.0, pixmap.devicePixelRatio())
        content_phys = int(self.content_size * dpr)

        if scale <= 1.0:
            fitted = pixmap
            if fitted.width() != content_phys or fitted.height() != content_phys:
                fitted = pixmap.scaled(
                    content_phys, content_phys,
                    QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                    QtCore.Qt.TransformationMode.SmoothTransformation,
                )
            fitted.setDevicePixelRatio(dpr)
            self.gif_label.setPixmap(fitted)
        else:
            scaled_size = int(content_phys + (content_phys * (scale - 1.0)))
            scaled = pixmap
            if scaled.width() != scaled_size or scaled.height() != scaled_size:
                scaled = pixmap.scaled(
                    scaled_size, scaled_size,
                    QtCore.Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                    QtCore.Qt.TransformationMode.SmoothTransformation,
                )
            center = scaled.rect().center()
            center += QtCore.QPoint(int(offset_x * dpr), int(offset_y * dpr))
            target_rect = QtCore.QRect(0, 0, content_phys, content_phys)
            target_rect.moveCenter(center)
            target_rect = target_rect.intersected(scaled.rect())
            cropped = scaled.copy(target_rect)
            cropped.setDevicePixelRatio(dpr)
            self.gif_label.setPixmap(cropped)


    def _stop_legacy_movie(self):
        """Stop and disconnect the legacy QMovie so it doesn't fight with AnimationPlayer."""
        if hasattr(self, 'movie') and self.movie:
            try:
                self.movie.stop()
                try:
                    self.movie.frameChanged.disconnect()
                except TypeError:
                    pass
            except Exception as e:
                logger.warning("Error stopping legacy movie: %s", e)
            self.gif_label.setMovie(None)
            self.movie = None

    def _stop_all_animation(self):
        """Stop all animation sources (AnimationPlayer, WebMView, legacy QMovie)."""
        self._animation_player.stop()
        self._stop_legacy_movie()
        if self._webm_view is not None:
            self._webm_view.stop()
            self._webm_view.hide()
        self._current_anim_path = None

    def _sync_visualizer_widget(self):
        """Show and configure VisualizerWidget or Character3DWidget when active."""
        skin_type = self._skin_config.type if self._skin_config is not None else None
        if skin_type == "visualizer":
            char3d = getattr(self, "_character_3d_widget", None)
            if char3d is not None:
                char3d.stop()
                char3d.hide()
            if getattr(self, "_visualizer_widget", None) is None:
                from distr.gui.oracle.visualizer_widget import VisualizerWidget
                self._visualizer_widget = VisualizerWidget(self._skin_config.visualization, parent=self.round_container)
            else:
                self._visualizer_widget.set_config(self._skin_config.visualization)
            self._stop_all_animation()
            self.gif_label.clear()
            self.gif_label.hide()
            self._visualizer_widget.setGeometry(0, 0, self.round_container.width(), self.round_container.height())
            self._visualizer_widget.show()
            self._visualizer_widget.start()
            if hasattr(self, "_loading_label") and getattr(self, "_startup_loading", False):
                self._loading_label.raise_()
        elif skin_type == "3d":
            vis_widget = getattr(self, "_visualizer_widget", None)
            if vis_widget is not None:
                vis_widget.stop()
                vis_widget.hide()
            if getattr(self, "_character_3d_widget", None) is None:
                from distr.gui.oracle.character_3d_widget import Character3DWidget
                self._character_3d_widget = Character3DWidget(parent=self.round_container)
            self._stop_all_animation()
            self.gif_label.clear()
            self.gif_label.hide()
            model_file = self._skin_config.model_3d or "character.glb"
            model_path = os.path.join(AVATARS_DIR, self._skin_folder, model_file)
            self._character_3d_widget.setGeometry(0, 0, self.round_container.width(), self.round_container.height())
            self._character_3d_widget.load_model(model_path)
            self._character_3d_widget.show()
            if hasattr(self, "_loading_label") and getattr(self, "_startup_loading", False):
                self._loading_label.raise_()
        else:
            vis_widget = getattr(self, "_visualizer_widget", None)
            if vis_widget is not None:
                vis_widget.stop()
                vis_widget.hide()
            char3d = getattr(self, "_character_3d_widget", None)
            if char3d is not None:
                char3d.stop()
                char3d.hide()
            self.gif_label.show()

    def _play_animation(self, response, animation_override=None):
        """Play the animation from an EventResponse.

        Passes chroma_key from the skin rendering config to the AnimationPlayer
        so WebM frames get background removal at extraction time.
        """
        if self._skin_config is not None and self._skin_config.type in ("visualizer", "3d"):
            return
        anim_name = animation_override or response.animation
        anim_path = os.path.join(AVATARS_DIR, self._skin_folder, anim_name)
        if not os.path.isfile(anim_path):
            still = os.path.splitext(anim_path)[0] + ".webp"
            anim_path = still if os.path.isfile(still) else os.path.join(ORACLE_DIR, "6.webm")
            if not os.path.isfile(anim_path):
                logger.warning("No Oracle artwork available for %s", anim_name)
                self._stop_all_animation()
                self.gif_label.clear()
                return

        lip_sync = getattr(self, "_lip_sync", None)
        if lip_sync is not None:
            # Do not calibrate a new gesture against the previous clip while
            # the first frame is still being decoded.
            self._last_raw_skin_pixmap = None
            lip_sync.reset_tracking(anim_path)

        # Stop any WebMView if it was previously used
        if self._webm_view is not None:
            self._webm_view.stop()
            self._webm_view.hide()

        self.gif_label.show()
        self._stop_legacy_movie()

        # Get chroma-key from skin config
        chroma_key = None
        chroma_threshold = 35
        image_scale = 1.0
        if self._skin_config and self._skin_config.rendering:
            chroma_key = self._skin_config.rendering.chroma_key
            chroma_threshold = self._skin_config.rendering.chroma_threshold
            image_scale = self._skin_config.rendering.image_scale

        # Extract frames at the scaled size so downscaling (not upscaling) happens
        # in _on_skin_frame_ready, avoiding pixelation
        extract_size = int(self.content_size * max(image_scale, 1.0))
        logger.info("_play_animation: anim=%s content_size=%d image_scale=%.2f extract_size=%d dpr=%.2f",
                     response.animation, self.content_size, image_scale, extract_size, self.devicePixelRatioF())
        # Detach the outgoing clip before changing size or DPR. Resizing it
        # in place would leave lower-resolution frames under its old cache key.
        self._animation_player.stop()
        self._animation_player.set_size(extract_size, extract_size)
        self._animation_player.set_device_pixel_ratio(self.devicePixelRatioF())
        self._animation_player.load(
            anim_path,
            playback=response.playback,
            chroma_key=chroma_key,
            chroma_threshold=chroma_threshold,
        )
        self._animation_player.play()
        self._current_anim_path = anim_path
        logger.info("_play_animation: playing %s (%d frames)", anim_path, len(self._animation_player._webm_player._frames) if self._animation_player._webm_player else 0)

    def _apply_skin_geometry(self):
        """Recalculate padding, window size, and container geometry based on skin config.

        Reads rendering config fields (border, shadow, shape) to determine
        padding, mask shape, container clipping, and background transparency.
        """
        if self._skin_config is None:
            return

        r = self._skin_config.rendering
        is_visualizer = self._skin_config.type == "visualizer"
        is_3d = self._skin_config.type == "3d"
        has_border = False if (is_visualizer or is_3d) else r.border
        has_shadow = False if (is_visualizer or is_3d) else r.shadow
        is_round = (not is_visualizer and not is_3d) and r.shape == "round"

        if has_border or has_shadow:
            self.shadow_size = max(3, int(self.content_size * 0.033))
            self.stroke_width = max(4, int(self.content_size * 0.045))
        else:
            self.shadow_size = 0
            self.stroke_width = 0

        content_w = self.content_size
        content_h = self.content_size
        if is_visualizer and self._skin_config.visualization is not None:
            vis = self._skin_config.visualization
            ratio = float(vis.aspect_ratio or 1.0)
            if vis.shape == "oval" and abs(ratio - 1.0) < 0.05:
                ratio = 1.4
            ratio = max(0.5, min(2.2, ratio))
            content_w = max(80, int(round(self.content_size * ratio)))

        total_w = content_w + 2 * (self.shadow_size + self.stroke_width)
        total_h = content_h + 2 * (self.shadow_size + self.stroke_width)
        self.total_size = max(total_w, total_h)

        logger.debug("_apply_skin_geometry: content=%dx%d total=%dx%d border=%s shadow=%s round=%s",
                     content_w, content_h, total_w, total_h, has_border, has_shadow, is_round)

        # Resize window
        self.setFixedSize(total_w, total_h)

        # Reposition container and label
        offset = self.shadow_size + self.stroke_width
        self.round_container.setGeometry(offset, offset, content_w, content_h)
        self.gif_label.setGeometry(0, 0, content_w, content_h)
        vis_widget = getattr(self, "_visualizer_widget", None)
        if vis_widget is not None:
            vis_widget.setGeometry(0, 0, content_w, content_h)
        char3d_widget = getattr(self, "_character_3d_widget", None)
        if char3d_widget is not None:
            char3d_widget.setGeometry(0, 0, content_w, content_h)
        if hasattr(self, "_loading_label"):
            self._loading_label.setGeometry(0, 0, content_w, content_h)
            if getattr(self, "_startup_loading", False):
                self._loading_label.raise_()

        # Resize WebMView if it exists
        if self._webm_view is not None:
            self._webm_view.set_size(content_w, content_h)

        # Update round container shape (drives ellipse clip vs no clip)
        self.round_container.set_round(is_round)

        # Transparent label background when skin config says no border
        if not has_border:
            self.gif_label.setStyleSheet("background: transparent;")
        else:
            self.gif_label.setStyleSheet("")

        # Apply mask (visualizer and 3d skins use transparent compositing without
        # a 1-bit window mask to avoid jagged macOS edges)
        if is_visualizer or is_3d:
            self.clearMask()
        elif self._render_strategy is not None:
            mask = self._render_strategy.create_mask(total_w, total_h)
            self.setMask(mask)

    def _update_tray_icon_for_event(self, tray_icon_name: str):
        """Update tray icon based on Event_Response tray_icon field."""
        from distr.core.paths import ICONS_DIR
        icon_map = {
            "recording": "tray-recording.png",
            "disabled": "tray-disabled.png",
            "default": "tray.png",
        }
        icon_file = icon_map.get(tray_icon_name, "tray.png")
        icon_path = os.path.join(ICONS_DIR, icon_file)
        if os.path.exists(icon_path) and hasattr(self, 'tray_icon') and self.tray_icon:
            self.tray_icon.setIcon(QtGui.QIcon(icon_path))

    def _sync_listening_menu_state(self):
        """Keep the Listening menu item and dependent Hands-Free state in sync."""
        enabled = bool(getattr(self, "is_listening", True))
        listen_action = getattr(self, "listen_action", None)
        if listen_action is not None:
            listen_action.blockSignals(True)
            listen_action.setChecked(enabled)
            listen_action.setText("Listening" if enabled else "Not Listening")
            listen_action.blockSignals(False)
        hands_free_action = getattr(self, "hands_free_action", None)
        if hands_free_action is not None:
            eula_accepted = bool((getattr(self, "settings", None) or {}).get("accepted_eula", True))
            hands_free_action.setEnabled(eula_accepted and enabled)

    def enable_tray(self, *, persist: bool = True, notify_agent: bool = True):
        """Enable listening and update tray icon (respects recording state)."""
        self.is_listening = True
        self._voice_capture_blocked_not_listening = False
        self._sync_listening_menu_state()
        if notify_agent:
            signal_manager.voice_set_is_listening.emit(True)
        if getattr(self, "is_hands_free", False):
            dispatcher = getattr(self, "_event_dispatcher", None)
            if dispatcher is not None:
                dispatcher.fire_hook("hands_free_listening", trigger="oracle:enable_tray")
            ambient = getattr(self, "_apply_ambient_hands_free_glow", None)
            if callable(ambient):
                ambient()
        self._update_tray_icon()
        if persist:
            self.save_listening_state()

    def disable_tray(self, *, persist: bool = True, notify_agent: bool = True):
        """Disable listening, cancel any active capture state, and update tray icon."""
        self.is_listening = False
        self._voice_capture_blocked_not_listening = False
        ptt_timer = getattr(self, "ptt_delay_timer", None)
        if ptt_timer is not None and hasattr(ptt_timer, "isActive") and ptt_timer.isActive():
            ptt_timer.stop()
        self.ptt_requested = False
        self._dictation_hotkey_active = False
        if getattr(self, "is_dictating", False):
            self.is_dictating = False
            updater = getattr(self, "_update_dictation_menu_state", None)
            if callable(updater):
                updater()
        self._sync_listening_menu_state()
        if notify_agent:
            signal_manager.voice_set_is_listening.emit(False)
        # Fire idle hook to reset visuals via skin system
        dispatcher = getattr(self, "_event_dispatcher", None)
        if dispatcher is not None:
            dispatcher.fire_hook("idle", trigger="oracle:disable_tray")
        clear_ambient = getattr(self, "_clear_ambient_hands_free_glow", None)
        if callable(clear_ambient):
            clear_ambient()
        self._update_tray_icon()
        if persist:
            self.save_listening_state()

    def save_listening_state(self):
        """Save the current listening state to settings"""
        try:
            save_settings_to_db({'last_listening_state': self.is_listening})
            logging.debug(f"Saved listening state: {self.is_listening}")
        except Exception as e:
            logging.error(f"Error saving listening state: {e}")

    def _mark_voice_capture_blocked_not_listening(self):
        """Remember that the user tried to speak while listening was off."""
        if self._is_listening_blocked_prompt_open():
            return
        self._voice_capture_blocked_not_listening = True

    def _is_listening_blocked_prompt_open(self) -> bool:
        msg = getattr(self, "_listening_blocked_prompt", None)
        if msg is None:
            return False
        try:
            return msg.isVisible()
        except RuntimeError:
            self._listening_blocked_prompt = None
            return False

    def _maybe_prompt_enable_listening_on_release(self):
        """On key/button release, offer to turn listening back on if capture was blocked."""
        if not getattr(self, "_voice_capture_blocked_not_listening", False):
            return
        self._voice_capture_blocked_not_listening = False
        if self.is_listening:
            return
        if self._is_listening_blocked_prompt_open():
            return
        self._prompt_enable_listening_after_blocked_capture()

    def _prompt_enable_listening_after_blocked_capture(self):
        """Ask whether to enable listening after a blocked PTT/dictation attempt."""
        if self._is_listening_blocked_prompt_open():
            try:
                self._listening_blocked_prompt.raise_()
                self._listening_blocked_prompt.activateWindow()
            except Exception:
                pass
            return

        msg = QtWidgets.QMessageBox(self)
        msg.setWindowTitle("Not Listening")
        msg.setText("The agent wasn't listening, so nothing was captured.")
        msg.setInformativeText("Turn on listening now?")
        msg.setIcon(QtWidgets.QMessageBox.Icon.Question)
        msg.setStandardButtons(
            QtWidgets.QMessageBox.StandardButton.Yes
            | QtWidgets.QMessageBox.StandardButton.No
        )
        msg.setDefaultButton(QtWidgets.QMessageBox.StandardButton.Yes)
        try:
            self._keep_dialog_on_oracle_screen(msg)
        except Exception:
            pass

        self._listening_blocked_prompt = msg

        def _clear_prompt(*_args):
            if getattr(self, "_listening_blocked_prompt", None) is msg:
                self._listening_blocked_prompt = None

        msg.finished.connect(_clear_prompt)
        if msg.exec() == QtWidgets.QMessageBox.StandardButton.Yes:
            self.enable_tray()

    def _sync_hands_free_menu_state(self):
        """Keep the explicit label and check state aligned with runtime state."""
        action = getattr(self, "hands_free_action", None)
        if action is None:
            return
        enabled = bool(self.is_hands_free)
        action.setChecked(enabled)
        action.setText(f"Hands-Free Mode: {'ON' if enabled else 'OFF'}")

    def enable_hands_free(self, *, persist: bool = True, notify_agent: bool = True):
        """Enable hands-free mode and start the glow (oracle only — avatar skins have glow: false)."""
        if not self.is_listening:
            logging.warning("Cannot enable hands-free mode when listening is disabled")
            self._sync_hands_free_menu_state()
            return
        self.is_hands_free = True
        if persist:
            self.save_hands_free_state()
        self._sync_hands_free_menu_state()
        if notify_agent:
            signal_manager.hands_free_command_requested.emit(True, False)
        signal_manager.hands_free_mode_changed.emit(True)
        # Fire the hands-free hook — oracle skins will glow, avatar skins won't (glow: false in skin.json)
        self._event_dispatcher.fire_hook("hands_free_listening", trigger="oracle:enable_hands_free")
        # If the agent is mid-think, the mode hook is hidden; light the ambient
        # indicator anyway so the mode is visible immediately.
        ambient = getattr(self, "_apply_ambient_hands_free_glow", None)
        if callable(ambient):
            ambient()

    def disable_hands_free(
        self,
        *,
        clear_pending_restore: bool = False,
        persist: bool = True,
        notify_agent: bool = True,
    ):
        """Disable hands-free mode.

        When the user explicitly turns hands-free off, also clear any pending
        dictation-time restore so a later stale restore signal cannot light the
        Oracle back up unexpectedly.
        """
        import traceback as _tb

        _caller = next(
            (f"{fr.filename.rsplit('/', 1)[-1]}:{fr.lineno}:{fr.name}" for fr in reversed(_tb.extract_stack()[:-1])),
            "unknown",
        )
        logging.warning(
            "[ORACLE] disable_hands_free (notify_agent=%s persist=%s clear_pending_restore=%s) from %s",
            notify_agent, persist, clear_pending_restore, _caller,
        )
        self.is_hands_free = False
        if persist:
            self.save_hands_free_state()
        self._sync_hands_free_menu_state()
        # Revert the hands-free hook now that the mode is off
        self._event_dispatcher.revert_hook("hands_free_listening", trigger="oracle:disable_hands_free")
        if self._event_dispatcher.get_current_hook() == "hands_free_listening":
            logging.warning("[ORACLE] hands-free hook still active after disable - forcing idle")
            self._event_dispatcher.force_idle("hands_free_disable_safety")
        # A hidden-mode change emits no hook transition, so clear/replace the
        # ambient glow explicitly. Otherwise a blue glow could stick while the
        # newly visible hook (e.g. thinking) has no glow of its own.
        refresh_glow = getattr(self, "_refresh_visible_glow", None)
        if callable(refresh_glow):
            refresh_glow()
        try:
            if notify_agent:
                signal_manager.hands_free_command_requested.emit(False, clear_pending_restore)
            signal_manager.hands_free_mode_changed.emit(False)
        except RuntimeError:
            # Qt may already have destroyed the shared signal object while the
            # window is completing shutdown. The local mode and glow state are
            # already safe, so do not turn teardown into an application error.
            logging.debug("[ORACLE] signal manager unavailable during hands-free shutdown")

    def save_hands_free_state(self):
        """Save the current hands-free state to settings"""
        try:
            previous = load_settings_from_db() or {}
            updated = {'hands_free_mode': self.is_hands_free}
            if bool(previous.get('hands_free_mode')) != self.is_hands_free:
                updated['voice_processing_mode'] = 'auto'
            save_settings_to_db(updated)
            app_settings = getattr(QApplication.instance(), 'settings', None)
            if isinstance(app_settings, dict):
                app_settings.update(updated)
            logging.debug(f"Saved hands-free state: {self.is_hands_free}")
        except Exception as e:
            logging.error(f"Error saving hands-free state: {e}")
        self._refresh_voice_processing_menu_state()

    def toggle_hands_free(self):
        """Toggle hands-free mode"""
        if self.hands_free_action.isChecked():
            self.enable_hands_free()
        else:
            self.disable_hands_free(clear_pending_restore=True)

