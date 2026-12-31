"""Agent event handlers for chat streaming, TTS player, audio, and actions."""
import logging
import sys
import time
import uuid

from PySide6.QtCore import QTimer as _QtQTimer
from PySide6 import QtWidgets

from distr.core.signals import signal_manager as _default_signal_manager


class _EventsQTimerProxy:
    """Resolve QTimer through distr.app.events when patched in unit tests."""

    def __call__(self, *args, **kwargs):
        ev_mod = sys.modules.get("distr.app.events")
        target = getattr(ev_mod, "QTimer", _QtQTimer) if ev_mod is not None else _QtQTimer
        if target is self:
            target = _QtQTimer
        return target(*args, **kwargs)

    def singleShot(self, *args, **kwargs):
        ev_mod = sys.modules.get("distr.app.events")
        target = getattr(ev_mod, "QTimer", _QtQTimer) if ev_mod is not None else _QtQTimer
        if target is self:
            target = _QtQTimer
        return target.singleShot(*args, **kwargs)


class _EventsSignalManagerProxy:
    """Resolve signal_manager through distr.app.events when patched in unit tests."""

    def __getattr__(self, name: str):
        ev_mod = sys.modules.get("distr.app.events")
        target = getattr(ev_mod, "signal_manager", _default_signal_manager) if ev_mod is not None else _default_signal_manager
        if target is self:
            target = _default_signal_manager
        return getattr(target, name)


QTimer = _EventsQTimerProxy()
signal_manager = _EventsSignalManagerProxy()

logger = logging.getLogger(__name__)


