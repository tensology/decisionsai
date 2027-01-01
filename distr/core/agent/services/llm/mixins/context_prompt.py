"""File/folder context, dropped files, transcription progress, and system prompt building."""
import json
import logging
import os
import re
import time

from distr.core.signals import signal_manager

logger = logging.getLogger(__name__)


class ContextPromptMixin:
    # ------------------------------------------------------------------ #
    #  File/Folder context utilities                                      #
    # ------------------------------------------------------------------ #

    def _get_folder_structure_info(self, folder_path: str, max_depth: int = 2) -> str:
        """Get folder structure information for context."""
        try:
            if not os.path.exists(folder_path) or not os.path.isdir(folder_path):
                return "Folder not found"

            file_count = 0
            file_types = {}
            subdir_count = 0
            top_level_items = []

            for root, dirs, files in os.walk(folder_path):
                level = root.replace(folder_path, '').count(os.sep)

                if level > max_depth:
                    dirs[:] = []
                    continue

                dirs[:] = [d for d in dirs if not d.startswith('.')]
                visible_files = [f for f in files if not f.startswith('.')]
                file_count += len(visible_files)

                for f in visible_files:
                    ext = os.path.splitext(f)[1].lower()
                    if ext:
                        file_types[ext] = file_types.get(ext, 0) + 1
                    else:
                        file_types['(no extension)'] = file_types.get('(no extension)', 0) + 1

                if level == 0:
                    subdir_count = len(dirs)
                    top_level_items = [d + '/' for d in dirs[:5]] + [f for f in visible_files[:5]]
                    if len(dirs) > 5 or len(visible_files) > 5:
                        top_level_items.append("...")

            parts = [f"{file_count} file(s)"]
            if file_types:
                type_summary = ", ".join(
                    f"{count} {ext}" for ext, count in
                    sorted(file_types.items(), key=lambda x: x[1], reverse=True)[:5]
                )
                parts.append(f"({type_summary})")
            if subdir_count > 0:
                parts.append(f"in {subdir_count} subdirector{'y' if subdir_count == 1 else 'ies'}")

            structure_info = " ".join(parts)
            if top_level_items:
                structure_info += f"\n    Top-level: {', '.join(top_level_items[:8])}"
            return structure_info
        except Exception as e:
            logger.debug("Error getting folder structure for %s: %s", folder_path, e)
            return "Unable to read folder structure"

    def _get_dropped_files_context(self, chat_id=None) -> str:
        """Get context about recently dropped files for the system prompt."""
        storage_dir = os.path.join(os.path.expanduser("~"), ".decisions", "dropped_files")
        storage_file = os.path.join(storage_dir, "current_files.json")

        logger.debug("_get_dropped_files_context: Checking storage_file=%s, chat_id=%s", storage_file, chat_id)

        if not os.path.exists(storage_file):
            return "No files have been dropped on the oracle ball yet."

        try:
            with open(storage_file, 'r') as f:
                data = json.load(f)
                files = data.get("files", [])
                dropped_folders = data.get("dropped_folders", [])
                chat_files_index = data.get("chat_files_index", {})

                file_chat_mapping = data.get("file_chat_mapping", {})
                folder_chat_mapping = data.get("folder_chat_mapping", {})
                file_timestamps = data.get("file_timestamps", {})
                folder_timestamps = data.get("folder_timestamps", {})

                if chat_id:
                    chat_bucket = chat_files_index.get(str(chat_id), {})
                    if isinstance(chat_bucket, dict):
                        bucket_files = chat_bucket.get("files", [])
                        bucket_folders = chat_bucket.get("dropped_folders", [])
                        if bucket_files or bucket_folders:
                            files = bucket_files
                            dropped_folders = bucket_folders
                            logger.info(
                                "_get_dropped_files_context: Using chat_files_index for chat_id=%s: %d folders, %d files",
                                chat_id, len(dropped_folders), len(files)
                            )

                    def is_associated_with_chat(item_path, mapping):
                        normalized_path = item_path.rstrip('/').rstrip('\\')
                        chat_ids = (
                            mapping.get(item_path) or
                            mapping.get(normalized_path) or
                            mapping.get(normalized_path + '/') or
                            []
                        )
                        if isinstance(chat_ids, list):
                            return chat_id in chat_ids
                        return chat_ids == chat_id

                    if not chat_bucket:
                        dropped_folders = [f for f in dropped_folders if is_associated_with_chat(f, folder_chat_mapping)]
                        files = [f for f in files if is_associated_with_chat(f, file_chat_mapping)]
                        logger.info("_get_dropped_files_context: Filtered for chat_id=%s: %d folders, %d files",
                                   chat_id, len(dropped_folders), len(files))

                if not files and not dropped_folders:
                    if chat_id:
                        return "No files have been dropped on the oracle ball in this chat yet."
                    return "No files have been dropped on the oracle ball yet."

                # Filter out files inside dropped folders
                individual_files = []
                for f in files:
                    is_inside_folder = False
                    for folder in dropped_folders:
                        try:
                            normalized_file = os.path.normpath(os.path.abspath(f))
                            normalized_folder = os.path.normpath(os.path.abspath(folder))
                            if normalized_file.startswith(normalized_folder + os.sep) or normalized_file == normalized_folder:
                                is_inside_folder = True
                                break
                        except (ValueError, OSError):
                            pass
                    if not is_inside_folder and os.path.exists(f):
                        individual_files.append(f)

                items_to_show = dropped_folders + individual_files
                existing_items = [item for item in items_to_show if os.path.exists(item)]

                if not existing_items:
                    return "Previously dropped files/folders are no longer available."

                # Sort by timestamp (most recent last)
                def get_item_timestamp(item_path):
                    return file_timestamps.get(item_path) or folder_timestamps.get(item_path) or 0

                existing_items.sort(key=get_item_timestamp)

                def format_timestamp(ts):
                    if not ts:
                        return "unknown time"
                    from datetime import datetime
                    dt = datetime.fromtimestamp(ts)
                    return dt.strftime("%Y-%m-%d %H:%M:%S")

                total_items = len(existing_items)
                folder_count = sum(1 for item in existing_items if os.path.isdir(item))
                file_count = sum(1 for item in existing_items if os.path.isfile(item))

                max_items = max(1, int(getattr(self, "MAX_DROPPED_ITEMS_IN_PROMPT", 30)))
                visible_items = existing_items[-max_items:] if total_items > max_items else existing_items

                if folder_count > 0 and file_count > 0:
                    context_parts = [f"Recently dropped items ({folder_count} folder(s), {file_count} file(s), {total_items} total, most recent is LAST):"]
                elif folder_count > 0:
                    context_parts = [f"Recently dropped folders ({folder_count} total, most recent is LAST). Folder contents are indexed and can be queried via RAG."]
                else:
                    context_parts = [f"Recently dropped files ({file_count} total, most recent is LAST):"]

                latest_item = existing_items[-1] if existing_items else None

                from distr.core.files.metadata import get_file_metadata

                visible_start = total_items - len(visible_items) + 1
                for i, item_path in enumerate(visible_items, visible_start):
                    item_ts = file_timestamps.get(item_path) or folder_timestamps.get(item_path)
                    timestamp_str = format_timestamp(item_ts) if item_ts else "unknown time"

                    if os.path.isdir(item_path):
                        folder_name = os.path.basename(item_path) or item_path
                        structure_info = self._get_folder_structure_info(item_path, max_depth=2)
                        marker = " [MOST RECENT]" if i == total_items else ""
                        context_parts.append(f"  [{i}] Folder: {folder_name} (full path: {item_path}){marker} - dropped at {timestamp_str}")
                        context_parts.append(f"      Contains: {structure_info}")
                        context_parts.append(f"      Path resolution: Files inside can be referenced as '{item_path}/filename.ext'")
                        context_parts.append(f"      Indexing: Use IndexFolderTool to index this folder for semantic search when needed")
                    elif os.path.isfile(item_path):
                        metadata = get_file_metadata(item_path, probe_content=False)
                        info_parts = [f"Size: {metadata['size_human']}"]
                        if metadata['type_description'] != 'unknown':
                            info_parts.append(f"Type: {metadata['type_description']}")
                        if metadata['default_app']:
                            info_parts.append(f"Opens with: {metadata['default_app']}")
                        if metadata['image_info']:
                            img = metadata['image_info']
                            info_parts.append(f"Image: {img['width']}x{img['height']}px ({img['format']}, {img['mode']})")
                        if metadata['audio_info']:
                            audio = metadata['audio_info']
                            info_parts.append(f"Audio: {audio['duration_formatted']}, {audio['sample_rate']}Hz, {audio['channels']}ch ({audio.get('format', 'unknown')})")
                        file_info = " | ".join(info_parts)
                        marker = " [MOST RECENT]" if i == total_items else ""
                        context_parts.append(f"  [{i}] File: {item_path}{marker} - dropped at {timestamp_str}")
                        context_parts.append(f"      {file_info}")

                hidden_count = total_items - len(visible_items)
                if hidden_count > 0:
                    context_parts.append(f"  ... and {hidden_count} older item(s) not shown")

                context_parts.append("\nThese files/folders are available for file operations.")
                context_parts.append("When user says 'the file in that folder' or 'the file in the folder I dropped', resolve paths relative to the folder path shown above.")
                context_parts.append("Folders can be indexed on-demand using IndexFolderTool for semantic search when the user wants to search or query folder contents.")

                if visible_items and latest_item:
                    try:
                        folders = [item for item in visible_items if os.path.isdir(item)]
                        files_list = [item for item in visible_items if os.path.isfile(item)]
                        context_parts.append(f"\nIMPORTANT: When the user says 'the file I dropped', 'the folder I dropped', 'what I just dropped', 'the files I dropped', or similar phrases:")

                        if len(folders) == 1 and not files_list:
                            context_parts.append(f"  They are referring to the folder: {os.path.basename(folders[0]) or folders[0]} ({folders[0]})")
                        elif len(files_list) == 1 and not folders:
                            context_parts.append(f"  They are referring to the file: {os.path.basename(files_list[0])} ({files_list[0]})")
                        else:
                            context_parts.append(f"  They are referring to {len(visible_items)} item(s) (most recent is last):")
                            for idx, ip in enumerate(visible_items, 1):
                                fname = os.path.basename(ip) or ip
                                m = " [MOST RECENT]" if ip == latest_item else ""
                                kind = "Folder" if os.path.isdir(ip) else "File"
                                context_parts.append(f"    [{idx}] {kind}: {fname} ({ip}){m}")

                        latest_name = os.path.basename(latest_item) or latest_item
                        kind = "Folder" if os.path.isdir(latest_item) else "File"
                        context_parts.append(f"\n  MOST RECENT (when user says 'the last one'): {kind}: {latest_name} ({latest_item})")
                    except Exception as e:
                        logger.warning("Error generating explicit reference section: %s", e)

                return "\n".join(context_parts)
        except Exception as e:
            logger.debug("Error reading dropped files context: %s", e)
            return "Unable to retrieve dropped files information."

    # ------------------------------------------------------------------ #
    #  Interruption cleanup                                               #
    # ------------------------------------------------------------------ #

    def _mark_chat_stream_started(self, chat_id) -> None:
        """Mark one logical chat stream active for idempotent termination."""
        from distr.core.chat_manager import current_bound_chat_turn

        self._active_chat_stream_id = int(chat_id) if chat_id else None
        self._active_chat_stream_turn_id = current_bound_chat_turn(chat_id) if chat_id else None
        self._chat_stream_terminal_emitted = False
        if self._active_chat_stream_id:
            try:
                from distr.core.turn_runtime.thread_steps import clear_stale_thread_steps

                clear_stale_thread_steps(self._active_chat_stream_id, broadcast=True)
            except Exception:
                logger.debug("Could not clear stale chat steps for chat %s", chat_id, exc_info=True)

    def _emit_chat_stream_finished(self, response_text="", *, status="completed") -> bool:
        """Emit at most one terminal event for the current logical stream."""
        chat_id = getattr(self, "_active_chat_stream_id", None)
        if not chat_id or getattr(self, "_chat_stream_terminal_emitted", False):
            return False
        self._chat_stream_terminal_emitted = True
        self._active_chat_stream_id = None
        try:
            from distr.core.turn_runtime.thread_steps import finalize_thread_steps

            finalize_thread_steps(int(chat_id), status=status)
        except Exception:
            logger.debug("Could not finalize chat steps for chat %s", chat_id, exc_info=True)
        payload = {"chat_id": chat_id, "response_text": response_text or ""}
        if status != "completed":
            payload["status"] = status
        if self.event_queue:
            self.event_queue.put(("chat_stream_finished", payload), block=False)
        else:
            signal_manager.chat_stream_finished.emit(chat_id)
        return True

    def _emit_interruption_cleanup(self):
        """Restore the UI once when an active generation is interrupted."""
        try:
            current_chat_id = self.chat_manager.get_current_chat() if self.chat_manager else None
            if not current_chat_id:
                return
            generation_task = getattr(self, "_generation_task", None)
            generation_active = bool(generation_task and not generation_task.done())
            stream_active = bool(getattr(self, "_active_chat_stream_id", None))
            if not generation_active and not stream_active:
                return
            interruption_key = generation_task or getattr(self, "_active_chat_stream_id", None)
            if getattr(self, "_interruption_cleanup_key", None) is interruption_key:
                return
            if not stream_active:
                self._mark_chat_stream_started(current_chat_id)
            if not self._emit_chat_stream_finished("", status="cancelled"):
                return
            self._interruption_cleanup_key = interruption_key
            try:
                from distr.core.chat_turns import latest_active_turn_id, terminal_turn

                turn_id = latest_active_turn_id(int(current_chat_id))
                if turn_id is not None:
                    terminal_turn(
                        int(current_chat_id),
                        "turn_cancelled",
                        turn_id=int(turn_id),
                        summary="Interrupted by a new voice or dictation request.",
                    )
            except Exception:
                logger.debug("Could not persist interrupted chat turn", exc_info=True)
            if self.event_queue:
                self.event_queue.put(('typing_indicator_changed', {'show': False}), block=False)
            else:
                signal_manager.typing_indicator_changed.emit(False)
        except Exception as e:
            logger.warning("Error in _emit_interruption_cleanup: %s", e)

    def _prepare_agent_voice_response(self) -> None:
        """Clear stale PTT interrupt flags so the next spoken reply can play."""
        self._cancelled = False
        self._arm_desktop_tts()
        tts = getattr(self, "_tts_service", None)
        if not tts:
            return
        tts._cancelled = False
        if hasattr(tts, "_cancelled_since"):
            tts._cancelled_since = 0.0
        if hasattr(tts, "reset_tts_response_start"):
            tts.reset_tts_response_start()

    def _is_dictation_transcript(self) -> bool:
        return bool(
            self._is_dictating
            or getattr(self, "_one_shot_dictation_armed", False)
            or getattr(self, "_dictation_release_pending", False)
        )

    def _is_critical_tool_run_in_progress(self) -> bool:
        """Return True when a tool run is actively executing and should not be interrupted."""
        return bool(getattr(self, '_tool_execution_in_progress', False))

    def _has_active_tool_or_background_work(self) -> bool:
        """Return True when either an inline tool call or a BackgroundChainRunner is executing."""
        if self._is_critical_tool_run_in_progress():
            return True
        bg = getattr(self, "_background_chain", None)
        bg_task = getattr(bg, "task", None) if bg is not None else None
        return bool(bg is not None and not getattr(bg, "cancelled", False) and bg_task is not None and not bg_task.done())

    def _notify_transcription_progress(
        self,
        chat_id: int,
        text: str,
        done: bool = False,
        clear_live_preview: bool = False,
        discard_live_preview: bool = False,
    ) -> None:
        """Forward live STT / preview to the desktop app and web (agent runs in a subprocess).

        Qt signals do not cross the agent boundary; event_queue is required for the web UI.
        """
        payload = {
            'chat_id': int(chat_id),
            'status_text': text or '',
            'done': bool(done),
            'clear_live_preview': bool(clear_live_preview),
            'discard_live_preview': bool(discard_live_preview),
        }
        if getattr(self, 'event_queue', None):
            try:
                self.event_queue.put(('transcription_progress', payload), block=False)
            except Exception:
                pass
            return
        try:
            signal_manager.transcription_progress.emit(
                int(chat_id), text or '', bool(done), bool(clear_live_preview), bool(discard_live_preview),
            )
        except Exception:
            pass

    # ------------------------------------------------------------------ #
    #  Conversation summary (LLM call — used by FastActionMixin)          #
    # ------------------------------------------------------------------ #

    async def _generate_conversation_summary(self, conversation_messages: list) -> str:
        """Generate a summary of the conversation using the LLM."""
        if not conversation_messages:
            return "We haven't talked about anything yet. This is the start of our conversation!"

        conversation_text = ""
        for msg in conversation_messages[-10:]:
            role = msg.get('role', 'user')
            content = msg.get('content', '').strip()
            if content:
                prefix = "User" if role == 'user' else "Assistant"
                conversation_text += f"{prefix}: {content}\n"

        if not conversation_text.strip():
            return "We haven't had much conversation yet."

        try:
            import ollama as _ollama
            client = _ollama.AsyncClient(timeout=120.0)
            summary_prompt = (
                "You are summarizing a conversation between YOURSELF (an AI assistant) and a user.\n\n"
                "CRITICAL INSTRUCTIONS:\n"
                "- Summarize what WE (you and the user) were ACTUALLY TALKING ABOUT\n"
                "- Use 'We' to refer to yourself and the user\n"
                "- Focus on TOPICS, STORIES, QUESTIONS, or TASKS discussed\n"
                "- DO NOT mention tools, capabilities, functions, or system features\n"
                "- Keep it conversational and natural (2-3 sentences max)\n\n"
                f"Conversation:\n{conversation_text}\n\n"
                "Provide a brief, natural summary of what we were actually talking about (using 'We'):"
            )
            response = await client.chat(
                model=self._model_name,
                messages=[{"role": "user", "content": summary_prompt}],
                options={"keep_alive": -1},
            )
            summary = response.get('message', {}).get('content', '').strip()
            bad_words = ['tools', 'functions', 'actions', 'capabilities', 'features',
                         'f1-f12', 'function keys', 'oracle/globe', 'chatbot system']
            if summary and not any(w in summary.lower() for w in bad_words):
                return summary
        except Exception as e:
            logger.error("Error generating conversation summary: %s", e, exc_info=True)

        user_messages = [m.get('content', '') for m in conversation_messages if m.get('role') == 'user']
        if user_messages:
            return f"We were talking about {user_messages[-1][:100].lower()}."
        return "We were having a conversation, but I can't provide a summary right now."

    # ------------------------------------------------------------------ #
    #  System prompt building                                             #
    # ------------------------------------------------------------------ #

    def _build_system_prompt_template(self, chat_id=None, include_tools_description=True, *, include_live_context=True):
        """Build the formatted system prompt template with folder paths and dropped files.

        Caches the result and skips the expensive rebuild when dropped-files
        context hasn't changed.
        """
        from distr.core.settings import get_system_folder_paths
        from distr.core.agent.services.llm.prompt import build_tools_description

        dropped_files_context = ""
        developer_context_text = ""
        active_project_id = None
        if include_live_context:
            dropped_files_context = self._get_dropped_files_context(chat_id=chat_id)
            try:
                from distr.core.agent.services.rag.project import get_active_project

                active_project_id = (get_active_project() or {}).get("id")
            except Exception:
                active_project_id = None
            try:
                from distr.core.developer_context import build_developer_context

                developer_context_text = build_developer_context(chat_id=chat_id).to_sectioned_prompt_text(max_chars=6000)
            except Exception:
                logger.warning("Could not build developer workflow context", exc_info=True)

        ctx_hash = hash((self._agent_name, include_live_context, active_project_id,
                         dropped_files_context, developer_context_text,
                         include_tools_description))

        if (hasattr(self, '_cached_template_hash')
                and self._cached_template_hash == ctx_hash
                and hasattr(self, '_cached_template')
                and self._cached_template):
            return self._cached_template

        folder_paths = get_system_folder_paths()
        home_path = os.path.expanduser("~")

        tools_desc = build_tools_description(self._tools) if include_tools_description else ""

        template = self._default_template_raw.format(
            agent_name=self._agent_name,
            username=self._username,
            tools_description=tools_desc,
            model_name=self._model_name,
            desktop_path=folder_paths.get("Desktop", os.path.join(home_path, "Desktop")),
            documents_path=folder_paths.get("Documents", os.path.join(home_path, "Documents")),
            downloads_path=folder_paths.get("Downloads", os.path.join(home_path, "Downloads")),
            pictures_path=folder_paths.get("Pictures", os.path.join(home_path, "Pictures")),
            music_path=folder_paths.get("Music", os.path.join(home_path, "Music")),
            videos_path=folder_paths.get("Videos", os.path.join(home_path, "Videos")),
            home_path=home_path,
            dropped_files_context=dropped_files_context,
        )

        if include_live_context:
            try:
                from distr.core.agent.services.rag.project import get_active_project_context

                project_context = get_active_project_context()
                if project_context:
                    template += f"\n\n{project_context}"
            except Exception as e:
                logger.warning("Could not inject project context: %s", e)

        if developer_context_text:
            template += f"\n\n{developer_context_text}"

        self._cached_template = template
        self._cached_template_hash = ctx_hash
        return template

    def _build_system_message(self, chat_id=None, include_tools_description=True, *, include_live_context=True):
        """Build the full system message dict (persona + template)."""
        # Ollama receives tool schemas via the API — skip embedding them in the prompt
        provider = self._get_provider_name().lower() if hasattr(self, '_get_provider_name') else ''
        if provider == 'ollama':
            include_tools_description = False

        template = self._build_system_prompt_template(
            chat_id=chat_id, include_tools_description=include_tools_description,
            include_live_context=include_live_context,
        )
        self.default_template = template

        # Condense for local models (Ollama) to reduce token count
        if provider == 'ollama':
            template = self._condense_for_local(template)

        persona = getattr(self, '_persona', None)
        static_prefix = f"{persona}\n\n{template}" if persona else template
        try:
            from distr.core.agent.owner_identity import owner_identity_block, owner_name

            owner_block = owner_identity_block(owner_name(getattr(self, "_username", "")))
        except Exception:
            owner_block = ""
        if owner_block:
            static_prefix = (
                f"{persona}\n\n{owner_block}\n\n{template}" if persona else f"{owner_block}\n\n{template}"
            )

        try:
            from distr.core.agent.language_detect import get_active_turn_language
            from distr.core.i18n import DEFAULT_LANGUAGE, llm_language_instruction

            turn_language = get_active_turn_language()
            lang_block = llm_language_instruction(turn_language)
            if turn_language == DEFAULT_LANGUAGE:
                lang_block = "Respond in English for this turn unless the user requests another language."
        except Exception:
            lang_block = ""
        if lang_block:
            static_prefix = f"{static_prefix}\n\n{lang_block}"

        dynamic_parts = []
        if include_live_context:
            try:
                from distr.core.desktop_awareness import get_desktop_inject_block

                desktop_inject = get_desktop_inject_block(mark_injected=True) or ""
            except Exception:
                desktop_inject = ""
            if desktop_inject:
                dynamic_parts.append(
                    "Ambient desktop (cached window summary; not a full tree). "
                    "For element targeting use base_jump_act / find_element:\n"
                    f"{desktop_inject}"
                )
            try:
                from distr.core.agent.memory_capture import memory_prompt_block, remembered_entries

                remembered = remembered_entries()
                memory_block = memory_prompt_block(remembered)
            except Exception:
                remembered, memory_block = [], ""
            if memory_block:
                dynamic_parts.append(memory_block)
                if len(remembered) != getattr(self, "_last_memory_entry_count", None):
                    logger.info("Memory in prompt: %d remembered entries", len(remembered))
                    self._last_memory_entry_count = len(remembered)

        # Append recent tool reflection context so the LLM is aware of prior
        # tool outcomes (failures, loop patterns) when composing its response.
        if hasattr(self, 'get_session_reflection'):
            reflection = self.get_session_reflection()
            if reflection:
                dynamic_parts.append(reflection)

        injected = self._injected_context_prompt(chat_id)
        if injected:
            dynamic_parts.append(injected)

        telegram_briefing = getattr(self, "_telegram_operational_briefing", "")
        if telegram_briefing:
            dynamic_parts.append(telegram_briefing)

        if include_live_context:
            try:
                from distr.core.agent.product_knowledge import retrieve_product_knowledge

                msgs = getattr(self, "_messages", None) or []
                latest_user_txt = ""
                for m in reversed(msgs):
                    if isinstance(m, dict) and m.get("role") == "user":
                        mc = m.get("content")
                        if isinstance(mc, str) and mc.strip():
                            latest_user_txt = mc.strip()
                            break
                prod_kb = retrieve_product_knowledge(latest_user_txt)
                if prod_kb:
                    dynamic_parts.append(prod_kb)
            except Exception:
                pass

            suggestion = getattr(self, "_pending_project_activation_suggestion", None)
            if isinstance(suggestion, dict) and suggestion.get("project_name"):
                proj_name = str(suggestion["project_name"]).strip()
                dynamic_parts.append(
                    f"Project mention note: The user's message strongly matches project '{proj_name}' "
                    f"(>= 90%), and that project is not currently active. Do NOT silently activate it or guess "
                    f"it is for that project unless they explicitly asked to switch/activate it (if they explicitly "
                    f"asked to switch/activate, call switch_project). Otherwise, answer their request directly and "
                    f"ask: \"Would you like to activate {proj_name}?\""
                )

        if chat_id:
            try:
                from distr.core.chat import get_compact_checkpoint_prompt

                checkpoint_prompt = get_compact_checkpoint_prompt(chat_id)
                if checkpoint_prompt:
                    dynamic_parts.append(checkpoint_prompt)
            except Exception as e:
                logger.debug(
                    "%s: compact checkpoint prompt skipped: %s",
                    self._get_provider_name(),
                    e,
                )

        dynamic_suffix = "\n\n".join(dynamic_parts)
        content = f"{static_prefix}\n\n{dynamic_suffix}" if dynamic_suffix else static_prefix
        return {
            "role": "system",
            "content": content,
            "static_prefix": static_prefix,
            "dynamic_suffix": dynamic_suffix,
        }

    def _injected_context_prompt(self, chat_id=None) -> str:
        """Background notes from context dictation. Not a turn to answer."""
        notes = getattr(self, "_injected_context_notes", None)
        if notes is None and chat_id:
            try:
                from distr.core.agent.tool_audit import load_context_notes

                notes = load_context_notes(int(chat_id))
                self._injected_context_notes = notes
            except Exception:
                logger.debug("Could not load injected context notes", exc_info=True)
                notes = []
        cleaned = [str(note).strip() for note in (notes or []) if str(note).strip()]
        if not cleaned:
            return ""
        lines = "\n".join(f"- {note}" for note in cleaned[-40:])
        return (
            "Background context the user injected while working. "
            "Do not reply to it and do not mention that it was injected. "
            "Use it only when they later ask you something.\n"
            + lines
        )

    @staticmethod
    def _condense_for_local(text: str) -> str:
        """Strip verbose sections from the system prompt for local models.

        Removes the REST API reference (available at /docs/) and trims
        excessive per-tool examples while keeping all behavioral rules.
        """
        import re

        # Remove the REST API REFERENCE section entirely (7-8K chars, available at /docs/)
        text = re.sub(
            r'═+\s*\nREST API REFERENCE\s*\n═+.*?(?=═{3,}|\Z)',
            '', text, flags=re.DOTALL,
        )

        # Remove the decorative ═══ separator lines (saves ~1.5K chars)
        text = re.sub(r'═{10,}\n?', '', text)

        # Collapse runs of 3+ blank lines into 2
        text = re.sub(r'\n{4,}', '\n\n\n', text)

        return text

    # ------------------------------------------------------------------ #
    #  One-liner setters                                                  #
    # ------------------------------------------------------------------ #

    def set_listening(self, enabled: bool):
        self._is_listening = enabled

    def set_hands_free(self, enabled: bool):
        self._is_hands_free = enabled
        if not enabled and not getattr(self, '_ptt_active', False):
            self._voice_capture_pending = False

    def set_ptt_active(self, active: bool, *, expect_transcript: bool = False):
        """Track whether an agent transcript is authorized by a PTT capture."""
        self._ptt_active = bool(active)
        if active:
            self._voice_capture_pending = False
        elif expect_transcript:
            self._voice_capture_pending = True

    def set_speaker_enabled(self, enabled: bool):
        self._speaker_enabled = enabled

    def set_agent_name(self, agent_name: str):
        """Update agent name and regenerate the system prompt template."""
        old_name = self._agent_name
        self._agent_name = agent_name

        if not hasattr(self, '_default_template_raw') or not self._default_template_raw:
            logger.warning(f"LLM agent name updated to '{agent_name}' but template not yet initialized")
            return

        self._build_system_prompt_template(
            chat_id=self.chat_manager.get_current_chat() if self.chat_manager else None,
            include_live_context=False,
        )
        logger.info(f"LLM agent name updated: '{old_name}' -> '{agent_name}'")

    def set_tts_service(self, tts_service):
        """Set TTS service after initialization and reload tools.

        Uses the tool cache when available so tools are not re-instantiated.
        Re-wires the RequestToolTool callback since self._tools_dict changed.
        """
        from distr.core.agent.tools import load_tools
        from distr.core.agent.tools.loader import _tool_cache, get_warmed_tools_list
        self._tts_service = tts_service
        try:
            if _tool_cache:
                # Cache is warm — reuse cached instances (fast path)
                self._tools = get_warmed_tools_list()
            else:
                # Cache not warm — fall back to full instantiation
                self._tools = load_tools(
                    chat_manager=self.chat_manager, use_navigation_tools=True,
                    llm_service=self, tts_service=tts_service,
                    llm_model=self._model_name, event_queue=self.event_queue,
                    command_queue=self.command_queue,
                    confirmation_results_dict=self.confirmation_results_dict,
                )
            for tool in self._tools:
                refresh_tts = getattr(tool, "set_tts_service", None)
                if callable(refresh_tts):
                    refresh_tts(tts_service)
            self._tools_dict = {tool.name: tool for tool in self._tools}
            self._wire_request_tool_callback()
            logger.debug(f"Reloaded {len(self._tools)} tools with TTS service")
        except Exception as e:
            logger.warning(f"Failed to reload tools with TTS service: {e}")

    # ------------------------------------------------------------------ #
    #  _on_files_indexed / _setup_system_prompt                           #
    # ------------------------------------------------------------------ #

    def _on_files_indexed(self, notification_message: str):
        """Handle notification when files are dropped."""
        try:
            current_chat_id = self.chat_manager.get_current_chat() if self.chat_manager else None
            system_msg = self._build_system_message(chat_id=current_chat_id)
            if self._messages and self._messages[0].get('role') == 'system':
                self._messages[0] = system_msg
            else:
                self._messages.insert(0, system_msg)

            self._messages.append({
                "role": "system",
                "content": f"[SYSTEM NOTIFICATION] {notification_message}",
            })
            logger.debug("%s: Updated system message with fresh dropped files context", self._get_provider_name())
        except Exception as e:
            logger.error("Error handling files_indexed notification: %s", e, exc_info=True)

    def _setup_system_prompt(self, system_prompt=None):
        """Initialize the system prompt template and build the first system message."""
        from distr.core.agent.services.llm.prompt import load_system_prompt_template
        self._default_template_raw = load_system_prompt_template(
            model_name=getattr(self, "_model_name", None),
            provider_name=self._get_provider_name() if hasattr(self, "_get_provider_name") else None,
        )
        self._persona = system_prompt if system_prompt else None

        system_msg = self._build_system_message(
            chat_id=self.chat_manager.get_current_chat() if self.chat_manager else None,
            include_live_context=False,
        )
        self._messages = [system_msg]

    # ------------------------------------------------------------------ #
    #  Chat lifecycle                                                     #
    # ------------------------------------------------------------------ #

    def on_chat_changed(self, chat_id):
        """Update LLM context when the active chat changes."""
        if not self.chat_manager:
            return

        if hasattr(self, '_generation_task') and self._generation_task and not self._generation_task.done():
            self._cancelled = True
            self._generation_task.cancel()
            self._emit_interruption_cleanup()

        # Cancel any running background chain
        if hasattr(self, '_background_chain') and self._background_chain:
            self._background_chain.cancel()
            self._background_chain = None

        self._cancelled = False
        self._injected_context_notes = None

        try:
            # The command worker also handles microphone presses and releases.
            # Load history and the checkpoint now, and gather live context on generation.
            system_prompt = self._build_system_message(chat_id=chat_id, include_live_context=False)
        except Exception as e:
            logger.warning("%s: Failed to rebuild system prompt: %s", self._get_provider_name(), e)
            system_prompt = self._messages[0] if self._messages else {"role": "system", "content": getattr(self, 'default_template', '')}

        if not chat_id:
            self._messages = [system_prompt]
            return

        try:
            history = self.chat_manager.get_chat_history(chat_id)
            new_messages = [msg for msg in history if msg.get('role') != 'system']
            validated = self._validate_messages(new_messages) if hasattr(self, '_validate_messages') else new_messages
            self._messages = [system_prompt] + validated if validated else [system_prompt]
            self._apply_context_window()
            logger.debug("%s: Loaded %d messages for chat %s", self._get_provider_name(), len(validated), chat_id)
        except Exception as e:
            logger.error("Error loading chat history: %s", e, exc_info=True)
            self._messages = [system_prompt]

    def on_chat_deleted(self, chat_id):
        """Clear conversation history when a chat is deleted."""
        current_chat_id = self.chat_manager.get_current_chat() if self.chat_manager else None
        if current_chat_id == chat_id:
            system_prompt = self._messages[0] if self._messages else None
            self._messages = [system_prompt] if system_prompt else []

            new_current = self.chat_manager.get_current_chat() if self.chat_manager else None
            if new_current and new_current != chat_id:
                self.on_chat_changed(new_current)

    def on_chat_cleared(self, chat_id):
        """Reset messages to system prompt only when a chat is cleared."""
        current_chat_id = self.chat_manager.get_current_chat() if self.chat_manager else None
        if current_chat_id == chat_id:
            system_prompt = self._messages[0] if self._messages else {"role": "system", "content": getattr(self, 'default_template', '')}
            self._messages = [system_prompt]

    # ------------------------------------------------------------------ #
    #  Context window management                                         #
    # ------------------------------------------------------------------ #

    def _apply_context_window(self) -> None:
        """Keep canonical history intact; providers select a request copy.

        Context limits belong at the provider request boundary, where model
        capacity and complete tool exchanges are known. Destructively slicing
        this list caused repeated requests to progressively forget history.
        """
        return
    # ------------------------------------------------------------------ #
