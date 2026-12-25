"""Agent event handlers for mouse screen queries and confirmation dialogs."""
import logging
import os
import re
import tempfile
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6 import QtWidgets

from distr.core.signals import signal_manager
from distr.core.runtime_lifecycle import append_runtime_event
from distr.core.dock_app import check_dock_activation_request
from distr.core.settings import load_settings_from_db, save_settings_to_db
from distr.core.integrations.telegram.response_format import (
    determine_response_format,
    load_response_format_settings,
)
from distr.core.human_engagement import (
    EngagementAttachment,
    EngagementIntent,
    HumanEngagementService,
    is_low_value_status_text,
    record_remote_reply_context,
)

logger = logging.getLogger(__name__)


class EventsConfirmationsMixin:
    # ------------------------------------------------------------------
    # Mouse screen info
    # ------------------------------------------------------------------

    def _evt_get_mouse_screen(self):
        logger.info("[EVENT QUEUE] Received get_current_mouse_screen request from agent")
        screen_info = self.get_current_mouse_screen_info()
        if screen_info:
            try:
                self.agent_event_queue.put(('current_mouse_screen_response', screen_info), block=False)
            except Exception as e:
                logger.error(f"[EVENT QUEUE] Failed to send screen info response: {e}")
        else:
            logger.warning("[EVENT QUEUE] Could not get current mouse screen info")

    # ------------------------------------------------------------------
    # File operation confirmation
    # ------------------------------------------------------------------

    def _evt_file_operation_confirmation(self, data):
        confirmation_id = data.get('confirmation_id')
        plan = data.get('plan')
        operation_type = data.get('operation_type', 'UNKNOWN')
        source_path = data.get('source_path', '')

        logger.info(f"[EVENT QUEUE] File operation confirmation: {operation_type} on {source_path} (ID: {confirmation_id})")

        if not (plan and confirmation_id):
            logger.warning("[EVENT QUEUE] Invalid file operation confirmation request: missing plan or confirmation_id")
            return

        agent_command_queue_ref = getattr(self, 'agent_command_queue', None)
        confirmation_results_dict_ref = getattr(self, 'confirmation_results_dict', None)

        def show_confirmation_dialog():
            confirmed = False
            command_queue_sent = False
            try:
                from distr.gui.dialogs.file_operation import confirm_file_operations_with_plan
                try:
                    confirmed = confirm_file_operations_with_plan(
                        plan,
                        require_confirmation_phrase=True,
                        confirmation_phrase="confirm file changes",
                        parent_window=getattr(self, 'oracle_window', None),
                    )
                    logger.info(f"[EVENT QUEUE] ✅ File operation confirmation result: {confirmed} (ID: {confirmation_id})")
                except (KeyboardInterrupt, SystemExit):
                    confirmed = False
                    raise
                except Exception as e:
                    logger.error(f"[EVENT QUEUE] ❌ Error in confirmation dialog: {e}", exc_info=True)
                    confirmed = False
            except Exception as e:
                logger.error(f"[EVENT QUEUE] ❌ Error importing confirmation dialog: {e}", exc_info=True)
                confirmed = False

            # Send via command queue (primary)
            for attempt in range(3):
                try:
                    if agent_command_queue_ref:
                        agent_command_queue_ref.put(('file_operation_confirmation_response', {
                            'confirmation_id': confirmation_id, 'confirmed': confirmed,
                        }), block=False)
                        command_queue_sent = True
                        logger.info(f"[EVENT QUEUE] ✅ Sent confirmation via command_queue: confirmed={confirmed} (ID: {confirmation_id})")
                        break
                except Exception as e:
                    if attempt == 2:
                        logger.error(f"[EVENT QUEUE] ❌ Failed to send confirmation after 3 attempts: {e}")
                    else:
                        time.sleep(0.1)

            # Also store in shared dict (secondary)
            try:
                if confirmation_results_dict_ref is not None:
                    confirmation_results_dict_ref[confirmation_id] = {
                        'confirmed': confirmed, 'dont_show_again': False,
                    }
            except (BrokenPipeError, OSError, ConnectionError) as e:
                logger.warning(f"[EVENT QUEUE] Manager connection broken: {e}")
            except Exception as e:
                logger.warning(f"[EVENT QUEUE] Failed to store in confirmation_results_dict: {e}")

            if not command_queue_sent:
                logger.error("[EVENT QUEUE] CRITICAL: Failed to send confirmation via both mechanisms!")

        def safe_show():
            try:
                show_confirmation_dialog()
            except (SystemExit, KeyboardInterrupt):
                raise
            except BaseException as e:
                logger.critical(f"[EVENT QUEUE] OUTER SAFETY: {e}", exc_info=True)
                try:
                    if agent_command_queue_ref:
                        agent_command_queue_ref.put(('file_operation_confirmation_response', {
                            'confirmation_id': confirmation_id, 'confirmed': False,
                        }), block=False)
                except Exception:
                    pass

        try:
            QTimer.singleShot(10, safe_show)
        except Exception as e:
            logger.critical(f"[EVENT QUEUE] ❌ Failed to schedule dialog: {e}", exc_info=True)
            try:
                if agent_command_queue_ref:
                    agent_command_queue_ref.put(('file_operation_confirmation_response', {
                        'confirmation_id': confirmation_id, 'confirmed': False,
                    }), block=False)
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Rename preview
    # ------------------------------------------------------------------

    def _evt_rename_preview(self, data):
        renames = data.get('renames', [])
        confirmation_id = data.get('confirmation_id')

        if not (renames and confirmation_id):
            logger.warning("[EVENT QUEUE] Invalid rename preview request: missing renames or confirmation_id")
            return

        agent_command_queue_ref = getattr(self, 'agent_command_queue', None)
        confirmation_results_dict_ref = getattr(self, 'confirmation_results_dict', None)

        def show_rename_preview_dialog():
            confirmed = False
            try:
                from distr.gui.dialogs.rename_preview import show_rename_preview
                confirmed = show_rename_preview(
                    renames,
                    parent=getattr(self, 'oracle_window', None),
                    title=f"Preview {len(renames)} Rename(s)",
                )
                logger.info(f"[EVENT QUEUE] Rename preview result: {confirmed}")
            except Exception as e:
                logger.error(f"[EVENT QUEUE] Error showing rename preview dialog: {e}", exc_info=True)

            try:
                if agent_command_queue_ref:
                    agent_command_queue_ref.put(('rename_preview_response', {
                        'confirmation_id': confirmation_id, 'confirmed': confirmed,
                    }), block=False)
            except Exception as e:
                logger.error(f"[EVENT QUEUE] Failed to send rename preview result: {e}")

            try:
                if confirmation_results_dict_ref is not None:
                    confirmation_results_dict_ref[confirmation_id] = {'confirmed': confirmed}
            except Exception as e:
                logger.warning(f"[EVENT QUEUE] Failed to store in confirmation_results_dict: {e}")

        QTimer.singleShot(10, show_rename_preview_dialog)

    # ------------------------------------------------------------------
    # Quota exceeded fallback
    # ------------------------------------------------------------------

    def _handle_quota_exceeded_fallback(self):
        """Handle ElevenLabs quota exceeded by switching to Kokoro and speaking error message."""
        logger.info("[QUOTA FALLBACK] Starting automatic fallback to Kokoro")
        try:
            current_settings = load_settings_from_db()
            current_settings['tts_provider'] = 'Kokoro (Offline)'
            save_settings_to_db(current_settings)
            self.settings = current_settings
            self._send_command_to_agent('hot_swap_tts', {
                'voice_provider': 'Kokoro (Offline)',
                'voice_model': current_settings.get('kokoro_voice', ''),
            })
            error_message = "You've exceeded your quota on ElevenLabs. I've automatically switched to Kokoro."
            QTimer.singleShot(500, lambda: self._speak_quota_error_message(error_message))
        except Exception as e:
            logger.error(f"[QUOTA FALLBACK] Error during fallback: {e}", exc_info=True)

    def _speak_quota_error_message(self, message: str):
        """Speak the quota error message using the current TTS provider."""
        try:
            self._send_command_to_agent('speak_text_directly', {'text': message})
        except Exception as e:
            logger.error(f"[QUOTA FALLBACK] Error speaking message: {e}", exc_info=True)
    def _evt_generic_confirmation(self, data):
        confirmation_id = data.get("confirmation_id")
        if not confirmation_id:
            logger.warning("[EVENT QUEUE] Generic confirmation missing confirmation_id")
            return
        title = data.get("title") or "Confirm action"
        message = data.get("message") or "Allow this action?"
        result_store = getattr(self, "confirmation_results_dict", None)

        def show_confirmation():
            answer = QtWidgets.QMessageBox.question(
                getattr(self, "oracle_window", None),
                title,
                message,
                QtWidgets.QMessageBox.StandardButton.Yes
                | QtWidgets.QMessageBox.StandardButton.No,
                QtWidgets.QMessageBox.StandardButton.No,
            )
            approved = answer == QtWidgets.QMessageBox.StandardButton.Yes
            if result_store is not None:
                result_store[confirmation_id] = {"approved": approved}
            logger.info(
                "[EVENT QUEUE] Generic confirmation result approved=%s id=%s",
                approved,
                confirmation_id,
            )

        QTimer.singleShot(0, show_confirmation)