class EventsChatAudioMixin:
    def _force_oracle_idle_if_ptt_stale(self, reason: str) -> None:
        """Recover Oracle hook when ptt_active is stale.

        If hook is still `ptt_active` but the Oracle window no longer has an
        active hold-to-talk request, force the hook back to idle.
        """
        try:
            if not hasattr(self, 'oracle_window') or not self.oracle_window:
                return
            ow = self.oracle_window
            dispatcher = getattr(ow, '_event_dispatcher', None)
            if not dispatcher:
                return
            if dispatcher.get_current_hook() != "ptt_active":
                return

            hold_active = bool(getattr(ow, 'hold_to_talk_active', False))
            ptt_requested = bool(getattr(ow, 'ptt_requested', False))
            if hold_active or ptt_requested:
                return

            logger.warning("[EVENT QUEUE] Oracle hook stale on ptt_active; forcing idle (%s)", reason)
            dispatcher.force_idle(reason=reason)
        except Exception:
            logger.debug("[EVENT QUEUE] Failed stale-ptt idle recovery", exc_info=True)

    # ------------------------------------------------------------------
    # STT / dictation
    # ------------------------------------------------------------------

    def _evt_stt_dictation(self, event, data):
        if event == 'stt_ready':
            logger.info("[EVENT QUEUE] STT ready - PTT is now safe to use")
            signal_manager.stt_ready.emit()
        elif event == 'stt_capture_started':
            signal_manager.stt_capture_started.emit()
        elif event == 'stt_capture_stopped':
            signal_manager.stt_capture_stopped.emit()
        elif event == 'stt_hands_free_glow_on':
            signal_manager.stt_hands_free_glow_on.emit()
        elif event == 'stt_hands_free_glow_off':
            signal_manager.stt_hands_free_glow_off.emit()
        elif event == 'dictation_started':
            signal_manager.dictation_started.emit()
        elif event == 'dictation_stopped':
            signal_manager.dictation_stopped.emit()
        elif event == 'dictation_processing_started':
            signal_manager.dictation_processing_started.emit()
        elif event == 'dictation_processing_finished':
            signal_manager.dictation_processing_finished.emit()
        elif event == 'set_dictating':
            enabled = bool(data.get('enabled', False))
            self._send_command_to_agent('set_dictating', {'enabled': enabled})
        elif event == 'hands_free_mode_changed':
            enabled = bool(data.get('enabled', False))
            if data.get('dictation'):
                self._send_command_to_agent('set_hands_free', {'enabled': enabled, 'dictation': True})
            elif getattr(self, 'oracle_window', None):
                if enabled:
                    self.oracle_window.enable_hands_free()
                else:
                    self.oracle_window.disable_hands_free(clear_pending_restore=True)

    # ------------------------------------------------------------------
    # TTS / player
    # ------------------------------------------------------------------

    def _evt_tts_player(self, event, data):
        # Lazy-init TTS UI lifecycle state
        if not hasattr(self, '_tts_active_sessions'):
            self._tts_active_sessions = 0
        if not hasattr(self, '_tts_pending_non_interrupt_closes'):
            self._tts_pending_non_interrupt_closes = 0
        if not hasattr(self, '_tts_non_interrupt_fallback_timer'):
            self._tts_non_interrupt_fallback_timer = QTimer(self)
            self._tts_non_interrupt_fallback_timer.setSingleShot(True)
            self._tts_non_interrupt_fallback_timer.timeout.connect(self._on_tts_non_interrupt_fallback_timeout)
        if not hasattr(self, '_tts_player_generation'):
            self._tts_player_generation = 0
        if not hasattr(self, '_tts_current_playback_id'):
            self._tts_current_playback_id = None
        if not hasattr(self, '_tts_current_playback_source'):
            self._tts_current_playback_source = None
        if not hasattr(self, '_tts_interrupt_barrier_until'):
            self._tts_interrupt_barrier_until = 0.0
        if event == 'tts_started':
            source = data.get("source") if isinstance(data, dict) else None
            if source not in ("transport", "direct_desktop"):
                logger.info(
                    "[EVENT QUEUE] Ignoring unsupported tts_started source=%s",
                    source or "provider",
                )
                return

            playback_id = data.get("playback_id")
            if not playback_id:
                playback_id = f"provider-{uuid.uuid4()}"
                logger.info(
                    "[EVENT QUEUE] Using provisional playback id for %s tts_started",
                    source,
                )
            if (
                time.time() < self._tts_interrupt_barrier_until
                and self._tts_active_sessions <= 0
                and (
                    not data.get("playback_id")
                    or not getattr(self, "_tts_last_interrupted_playback_id", None)
                    or playback_id == self._tts_last_interrupted_playback_id
                )
            ):
                logger.warning(
                    "[EVENT QUEUE] Ignoring stale tts_started during interrupt barrier playback_id=%s",
                    playback_id,
                )
                return
            if playback_id == self._tts_current_playback_id:
                logger.debug("[EVENT QUEUE] Duplicate tts_started playback_id=%s", playback_id)
                return

            if (
                source == "transport"
                and getattr(self, '_tts_current_playback_source', None) == "direct_desktop"
            ):
                self._tts_current_playback_id = playback_id
                self._tts_current_playback_source = source
                logger.info(
                    "[EVENT QUEUE] Promoted provisional TTS playback to transport id=%s",
                    playback_id,
                )
                return

            # Dedup bursty duplicate starts only when they share the same playback_id
            # (or have no distinct transport playback_id). A genuinely new transport
            # playback_id (e.g. second response right after barge-in in continuous mode)
            # must always adopt the new playback_id so lip-sync levels are never dropped.
            dedup_key = ('tts_started',)
            now = time.time()
            last_time = self._event_dedup_cache.get(dedup_key, 0)
            player_visible = bool(
                hasattr(self, 'player_window') and self.player_window and self.player_window.isVisible()
            )
            if (
                now - last_time < 1.2
                and self._tts_active_sessions > 0
                and (not playback_id or playback_id == self._tts_current_playback_id)
            ):
                logger.debug(
                    "[EVENT QUEUE] Dedup: skipping duplicate tts_started (dt=%.3fs active_sessions=%d visible=%s)",
                    now - last_time,
                    self._tts_active_sessions,
                    player_visible,
                )
                return
            self._event_dedup_cache[dedup_key] = now
            self._tts_current_playback_id = playback_id
            self._tts_current_playback_source = source
            self._tts_active_sessions = 1
            self.last_tts_start_time = time.time()
            logger.info(
                "[EVENT QUEUE] tts_started: active_sessions=%d player_visible=%s",
                self._tts_active_sessions,
                player_visible,
            )
            self._set_oracle_talking(True, "tts_started")
            if not hasattr(self, '_player_safety_timer'):
                self._player_safety_timer = QTimer(self)
                self._player_safety_timer.setSingleShot(True)
                self._player_safety_timer.timeout.connect(self._on_player_safety_timeout)
            self._player_safety_timer.start(300000)
            self._tts_player_generation += 1
            player_generation = self._tts_player_generation
            if hasattr(self, 'oracle_window') and self.oracle_window:
                if hasattr(self.oracle_window, 'position_player_window'):
                    self.oracle_window.position_player_window()
            QTimer.singleShot(20, lambda gen=player_generation: self._emit_player_signal_if_tts_active(gen, "show"))
            QTimer.singleShot(20, lambda gen=player_generation: self._emit_player_signal_if_tts_active(gen, "play"))

        elif event == 'playback_finished':
            playback_id = data.get("playback_id") if isinstance(data, dict) else None
            if playback_id and playback_id != self._tts_current_playback_id:
                logger.warning(
                    "[EVENT QUEUE] Ignoring stale playback_finished id=%s current=%s",
                    playback_id,
                    self._tts_current_playback_id,
                )
                return
            logger.info("[EVENT QUEUE] Playback finished event received - closing player immediately")
            # playback_finished is authoritative end-of-utterance for normal paths
            self._tts_active_sessions = max(0, self._tts_active_sessions - 1)
            if self._tts_pending_non_interrupt_closes > 0:
                self._tts_pending_non_interrupt_closes = max(0, self._tts_pending_non_interrupt_closes - 1)
            logger.info(
                "[EVENT QUEUE] playback_finished: active_sessions=%d pending_non_interrupt=%d",
                self._tts_active_sessions,
                self._tts_pending_non_interrupt_closes,
            )
            if hasattr(self, '_player_safety_timer') and self._player_safety_timer.isActive():
                self._player_safety_timer.stop()
            if self._tts_active_sessions <= 0:
                self._tts_current_playback_id = None
                self._tts_current_playback_source = None
                self._tts_player_generation += 1
            # Important: do NOT cancel fallback if there are still pending non-interrupt
            # closes (multi-utterance/subagent bursts may emit fewer playback_finished events).
            if self._tts_pending_non_interrupt_closes <= 0:
                if hasattr(self, '_tts_non_interrupt_fallback_timer') and self._tts_non_interrupt_fallback_timer.isActive():
                    self._tts_non_interrupt_fallback_timer.stop()
            else:
                if hasattr(self, '_tts_non_interrupt_fallback_timer'):
                    self._tts_non_interrupt_fallback_timer.start(2500)
            self._close_player_if_tts_complete("playback_finished")

        elif event == 'read_aloud_finished':
            # A deliberate read-aloud (About "Read about") finished. It never goes
            # through the player window, so the caller's button needs this to reset.
            logger.info("[EVENT QUEUE] Read-aloud finished")
            signal_manager.read_aloud_finished.emit()

        elif event == 'tts_stopped':
            duration = data.get('duration', 0.0)
            logger.info(f"[EVENT QUEUE] TTS stopped event received, duration: {duration}")
            interrupted = bool(data.get('interrupted', False))
            logger.info(
                "[EVENT QUEUE] tts_stopped details: interrupted=%s active_sessions=%d",
                interrupted,
                self._tts_active_sessions,
            )
            # Dedup all bursty tts_stopped events (interrupt and non-interrupt).
            # We round duration to reduce float jitter while still distinguishing
            # genuinely different utterances.
            # An explicit interrupt and the provider/transport cleanup it
            # triggers can report the same zero-duration stop with different
            # ``interrupted`` flags. Treat that burst as one terminal event.
            # Otherwise the player generation advances more than once and a
            # late callback can reopen or flicker the player.
            normalized_duration = round(float(duration or 0.0), 1)
            dedup_key = (
                ('tts_stopped', 'zero')
                if normalized_duration <= 0.0
                else ('tts_stopped', interrupted, normalized_duration)
            )
            now = time.time()

            # A provider's zero-duration completion is not authoritative
            # while transport playback is active. Do not put it in the
            # deduplication cache: a real interruption may arrive immediately
            # afterwards and must still close the player.
            if duration <= 0.0 and not interrupted and self._tts_active_sessions > 0:
                logger.warning(
                    "[EVENT QUEUE] Ignoring zero-duration tts_stopped while playback is active "
                    "(active_sessions=%d). Waiting for playback_finished or safety fallback.",
                    self._tts_active_sessions,
                )
                return

            last_time = self._event_dedup_cache.get(dedup_key, 0)
            if now - last_time < 0.6:
                logger.debug(
                    "[EVENT QUEUE] Dedup: skipping duplicate tts_stopped interrupted=%s duration=%.3f",
                    interrupted,
                    float(duration or 0.0),
                )
                return
            self._event_dedup_cache[dedup_key] = now

            # Interrupt stops are authoritative. Zero-duration non-interrupt
            # stops only close the player when no active playback session exists;
            # otherwise they can race ahead of audio and make TTS look silent.
            if interrupted or duration <= 0.0:
                logger.info("[EVENT QUEUE] TTS interrupted (duration <= 0), closing player immediately")
                self._tts_interrupt_barrier_until = time.time() + 0.5
                self._tts_last_interrupted_playback_id = data.get("playback_id") or self._tts_current_playback_id
                self._tts_active_sessions = 0
                self._tts_pending_non_interrupt_closes = 0
                self._tts_current_playback_id = None
                self._tts_current_playback_source = None
                self._tts_player_generation += 1
                if hasattr(self, '_player_safety_timer') and self._player_safety_timer.isActive():
                    self._player_safety_timer.stop()
                if hasattr(self, '_tts_non_interrupt_fallback_timer') and self._tts_non_interrupt_fallback_timer.isActive():
                    self._tts_non_interrupt_fallback_timer.stop()
                self._close_player_if_tts_complete("tts_stopped interrupt")
            else:
                # Provider synthesis completion is not playback completion.
                # The correlated transport playback_finished event is the sole
                # normal authority, avoiding cross-producer queue reordering.
                if (
                    not data.get("playback_id")
                    and getattr(self, '_tts_current_playback_source', None) != "direct_desktop"
                ):
                    logger.debug(
                        "[EVENT QUEUE] Ignoring uncorrelated provider tts_stopped duration=%.3f",
                        float(duration or 0.0),
                    )
                    return
                # Normal non-interrupt stop: playback may still be draining.
                if self._tts_active_sessions <= 0:
                    logger.warning(
                        "[EVENT QUEUE] Non-interrupt tts_stopped with no confirmed transport playback "
                        "(duration=%.3f). Player was not opened; ignoring close.",
                        float(duration or 0.0),
                    )
                    return
                # Track this utterance as awaiting playback_finished, but keep a
                # duration-aware fallback for transports that never emit it.
                self._tts_pending_non_interrupt_closes += 1
                fallback_ms = int(max(3000, min(90000, (float(duration) * 1000.0) + 1500.0)))
                if hasattr(self, '_tts_non_interrupt_fallback_timer'):
                    self._tts_non_interrupt_fallback_timer.start(fallback_ms)
                logger.info(
                    "[EVENT QUEUE] Non-interrupt tts_stopped received; waiting for playback_finished (fallback=%dms active_sessions=%d pending=%d)",
                    fallback_ms,
                    self._tts_active_sessions,
                    self._tts_pending_non_interrupt_closes,
                )

        elif event == 'tts_error':
            self._set_oracle_talking(False, "tts_error")
            provider = data.get('provider', 'TTS')
            error_type = data.get('error_type', 'unknown')
            message = data.get('message', 'An error occurred with the TTS service')
            now = time.time()
            last_key = getattr(self, '_last_tts_error_key', None)
            last_at = getattr(self, '_last_tts_error_at', 0.0)
            error_key = (provider, error_type, message)
            is_duplicate = error_key == last_key and now - last_at < 60.0
            self._last_tts_error_key = error_key
            self._last_tts_error_at = now
            if is_duplicate:
                logger.debug(f"[EVENT QUEUE] Suppressed duplicate {provider} TTS error ({error_type})")
                return
            logger.warning(f"[EVENT QUEUE] {provider} TTS unavailable ({error_type}): {message}")
            msg_box = QtWidgets.QMessageBox()
            msg_box.setIcon(QtWidgets.QMessageBox.Icon.Warning)
            msg_box.setWindowTitle(f"{provider} TTS Error")
            msg_box.setText(message)
            msg_box.setStandardButtons(QtWidgets.QMessageBox.StandardButton.Ok)
            msg_box.setStyleSheet("""
                QMessageBox { background-color: #343541; color: #ececf1; }
                QMessageBox QLabel { color: #ececf1; font-size: 14px; }
                QMessageBox QPushButton {
                    background-color: #007bff; color: white; border: none;
                    padding: 10px 20px; border-radius: 4px; font-weight: bold;
                    font-size: 14px; min-width: 100px;
                }
                QMessageBox QPushButton:hover { background-color: #0069d9; }
            """)
            msg_box.show()
            if error_type == 'quota_exceeded':
                logger.info(f"[EVENT QUEUE] Quota exceeded for {provider} - switching to Kokoro automatically")
                self._handle_quota_exceeded_fallback()

    def _on_player_safety_timeout(self):
        """Fallback: hide player if playback_finished was never received (e.g. agent crash)."""
        self._tts_active_sessions = 0
        if hasattr(self, '_tts_player_generation'):
            self._tts_player_generation += 1
        if hasattr(self, 'player_window') and self.player_window and self._player_is_on_screen():
            logger.warning("[EVENT QUEUE] Player safety timeout (5 min) - hiding player (playback_finished never received)")
            self._hide_player_window_immediate("player_safety_timeout")

    def _on_tts_non_interrupt_fallback_timeout(self):
        """Fallback close for missing playback_finished on non-interrupt utterances."""
        if self._tts_pending_non_interrupt_closes <= 0:
            return

        self._tts_pending_non_interrupt_closes = max(0, self._tts_pending_non_interrupt_closes - 1)
        if self._tts_active_sessions > 0:
            self._tts_active_sessions = max(0, self._tts_active_sessions - 1)
        if self._tts_active_sessions <= 0 and hasattr(self, '_tts_player_generation'):
            self._tts_player_generation += 1
        logger.warning(
            "[EVENT QUEUE] Missing playback_finished after non-interrupt tts_stopped - fallback closing one session (active=%d pending=%d)",
            self._tts_active_sessions,
            self._tts_pending_non_interrupt_closes,
        )
        self._close_player_if_tts_complete("tts_non_interrupt_fallback")
        if self._tts_pending_non_interrupt_closes > 0 and hasattr(self, '_tts_non_interrupt_fallback_timer'):
            # Drain additional missing completions conservatively.
            self._tts_non_interrupt_fallback_timer.start(2500)

    def _evt_tts_level(self, data: dict) -> None:
        """Drive the player's waveform and avatar lip-sync from the TTS output RMS tap."""
        if not isinstance(data, dict):
            return
        levels = data.get('levels')
        if not levels:
            return
        incoming_pid = data.get('playback_id')
        interrupted_pid = getattr(self, '_tts_last_interrupted_playback_id', None)
        if incoming_pid and interrupted_pid and incoming_pid == interrupted_pid:
            return
        has_audible = False
        try:
            has_audible = any(float(v) >= 0.035 for v in levels)
        except Exception:
            has_audible = False
        current_pid = getattr(self, '_tts_current_playback_id', None)
        if getattr(self, '_tts_active_sessions', 0) <= 0:
            # Self-heal if a new response's audible audio arrives after a barge-in race
            # where tts_started was dropped or preceded by a late stop from the prior turn.
            if incoming_pid and has_audible:
                self._tts_current_playback_id = incoming_pid
                self._tts_active_sessions = 1
                self._set_oracle_talking(True, "tts_level_recover")
            else:
                return
        elif incoming_pid and incoming_pid != current_pid:
            if has_audible:
                self._tts_current_playback_id = incoming_pid
                self._set_oracle_talking(True, "tts_level_playback_switch")
            else:
                return
        bands = data.get('bands')
        hop_ms = int(data.get('hop_ms', 20) or 20)

        oracle = getattr(self, 'oracle_window', None)
        # Re-assert talking hook if lip-sync is enabled for this skin but dropped out mid-utterance
        lip_sync = getattr(oracle, '_lip_sync', None) if oracle is not None else None
        if lip_sync is not None and getattr(lip_sync, 'enabled', False) and not getattr(lip_sync, 'is_active', False):
            if has_audible:
                self._set_oracle_talking(True, "tts_level_resync")
        push_tts = getattr(oracle, 'push_tts_levels', None) if oracle is not None else None
        if callable(push_tts):
            timing = {'play_at': data['play_at']} if 'play_at' in data else {}
            push_tts(levels, bands=bands, hop_ms=hop_ms, **timing)

        player = getattr(self, 'player_window', None)
        wave = getattr(player, 'voice_wave', None) if player is not None else None
        if wave is None or not callable(getattr(wave, 'push_levels', None)):
            return
        if bands:
            wave.push_levels(levels, bands)
        else:
            wave.push_levels(levels)

    def _emit_player_signal_if_tts_active(self, generation: int, action: str):
        """Drop delayed player callbacks once playback has already ended."""
        if generation != getattr(self, '_tts_player_generation', 0) or getattr(self, '_tts_active_sessions', 0) <= 0:
            logger.debug(
                "[EVENT QUEUE] Dropped stale player_%s callback (generation=%s current=%s active=%s)",
                action,
                generation,
                getattr(self, '_tts_player_generation', 0),
                getattr(self, '_tts_active_sessions', 0),
            )
            return
        oracle = getattr(self, 'oracle_window', None)
        oracle_visible = getattr(oracle, 'oracle_visible', None) if oracle is not None else None
        if oracle is not None and oracle_visible is None:
            oracle_visible = oracle.isVisible()
        if oracle is not None and not bool(oracle_visible):
            logger.info(
                "[EVENT QUEUE] Suppressed player_%s because the Oracle/avatar is hidden",
                action,
            )
            return
        wants_player = self._skin_wants_voice_player()
        logger.debug(
            "[EVENT QUEUE] player_%s gate: wants=%s skin=%s",
            action,
            wants_player,
            getattr(getattr(getattr(self, 'oracle_window', None), '_skin_config', None), 'name', '?'),
        )
        if not wants_player:
            logger.warning(
                "[EVENT QUEUE] Suppressed player_%s: the active skin has the voice player switched off",
                action,
            )
            return
        if action == "show":
            signal_manager.show_player_window.emit()
        elif action == "play":
            signal_manager.player_play.emit()

    def _show_player_now(self, reason: str) -> None:
        """Open the pill immediately for an utterance that is already playing."""
        oracle = getattr(self, 'oracle_window', None)
        if oracle is not None:
            position = getattr(oracle, 'position_player_window', None)
            if callable(position):
                position()
            visible = getattr(oracle, 'oracle_visible', None)
            if visible is None:
                visible = oracle.isVisible()
            if not bool(visible):
                logger.info("[EVENT QUEUE] Not opening player (%s): avatar hidden", reason)
                return
        signal_manager.show_player_window.emit()
        signal_manager.player_play.emit()
        logger.info("[EVENT QUEUE] Opened player mid-utterance (%s)", reason)

    def _on_skin_config_updated_live(self, skin_folder: str) -> None:
        """Apply the skin's voice-player switch to a reply already playing.

        Toggling the switch in Settings > Skins takes effect immediately: on
        while the oracle is speaking opens the pill for that same utterance, off
        closes it rather than leaving it up until playback ends.
        """
        if getattr(self, '_tts_active_sessions', 0) <= 0:
            return
        wants = self._skin_wants_voice_player()
        on_screen = self._player_is_on_screen()
        if wants and not on_screen:
            self._show_player_now("skin_voice_player_on")
        elif not wants and on_screen:
            self._hide_player_window_immediate("skin_voice_player_off")
        else:
            logger.debug(
                "[EVENT QUEUE] Voice player switch changed mid-utterance (wants=%s visible=%s): nothing to do",
                wants,
                on_screen,
            )

    def _skin_wants_voice_player(self) -> bool:
        """True when the active skin opted in to the voice player pill.

        Per-skin switch, stored as ``events.tts_response.show_player`` in the
        skin config and exposed next to the other switches in Settings > Skins.
        Defaults to off: only the skins that ask for it show the pill.
        """
        oracle = getattr(self, 'oracle_window', None)
        config = getattr(oracle, '_skin_config', None) if oracle is not None else None
        if config is None:
            # No skin loaded yet: keep the player available rather than losing it.
            return True
        events = getattr(config, 'events', None) or {}
        response = events.get('tts_response') or events.get('talking')
        if response is None:
            return False
        return bool(getattr(response, 'show_player', False))

    def _set_oracle_talking(self, active: bool, reason: str) -> None:
        """Keep the avatar talking state aligned with audible TTS playback."""
        oracle = getattr(self, 'oracle_window', None)
        if oracle is None:
            return
        set_hidden_tts_active = getattr(oracle, 'set_hidden_tts_active', None)
        if callable(set_hidden_tts_active):
            set_hidden_tts_active(active)
        dispatcher = getattr(oracle, '_event_dispatcher', None)
        if dispatcher is None:
            return
        if active:
            oracle_visible = getattr(oracle, 'oracle_visible', None)
            if oracle_visible is None:
                oracle_visible = oracle.isVisible()
            if not bool(oracle_visible):
                logger.info("[EVENT QUEUE] Suppressed talking state because the Oracle/avatar is hidden")
                return
            dispatcher.fire_hook("talking", trigger=f"events:{reason}")
            return
        dispatcher.revert_hook("talking", trigger=f"events:{reason}")
        reset_lip_sync = getattr(oracle, 'reset_lip_sync', None)
        if callable(reset_lip_sync):
            reset_lip_sync()
        bubble = getattr(oracle, '_chat_bubble', None)
        if bubble is not None:
            bubble.hide_bubble()

    def _player_is_on_screen(self) -> bool:
        """True when the desktop player is visible or stuck in a fade-out."""
        player = getattr(self, 'player_window', None)
        if not player:
            return False
        if hasattr(player, 'is_on_screen'):
            return bool(player.is_on_screen())
        return bool(player.isVisible())

    def _hide_player_window_immediate(self, reason: str) -> None:
        """Hide the desktop player without fade guards."""
        player = getattr(self, 'player_window', None)
        if player and hasattr(player, 'hide_window_immediate'):
            player.hide_window_immediate()
        else:
            signal_manager.player_stop.emit()
            signal_manager.emit_hide_player_window()
        logger.info("[EVENT QUEUE] Hid player window (%s)", reason)

    def _close_player_if_tts_complete(self, reason: str):
        """Close player when no active TTS sessions remain."""
        player_on_screen = self._player_is_on_screen()
        if self._tts_active_sessions != 0:
            if not player_on_screen:
                return
            logger.warning(
                "[EVENT QUEUE] Force-closing visible player with active_sessions=%d (%s)",
                self._tts_active_sessions,
                reason,
            )
            self._tts_active_sessions = 0
            self._tts_pending_non_interrupt_closes = 0
        if player_on_screen:
            self._hide_player_window_immediate(reason)
        else:
            logger.info("[EVENT QUEUE] Player not on screen (%s)", reason)

        self._set_oracle_talking(False, reason)

        # Defensive: if oracle is still in 'thinking' after playback is done
        # AND no agent turn/tool chain is still actively running, force it back
        # to idle so skin state cannot stick. During a pre-tool voice ack,
        # _agent_turn_active is True and the Oracle must stay in 'thinking'.
        try:
            if hasattr(self, 'oracle_window') and self.oracle_window and hasattr(self.oracle_window, '_event_dispatcher'):
                dispatcher = self.oracle_window._event_dispatcher
                if (
                    dispatcher
                    and dispatcher.get_current_hook() == "thinking"
                    and not getattr(self, "_agent_turn_active", False)
                ):
                    dispatcher.force_idle("events:player_close_thinking_guard")
                self._force_oracle_idle_if_ptt_stale(f"player_close:{reason}")
        except Exception:
            logger.debug("[EVENT QUEUE] Failed to apply idle-reset guard after %s", reason, exc_info=True)

    # ------------------------------------------------------------------
    # Voice listening state
    # ------------------------------------------------------------------

    def _evt_voice_listening(self, data):
        raw = data.get('enabled', True) if isinstance(data, dict) else True
        enabled = raw.strip().lower() in ('true', '1', 'yes', 'on') if isinstance(raw, str) else bool(raw)
        logger.info(f"[EVENT QUEUE] Received voice_set_is_listening event: {enabled}")
        if hasattr(self, 'oracle_window') and self.oracle_window:
            # Agent already transitioned; sync UI + persisted state without echoing set_listening back.
            if enabled:
                self.oracle_window.enable_tray(notify_agent=False)
            else:
                self.oracle_window.disable_tray(notify_agent=False)
        else:
            logger.warning("[EVENT QUEUE] valid oracle_window not found, cannot update UI")

    # ------------------------------------------------------------------
    # Oracle
    # ------------------------------------------------------------------

    def _evt_oracle(self, event, data):
        if event == 'oracle_change':
            filename = data.get('filename')
            if filename:
                from distr.core.services.settings_service import update_oracle_skin
                update_oracle_skin(filename)
            else:
                logger.warning(f"[EVENT QUEUE] oracle_change event missing filename: {data}")
        elif event == 'change_oracle':
            signal_manager.change_oracle.emit()
        elif event == 'change_oracle_previous':
            signal_manager.change_oracle_previous.emit()
        elif event == 'hide_oracle':
            signal_manager.hide_oracle.emit()
        elif event == 'show_oracle':
            signal_manager.show_oracle.emit()

    # ------------------------------------------------------------------
    # Chat lifecycle
    # ------------------------------------------------------------------

    def _evt_chat_lifecycle(self, event, data):
        if event == 'chat_created':
            signal_manager.chat_created.emit(data.get('chat_id'))
        elif event == 'chat_updated':
            signal_manager.chat_updated.emit(data.get('chat_id'))
        elif event == 'chat_deleted':
            signal_manager.chat_deleted.emit(data.get('chat_id'))
        elif event == 'current_chat_changed':
            chat_id = data.get('chat_id')
            try:
                self._suppress_current_chat_relay = True
                signal_manager.current_chat_changed.emit(chat_id)
            finally:
                self._suppress_current_chat_relay = False
        elif event == 'model_hot_reload':
            provider = data.get('provider', 'OpenAI')
            model_name = data.get('model_name', '')
            chat_id = data.get('chat_id')
            logger.info(f"[EVENT QUEUE] Received model_hot_reload from agent: provider={provider}, model_name={model_name}, chat_id={chat_id}")
            self._send_command_to_agent('hot_swap_llm', {
                'provider': provider or 'Ollama',
                'model_name': model_name or '',
                'chat_id': chat_id,
            })
        elif event == 'load_chat':
            logger.info(f"[EVENT QUEUE] Received load_chat event: {data.get('chat_id')} (web chat uses API; no GUI to load)")

    # ------------------------------------------------------------------
    # Chat stream
    # ------------------------------------------------------------------

    def _evt_chat_stream(self, event, data):
        if event == 'chat_stream_started':
            # Dedup: reset finished flag when a new stream starts
            self._last_stream_finished_chat_id = None
            self._agent_turn_active = True
            signal_manager.chat_stream_started.emit(data.get('chat_id'))
        elif event == 'chat_stream_token':
            signal_manager.chat_stream_token.emit(data.get('token'))
        elif event == 'chat_stream_finished':
            self._agent_turn_active = False
            chat_id = data.get('chat_id')
            response_text = data.get('response_text')
            self._last_stream_response_text = response_text
            cleanup_only = response_text == '' and getattr(self, '_web_stream_chat_id', None) is None
            # Do not time-dedupe stream_finished: interrupt cleanup often fires within 2s of
            # normal completion; dropping it leaves the web UI stuck on the streaming bubble.
            signal_manager.chat_stream_finished.emit(chat_id)
            if cleanup_only:
                logger.debug(
                    "[EVENT QUEUE] Stream cleanup finished with no active web stream; "
                    "skipping Oracle/backend side effects (chat_id=%s)",
                    chat_id,
                )
                return
            try:
                from distr.core.kanban.ticket_context_notes import maybe_capture_orchestrator_turn

                maybe_capture_orchestrator_turn(chat_id, response_text)
            except Exception:
                pass
            self._force_oracle_idle_if_ptt_stale("chat_stream_finished")
        elif event == 'transcription_progress':
            _tcid = data.get('chat_id')
            if _tcid is None:
                return
            signal_manager.transcription_progress.emit(
                int(_tcid),
                data.get('status_text') or '',
                bool(data.get('done')),
                bool(data.get('clear_live_preview')),
                bool(data.get('discard_live_preview')),
            )
        elif event == 'chat_stream_error':
            self._agent_turn_active = False
            error = data.get('error')
            chat_id = data.get('chat_id')
            signal_manager.chat_stream_error.emit(error)
        elif event == 'typing_indicator_changed':
            show = data.get('show')
            self._agent_turn_active = bool(show)
            # Dedup: skip duplicate typing_indicator_changed with same value within 1s
            dedup_key = ('typing_indicator_changed', show)
            now = time.time()
            last_time = self._event_dedup_cache.get(dedup_key, 0)
            if now - last_time < 1.0:
                logger.debug("[EVENT QUEUE] Dedup: skipping duplicate typing_indicator_changed show=%s", show)
                return
            self._event_dedup_cache[dedup_key] = now
            signal_manager.typing_indicator_changed.emit(show)
            # Also stop the Telegram typing loop when typing indicator is turned off
            if not show and hasattr(self, 'telegram_manager') and self.telegram_manager:
                try:
                    self.telegram_manager._stop_typing_loop()
                except Exception:
                    pass
        elif event == 'tool_executed':
            try:
                signal_manager.tool_executed.emit(data)
            except Exception:
                logger.debug("tool_executed relay failed", exc_info=True)
        elif event == 'chat_message_added':
            signal_manager.chat_message_added.emit(
                data.get('chat_id'),
                data.get('role'),
                data.get('content'),
                data.get('chat_row_id'),
            )

    # ------------------------------------------------------------------
    # Actions (recording, playback, naming)
    # ------------------------------------------------------------------

    def _evt_actions(self, event, data):
        if event == 'action_created':
            action_id = data.get('id')
            title = data.get('title', '')
            logger.info(f"[EVENT QUEUE] Received action_created event: id={action_id}, title='{title}'")
            signal_manager.action_created.emit(action_id)
            try:
                from distr.gui.web.workflow_events import increment_workflow_updated
                increment_workflow_updated()
            except Exception:
                pass
        elif event == 'start_action_recording':
            from distr.core.actions.ipc_ack import write_ack
            ack_id = data.get('ack_id')
            rh = getattr(self, 'recorder_host', None)
            if rh and hasattr(rh, 'is_recording_active') and rh.is_recording_active():
                write_ack(ack_id, {'ok': False, 'message': 'Already recording. Stop the current recording first.'})
                return
            action_id = data.get('action_id')
            title = (data.get('title') or '').strip()
            if action_id:
                signal_manager.start_action_recording_with_id.emit(action_id)
            elif title:
                signal_manager.start_action_recording_with_title.emit(title)
            else:
                signal_manager.start_action_recording.emit()
            write_ack(ack_id, {'ok': True, 'title': title, 'message': f"Recording starting for '{title}'." if title else 'Recording starting.'})
        elif event == 'stop_action_recording':
            from distr.core.actions.ipc_ack import write_ack
            ack_id = data.get('ack_id')
            rh = getattr(self, 'recorder_host', None)
            if rh and hasattr(rh, 'is_recording_active') and not rh.is_recording_active():
                write_ack(ack_id, {'ok': False, 'message': 'No recording is currently active.'})
                return
            signal_manager.stop_action_recording.emit()
            write_ack(ack_id, {'ok': True, 'message': 'Recording stopped.'})
        elif event == 'play_action_by_id':
            from distr.core.actions.ipc_ack import write_ack
            ack_id = data.get('ack_id')
            action_id = data.get('action_id')
            if hasattr(self, 'action_playback_service') and self.action_playback_service:
                if action_id is not None:
                    self.action_playback_service.play_action_by_id(int(action_id))
                elif data.get('action_name'):
                    self.action_playback_service.play_action_by_name(data.get('action_name'))
                st = self.action_playback_service.get_playback_state() if hasattr(self.action_playback_service, 'get_playback_state') else {}
                write_ack(ack_id, {'ok': bool(st.get('playing', True)), 'state': st})
            else:
                logger.error("[EVENT QUEUE] Action playback service not available")
                write_ack(ack_id, {'ok': False, 'message': 'Action playback service is not available.'})
        elif event == 'play_action_by_name':
            action_name = data.get('action_name')
            if hasattr(self, 'action_playback_service') and self.action_playback_service:
                self.action_playback_service.play_action_by_name(action_name)
            else:
                logger.error("[EVENT QUEUE] Action playback service not available")
        elif event == 'stop_action':
            from distr.core.actions.ipc_ack import write_ack
            ack_id = data.get('ack_id')
            if hasattr(self, 'action_playback_service') and self.action_playback_service:
                self.action_playback_service.stop_action()
                write_ack(ack_id, {'ok': True, 'message': 'Stopped action.'})
            else:
                logger.error("[EVENT QUEUE] Action playback service not available")
                write_ack(ack_id, {'ok': False, 'message': 'Action playback service is not available.'})
        elif event == 'send_text_input':
            text = data.get('text', '')
            logger.info(f"[EVENT QUEUE] Received send_text_input event: {text[:50]}...")
            signal_manager.send_text_input.emit(text, False, None, None)
        elif event == 'speak_text_directly':
            text = data.get('text', '')
            logger.info(f"[EVENT QUEUE] Received speak_text_directly event: {text}")
            if str(data.get("speech_source") or "").startswith("background:"):
                try:
                    from distr.core.spoken_run_updates import note_background_text
                    note_background_text(text)
                except Exception:
                    pass
            if str(data.get("speech_source") or "").startswith("background:") and not data.get("_turn_gate_released"):
                from distr.core.speech_turn_gate import submit_background
                submit_background(self, data)
            elif data.get("_arbiter_delivered"):
                self._send_command_to_agent('speak_text_directly', data)
            else:
                from distr.core.turn_runtime.arbiter import submit_speech as submit_arbiter_speech
                submit_arbiter_speech(self, data)
        elif event == 'speak_on_desktop':
            text = data.get('text', '')
            logger.info(f"[EVENT QUEUE] Received speak_on_desktop event: {text}")
            signal_manager.speak_text_directly.emit(text)
        elif event == 'transcription_for_action_name':
            text = data.get('text', '').strip()
            if hasattr(self, 'recorder_host') and self.recorder_host:
                waiting_id = getattr(self.recorder_host, 'waiting_for_action_name_id', None)
                if waiting_id and text:
                    logger.info(f"[EVENT QUEUE] Using transcription '{text}' as name for action {waiting_id}")
                    signal_manager.set_action_name.emit(waiting_id, text)
                    return
        elif event == 'set_action_name':
            action_id = data.get('action_id')
            name = data.get('name', '')
            if action_id and name:
                signal_manager.set_action_name.emit(action_id, name)

    # ------------------------------------------------------------------
    # Workflow feedback events
    # ------------------------------------------------------------------

    def _evt_step_waiting_for_feedback(self, data):
        """Handle a step entering the waiting-for-feedback state.

        Emits the ``step_waiting_for_feedback`` signal so the main agent
        (TTS / voice) can speak the result to the user and gather input.
        """
        step_id = data.get('step_id')
        workflow_id = data.get('workflow_id')
        run_id = data.get('run_id')
        result = data.get('result', '')

        if step_id is None or workflow_id is None or run_id is None:
            logger.warning(
                "step_waiting_for_feedback event missing required fields: %s", data,
            )
            return

        try:
            signal_manager.step_waiting_for_feedback.emit(
                step_id, workflow_id, run_id, result,
            )
            logger.info(
                "[EVENT QUEUE] Emitted step_waiting_for_feedback for step %d, "
                "workflow %d, run %d",
                step_id, workflow_id, run_id,
            )
        except Exception as e:
            logger.error(
                "Failed to emit step_waiting_for_feedback: %s", e, exc_info=True,
            )

