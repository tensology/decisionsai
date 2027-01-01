"""
ChatManagerCore - Pure Python chat management (no Qt dependency).

This is the single source of truth for chat state management, usable in both
the main GUI process (via ChatManagerQt adapter) and the agent subprocess.
"""

import os
import json
import logging
import threading
from contextvars import ContextVar, Token
from datetime import datetime, timezone
from collections import OrderedDict
from typing import List, Optional, Callable, Any

from sqlalchemy import case, func, or_, text

from distr.core.db import get_session, Chat, Settings
from distr.core.agent.constants import (
    DEFAULT_KOKORO_AGENT,
    DEFAULT_MODELS,
    KOKORO_VOICES,
)
from distr.core.chat import (
    ChatService,
    _normalize_provider,
    record_chat_audit_event,
    remove_chat_transcript_audit_events,
)

logger = logging.getLogger(__name__)

_active_work_intake: ContextVar[tuple[str, dict | None]] = ContextVar(
    "active_work_intake",
    default=("", None),
)
_active_chat_turn: ContextVar[tuple[int, int] | None] = ContextVar(
    "active_chat_turn",
    default=None,
)


def bind_active_chat_turn(chat_id: int, turn_id: int | None) -> None:
    """Bind response persistence to the turn that originated this context."""
    _active_chat_turn.set(
        (int(chat_id), int(turn_id)) if turn_id is not None else None
    )


def current_bound_chat_turn(chat_id: int) -> Optional[int]:
    bound = _active_chat_turn.get()
    if bound and int(bound[0]) == int(chat_id):
        return int(bound[1])
    return None


def task_owns_chat_turn(task, chat_id: int, turn_id: int) -> bool:
    """Read a generation task's originating turn from outside its async context."""
    return task.get_context().get(_active_chat_turn) == (chat_id, turn_id)


def activate_work_intake_context(intake_uid: str, *, telegram_source: dict | None = None) -> Token:
    """Bind one async response task to its exact durable intake."""
    return _active_work_intake.set((str(intake_uid or "").strip(), telegram_source))


def reset_work_intake_context(token: Token) -> None:
    _active_work_intake.reset(token)


def current_work_intake_uid() -> str:
    return _active_work_intake.get()[0]


def _load_chat_params(raw: Optional[str]) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


def _set_active_turn_chat_row_id(root: Chat, row_id: int) -> None:
    """Mark which chat row the agent is currently answering."""
    params = _load_chat_params(root.params)
    params["active_turn_chat_row_id"] = int(row_id)
    root.params = json.dumps(params)


def _clear_active_turn_chat_row_id(root: Chat) -> None:
    params = _load_chat_params(root.params)
    params.pop("active_turn_chat_row_id", None)
    root.params = json.dumps(params)


def _thread_root_id(session, chat_id: int) -> int:
    root_row = session.execute(
        text("""
            WITH RECURSIVE parents(id, parent_id) AS (
                SELECT id, parent_id FROM chats WHERE id = :start_id
                UNION ALL
                SELECT c.id, c.parent_id FROM chats c JOIN parents p ON c.id = p.parent_id
            )
            SELECT id FROM parents WHERE parent_id IS NULL
        """),
        {"start_id": chat_id},
    ).fetchone()
    return int(root_row[0]) if root_row else int(chat_id)


class RAGInterface:
    """Interface for RAG context operations. Override with real implementation."""

    def attach_context(self, chat_id: int, file_paths: List[str]) -> None:
        pass

    def get_relevant_docs(self, chat_id: int, query: str, top_k: int = 5) -> List[dict]:
        return []

    def cleanup_chat_index(self, chat_id: int) -> None:
        pass


class LRUDict(OrderedDict):
    """A dictionary with a maximum size that evicts least-recently-used items."""

    def __init__(self, maxsize: int = 50):
        super().__init__()
        self._maxsize = maxsize

    def __setitem__(self, key, value):
        if key in self:
            self.move_to_end(key)
        super().__setitem__(key, value)
        while len(self) > self._maxsize:
            self.popitem(last=False)

    def __getitem__(self, key):
        value = super().__getitem__(key)
        self.move_to_end(key)
        return value


class ChatManagerCore:
    """Pure Python chat manager - no Qt/QObject dependency.

    Provides a simple event system via ``on(event, callback)`` / ``emit(event, *args)``.
    Events: chat_created, chat_updated, chat_deleted, chat_cleared, current_chat_changed
    """

    # ---- event system ----

    def __init__(self, model_name: str = DEFAULT_MODELS["ollama"]):
        self._listeners: dict[str, list[Callable]] = {}
        self.current_model = model_name
        self.current_provider = "Ollama"
        self.current_voice_provider: Optional[str] = None
        self.current_voice_model: Optional[str] = None
        self.chat_histories: LRUDict = LRUDict(
            maxsize=50
        )  # LRU cache with max 50 chats
        self._current_chat_id: Optional[int] = None
        self._updating_chat = False
        self.rag: Optional[RAGInterface] = None

        # Load agent prompt (persona + system template)
        self.agent_prompt = self._load_agent_prompt()

        # Load conversational LLM + the live/starred agent chat from settings.
        # last_chat_id is the viewed thread only and is not a restart fallback.
        with get_session() as session:
            settings = session.query(Settings).first()
            if settings:
                provider = (
                    getattr(settings, "conversational_llm_provider", None)
                    or getattr(settings, "llm_provider", None)
                    or getattr(settings, "agent_provider", None)
                )
                if provider:
                    self.current_provider = _normalize_provider(provider)

                model = getattr(settings, "conversational_llm_model", None) or getattr(
                    settings, "agent_model", None
                )
                if model:
                    self.current_model = model
                    logger.info(
                        "ChatManagerCore: Loaded model from settings: %s",
                        self.current_model,
                    )
                if provider:
                    logger.info(
                        "ChatManagerCore: Loaded provider from settings: %s",
                        self.current_provider,
                    )

                selected_chat_id = getattr(settings, "agent_current_chat_id", None)
                if selected_chat_id:
                    chat = session.get(Chat, selected_chat_id)
                    from distr.core.workflow.development_threads import is_development_thread

                    if chat and not is_development_thread(session, chat):
                        self._current_chat_id = chat.id
                        self._apply_chat_runtime_metadata(chat)
                        logger.info(
                            "ChatManagerCore: Loading live agent chat ID from settings: %s",
                            chat.id,
                        )
                    else:
                        if chat is not None:
                            logger.warning(
                                "ChatManagerCore: ignored Development thread %s in Chat settings",
                                chat.id,
                            )
                        settings.agent_current_chat_id = None
                        session.commit()
                        logger.info(
                            "ChatManagerCore: Last saved live chat not found in database"
                        )
                else:
                    logger.info("ChatManagerCore: No live agent chat ID found in settings")

    # ---- event helpers ----

    def on(self, event: str, callback: Callable) -> None:
        self._listeners.setdefault(event, []).append(callback)

    def off(self, event: str, callback: Callable) -> None:
        cbs = self._listeners.get(event, [])
        if callback in cbs:
            cbs.remove(callback)

    def emit(self, event: str, *args: Any) -> None:
        for cb in self._listeners.get(event, []):
            try:
                cb(*args)
            except Exception as e:
                logger.warning("ChatManagerCore: Error in %s listener: %s", event, e)

    # ---- agent prompt loading ----

    def _load_agent_prompt(self) -> str:
        """Build the system prompt from the template + agent persona."""
        from distr.core.agent.services.llm.utils import (
            load_system_prompt_template,
        )
        from distr.core.agent.constants import DEFAULT_PERSONA

        agent_name = "Heart"

        try:
            with get_session() as session:
                settings = session.query(Settings).first()
                if settings:
                    tts_provider = settings.tts_provider or ""
                    if tts_provider == "Kokoro (Offline)":
                        kokoro_voice = (
                            getattr(settings, "kokoro_voice", "af_heart") or "af_heart"
                        )
                        agent_name = KOKORO_VOICES.get(
                            kokoro_voice, DEFAULT_KOKORO_AGENT
                        )
                    elif tts_provider == "ElevenLabs (Online)":
                        agent_name = (
                            getattr(settings, "elevenlabs_voice", None)
                            or "Heart"
                        )
                    elif tts_provider == "OpenAI (Online)":
                        openai_voice = (
                            getattr(settings, "openai_voice", "alloy") or "alloy"
                        )
                        agent_name = openai_voice.capitalize()
                    elif tts_provider == "Coqui TTS (Offline)":
                        coqui_voice = (
                            getattr(settings, "coqui_voice", "p225") or "p225"
                        )
                        try:
                            from distr.core.agent.constants import COQUI_VOICES
                            agent_name = COQUI_VOICES.get(coqui_voice, coqui_voice)
                        except Exception:
                            agent_name = coqui_voice
                    elif tts_provider in ("F5-TTS (Offline)", "VoxCPM (Offline)", "Chatterbox (Offline)"):
                        from distr.core.agent.constants import normalize_voice_provider
                        from distr.core.agent.services.tts.registry import tts_registry
                        retired_id = normalize_voice_provider(tts_provider)
                        agent_name = tts_registry.get(retired_id).resolve_display_name("", {})
                    elif tts_provider == "Pixazo (VoxCPM)":
                        agent_name = getattr(settings, "pixazo_voice", None) or "VoxCPM"
                    elif tts_provider == "Fish Audio (Online)":
                        agent_name = getattr(settings, "fishaudio_voice", None) or "Fish Audio"
                    elif tts_provider == "Supertonic (Offline)":
                        supertonic_voice = (
                            getattr(settings, "supertonic_voice", "M1") or "M1"
                        )
                        try:
                            from distr.core.agent.services.tts.supertonic_descriptor import SUPERTONIC_VOICES
                            agent_name = SUPERTONIC_VOICES.get(supertonic_voice, supertonic_voice)
                        except Exception:
                            agent_name = supertonic_voice
        except Exception as e:
            logger.debug(
                "ChatManagerCore: Agent name from settings unavailable; using fallback: %s",
                e,
                exc_info=True,
            )

        persona = DEFAULT_PERSONA

        try:
            from distr.core.agent.owner_identity import owner_name, system_owner_name

            username = owner_name(system_owner_name()) or "user"
        except Exception:
            username = "user"

        try:
            system_template = load_system_prompt_template()
            from distr.core.settings import get_system_folder_paths

            folder_paths = get_system_folder_paths()
            home_path = os.path.expanduser("~")
            dropped_files_context = "No files have been dropped on the oracle ball yet."

            try:
                storage_dir = os.path.join(home_path, ".decisions", "dropped_files")
                storage_file = os.path.join(storage_dir, "current_files.json")
                if os.path.exists(storage_file):
                    with open(storage_file, "r") as f:
                        data = json.load(f)
                        files = data.get("files", [])
                        existing_files = [fp for fp in files if os.path.exists(fp)]
                        if existing_files:
                            file_timestamps = data.get("file_timestamps", {})

                            def _fmt_ts(ts):
                                if not ts:
                                    return "unknown time"
                                return datetime.fromtimestamp(ts).strftime(
                                    "%Y-%m-%d %H:%M:%S"
                                )

                            from distr.core.files.metadata import get_file_metadata

                            ctx = [
                                f"Recently dropped files/folders ({len(existing_files)} total, most recent is last):"
                            ]
                            show = (
                                existing_files[-3:]
                                if len(existing_files) > 3
                                else existing_files
                            )
                            start_idx = len(existing_files) - len(show) + 1
                            for i, fp in enumerate(show, start_idx):
                                ts = file_timestamps.get(fp)
                                ts_str = _fmt_ts(ts) if ts else "unknown time"
                                label = (
                                    "MOST RECENT" if i == len(existing_files) else ""
                                )
                                if os.path.isfile(fp):
                                    md = get_file_metadata(fp, probe_content=False)
                                    parts = [f"Size: {md['size_human']}"]
                                    if md["type_description"] != "unknown":
                                        parts.append(f"Type: {md['type_description']}")
                                    if md["default_app"]:
                                        parts.append(f"Opens with: {md['default_app']}")
                                    if md["image_info"]:
                                        img = md["image_info"]
                                        parts.append(
                                            f"Image: {img['width']}x{img['height']}px ({img['format']}, {img['mode']})"
                                        )
                                    if md["audio_info"]:
                                        aud = md["audio_info"]
                                        parts.append(
                                            f"Audio: {aud['duration_formatted']}, {aud['sample_rate']}Hz, {aud['channels']}ch"
                                        )
                                    info = " | ".join(parts)
                                    suffix = f" \u2190 {label}" if label else ""
                                    ctx.append(
                                        f"  {i}. File: {os.path.basename(fp)}{suffix}"
                                    )
                                    ctx.append(f"      {info} (dropped: {ts_str})")
                                elif os.path.isdir(fp):
                                    suffix = f" \u2190 {label}" if label else ""
                                    ctx.append(
                                        f"  {i}. Folder: {os.path.basename(fp)}{suffix} (dropped: {ts_str})"
                                    )
                            if len(existing_files) > 3:
                                ctx.append(
                                    f"  ... and {len(existing_files) - 3} more (older files)"
                                )
                            ctx.append(
                                "\nThese files/folders are available for file operations and can be accessed via file_operations or execute_code tools."
                            )
                            latest = existing_files[-1]
                            if os.path.isfile(latest):
                                lmd = get_file_metadata(latest, probe_content=False)
                                lts = file_timestamps.get(latest)
                                lts_str = _fmt_ts(lts) if lts else "unknown time"
                                linfo = (
                                    f"{lmd['size_human']}, {lmd['type_description']}"
                                )
                                if lmd["default_app"]:
                                    linfo += f", opens with {lmd['default_app']}"
                                ctx.append(
                                    f"Latest file: {latest} (position #{len(existing_files)}, {linfo}, dropped at {lts_str})"
                                )
                            dropped_files_context = "\n".join(ctx)
            except Exception:
                pass

            system_prompt = system_template.format(
                agent_name=agent_name,
                username=username,
                model_name=self.current_model,
                tools_description="",
                desktop_path=folder_paths.get(
                    "Desktop", os.path.join(home_path, "Desktop")
                ),
                documents_path=folder_paths.get(
                    "Documents", os.path.join(home_path, "Documents")
                ),
                downloads_path=folder_paths.get(
                    "Downloads", os.path.join(home_path, "Downloads")
                ),
                pictures_path=folder_paths.get(
                    "Pictures", os.path.join(home_path, "Pictures")
                ),
                music_path=folder_paths.get("Music", os.path.join(home_path, "Music")),
                videos_path=folder_paths.get(
                    "Videos", os.path.join(home_path, "Videos")
                ),
                home_path=home_path,
                dropped_files_context=dropped_files_context,
            )
        except Exception as e:
            logger.warning(
                "ChatManagerCore: Could not load system prompt template: %s", e
            )
            system_prompt = (
                f"You are {agent_name}, a helpful VOICE assistant that can answer questions through conversation.\n\n"
                f"You are speaking with {username} (the logged-in user on this system).\n\n"
                f"IMPORTANT: You are a VOICE assistant. You speak to {username}, and {username} speaks to you."
            )

        return f"{persona}\n\n{system_prompt}"

    # ---- chat state ----

    def _apply_chat_runtime_metadata(self, chat: Chat) -> None:
        """Sync provider/model/voice fields from a chat row onto runtime state."""
        if not chat:
            return
        if chat.model_name:
            self.current_model = chat.model_name
        if chat.provider:
            self.current_provider = _normalize_provider(chat.provider)
        vp = (getattr(chat, "voice_provider", None) or "").strip() or None
        vm = (getattr(chat, "voice_model", None) or "").strip() or None
        if vp:
            from distr.core.agent.constants import normalize_voice_provider

            self.current_voice_provider = normalize_voice_provider(vp)
        if vm:
            self.current_voice_model = vm

    def set_current_chat(self, chat_id: int, force_reload: bool = False) -> None:
        if self._updating_chat:
            return

        old = self._current_chat_id
        changed = chat_id != old
        if not force_reload and not changed:
            if chat_id:
                with get_session() as session:
                    chat = session.get(Chat, chat_id)
                    if chat:
                        self._apply_chat_runtime_metadata(chat)
            return

        if chat_id:
            with get_session() as session:
                candidate = session.get(Chat, chat_id)
                if candidate is None:
                    raise LookupError("Chat not found.")
                from distr.core.workflow.development_threads import is_development_thread

                if is_development_thread(session, candidate):
                    raise ValueError(
                        "Development tasks cannot become the current Chat conversation."
                    )

        try:
            self._updating_chat = True
            self._current_chat_id = chat_id

            if chat_id in self.chat_histories:
                del self.chat_histories[chat_id]

            if chat_id:
                self.get_chat_history(chat_id)

            with get_session() as session:
                chat = session.get(Chat, chat_id)
                if chat:
                    from distr.core.workflow.development_threads import is_development_thread

                    if is_development_thread(session, chat):
                        raise ValueError(
                            "Development tasks cannot become the current Chat conversation."
                        )
                    self._apply_chat_runtime_metadata(chat)
                settings = session.query(Settings).first()
                if settings:
                    settings.last_chat_id = chat_id
                    settings.agent_current_chat_id = chat_id
                    session.commit()
            try:
                from distr.core.chat_agents import sync_primary_to_live_chat
                sync_primary_to_live_chat(chat_id)
            except Exception:
                logger.warning("ChatManagerCore: could not sync primary star to live chat %s", chat_id, exc_info=True)

            if changed:
                self.emit("current_chat_changed", chat_id)
                # Signal agent to update its context (model, provider, voice) to match the current chat
                self.emit("agent_context_updated", chat_id)
        finally:
            self._updating_chat = False

    def get_current_chat(self) -> Optional[int]:
        return self._current_chat_id

    # ---- chat CRUD ----

    def create_chat(
        self, title, input_text="", is_new=False, provider=None, model_name=None, *, starting_metadata=None
    ) -> int:
        session = get_session()
        try:
            settings = session.query(Settings).first()
            if not settings:
                provider = provider or "Ollama"
                model_name = model_name or self.current_model
                voice_provider = None
                voice_model = None
            else:
                provider = (
                    provider
                    or (
                        getattr(settings, "llm_provider", None)
                        or getattr(settings, "conversational_llm_provider", None)
                        or getattr(settings, "agent_provider", None)
                    )
                    or "Ollama"
                )
                model_name = model_name or (
                    getattr(settings, "llm_model", None)
                    or getattr(settings, "conversational_llm_model", None)
                    or getattr(settings, "agent_model", None)
                    or self.current_model
                )
                voice_provider = (
                    getattr(settings, "tts_provider", None)
                    or getattr(settings, "voice_provider", None)
                    or ""
                ).strip() or None
                from distr.core.chat import resolve_voice_model_from_global_settings

                voice_model = (
                    resolve_voice_model_from_global_settings(voice_provider, settings)
                    or ""
                ).strip() or None
        finally:
            session.close()

        final_model = model_name or self.current_model
        logger.info(
            "ChatManagerCore: Creating new chat '%s'. Provider: %s, Model: %s",
            title,
            provider,
            final_model,
        )

        if self.rag:
            try:
                self.rag.attach_context(0, [])  # placeholder; real ID after creation
            except Exception as e:
                logger.warning("ChatManagerCore: RAG attach_context failed: %s", e)
        else:
            try:
                from distr.core.agent.services.rag.integration import (
                    initialize_global_index,
                )

                threading.Thread(
                    target=lambda: initialize_global_index(model_name=final_model),
                    daemon=True,
                ).start()
            except Exception as e:
                logger.warning("Could not initialize global index: %s", e)

        chat_id, _ = ChatService.create_new_chat(
            llm_provider=provider,
            llm_model=final_model,
            tts_provider=voice_provider,
            tts_voice=voice_model,
            title=title or "New conversation",
            starting_question=(input_text or "").strip() or None,
            starting_metadata=starting_metadata,
        )

        self.emit("chat_created", chat_id)
        self.set_current_chat(chat_id)
        return chat_id

    def delete_chat(self, chat_id: int) -> None:
        session = get_session()
        try:
            chat = session.query(Chat).filter(Chat.id == chat_id).one()
            session.delete(chat)
            session.commit()
            remove_chat_transcript_audit_events(chat_id)

            if chat_id in self.chat_histories:
                del self.chat_histories[chat_id]

            if self.rag:
                try:
                    self.rag.cleanup_chat_index(chat_id)
                except Exception as e:
                    logger.warning("RAG cleanup failed for chat %s: %s", chat_id, e)
            else:
                try:
                    from distr.core.agent.services.rag.integration import (
                        cleanup_chat_index,
                    )

                    cleanup_chat_index(chat_id)
                except Exception as e:
                    logger.warning(
                        "Failed to cleanup RAG index for chat %s: %s", chat_id, e
                    )

            if self._current_chat_id == chat_id:
                self._current_chat_id = None
                settings = session.query(Settings).first()
                if settings:
                    settings.last_chat_id = None
                    session.commit()

            self.emit("chat_deleted", chat_id)
        except Exception:
            logger.info("Chat with id %s not found.", chat_id)
        finally:
            session.close()

    def get_chat_history(self, chat_id: int) -> list:
        if chat_id in self.chat_histories:
            return self.chat_histories[chat_id]
        thread_messages = ChatService.get_chat_history(chat_id)
        from distr.core.chat_agents import agent_instructions

        identity = agent_instructions(chat_id)
        skill_guidance = ""
        last_user = next(
            (str(m.get("content") or "") for m in reversed(thread_messages) if isinstance(m, dict) and m.get("role") == "user" and m.get("content")),
            "",
        )
        if last_user:
            try:
                from distr.core.agent.skill_awareness import format_skill_first_guidance

                skill_guidance = format_skill_first_guidance(last_user, limit=2)
            except Exception:
                skill_guidance = ""
        system_content = self.agent_prompt + ("\n\n" + identity if identity else "") + ("\n\n" + skill_guidance if skill_guidance else "")
        messages = [{"role": "system", "content": system_content}] + thread_messages
        self.chat_histories[chat_id] = messages
        return messages

    def recent_surface_exchanges(self, chat_id: int, surface: str) -> list[dict[str, str]]:
        """Return recent completed turns from one surface in the selected conversation."""
        if surface not in {"telegram", "remote"}:
            return []
        from distr.core.chat_turns import redact_text

        session = get_session()
        try:
            root_id = _thread_root_id(session, chat_id)
            params = case((func.json_valid(Chat.params), Chat.params), else_="{}")
            turns = (
                session.query(Chat.input, Chat.response, Chat.params)
                .filter(or_(Chat.id == root_id, Chat.parent_id == root_id),
                        func.json_extract(params, "$.source_platform") == surface,
                        Chat.is_hidden.is_not(True), Chat.input != "", Chat.response != "")
                .order_by(Chat.id.desc()).limit(3).all()
            )
            if surface == "telegram":
                threads = {(_load_chat_params(row.params).get("telegram_source") or {}).get("thread_id")
                           for row in turns}
                if len(threads - {None}) > 1:
                    return []
            return [
                {"request": redact_text(row.input, limit=450), "reply": redact_text(row.response, limit=650)}
                for row in reversed(turns)
            ]
        finally:
            session.close()

    def _merge_spoken_rows(self, root_id: int) -> None:
        """Add Read-response spoken rows saved by another process (the web server)
        to this process's cached history so the next turn has them in context."""
        try:
            from distr.core.chat import ChatService, SPOKEN_HISTORY_PREFIX, SPOKEN_NOTE_PREFIX

            cached = self.chat_histories.get(root_id)
            if cached is None:
                return
            have = {str(m.get("content") or "") for m in cached if m.get("role") == "assistant"}
            for m in ChatService.get_chat_history(root_id):
                content = str(m.get("content") or "")
                if m.get("role") == "assistant" and content.startswith((SPOKEN_HISTORY_PREFIX, SPOKEN_NOTE_PREFIX)) and content not in have:
                    cached.append({"role": "assistant", "content": content})
                    have.add(content)
        except Exception:
            logger.debug("Could not merge spoken rows into chat history", exc_info=True)

    def clear_chat_history(self, chat_id: int) -> None:
        if chat_id in self.chat_histories:
            del self.chat_histories[chat_id]

    def clear_chat_messages(self, chat_id: int) -> bool:
        session = get_session()
        try:
            chat = session.get(Chat, chat_id)
            if not chat:
                return False
            root = chat
            while root.parent:
                root = root.parent
            root.title = "New Conversation"
            root.input = ""
            root.response = ""
            root.is_new = True
            root.modified_date = datetime.now(timezone.utc)
            session.query(Chat).filter(Chat.parent_id == root.id).delete()
            session.commit()
            remove_chat_transcript_audit_events(root.id)
            if root.id in self.chat_histories:
                del self.chat_histories[root.id]
            if chat_id in self.chat_histories:
                del self.chat_histories[chat_id]
            self.emit("chat_cleared", root.id)
            self.emit("chat_updated", root.id)
            return True
        except Exception as e:
            logger.error("Error clearing chat messages: %s", e)
            return False
        finally:
            session.close()

    # ---- messages ----

    def add_user_message(
        self, chat_id: int, message: str, *, source_platform: Optional[str] = None
    ) -> Optional[int]:
        cleaned_text = self.clean_text(message)
        metadata: dict[str, Any] = {}
        if source_platform:
            metadata["source_platform"] = source_platform
        telegram_source = _active_work_intake.get()[1] if source_platform == "telegram" else None
        if telegram_source:
            metadata["telegram_source"] = telegram_source
        session = get_session()
        chat = None
        try:
            chat = session.get(Chat, chat_id)
        finally:
            session.close()

        if not chat:
            new_chat_id = self.create_chat(
                title=cleaned_text.split("\n")[0][:50], input_text=cleaned_text, starting_metadata=metadata,
            )
            new_title = self.generate_title(cleaned_text, chat_id=new_chat_id)
            self.update_chat_title(new_chat_id, new_title)
            return int(new_chat_id) if new_chat_id is not None else None

        session = get_session()
        try:
            root_query = text("""
                WITH RECURSIVE parents(id, parent_id) AS (
                    SELECT id, parent_id FROM chats WHERE id = :start_id
                    UNION ALL
                    SELECT c.id, c.parent_id FROM chats c JOIN parents p ON c.id = p.parent_id
                )
                SELECT id FROM parents WHERE parent_id IS NULL
            """)
            root_row = session.execute(root_query, {"start_id": chat_id}).fetchone()
            root_id = root_row[0] if root_row else chat_id
            root = session.get(Chat, root_id)
            if not root:
                return None

            # Dedup check
            tail_query = text("""
                WITH RECURSIVE chat_tree(id, parent_id, input, response, created_date, params) AS (
                    SELECT id, parent_id, input, response, created_date, params FROM chats WHERE id = :root_id
                    UNION ALL
                    SELECT c.id, c.parent_id, c.input, c.response, c.created_date, c.params
                    FROM chats c JOIN chat_tree ct ON c.parent_id = ct.id
                )
                SELECT id, input, response, params FROM chat_tree ORDER BY created_date DESC LIMIT 1
            """)
            tail_row = session.execute(tail_query, {"root_id": root_id}).fetchone()
            if tail_row:
                _, tail_input, tail_response, tail_params = tail_row
                previous_source = _load_chat_params(tail_params).get("telegram_source")
                same_source = previous_source is None and telegram_source is None
                if isinstance(previous_source, dict) and telegram_source and telegram_source.get("batch_id"):
                    same_source = all(previous_source.get(key) == telegram_source.get(key)
                                      for key in ("thread_id", "batch_id"))
                if same_source and (tail_input or "").strip() == cleaned_text and not (
                    tail_response or ""
                ).strip():
                    logger.info("ChatManagerCore: skipping duplicate user message")
                    return int(tail_row[0])

            prior_turn_id = _load_chat_params(root.params).get("active_turn_chat_row_id")
            if prior_turn_id:
                try:
                    from distr.core.chat_turns import terminal_turn

                    terminal_turn(
                        int(root_id),
                        "turn_cancelled",
                        turn_id=int(prior_turn_id),
                        summary="Superseded by a new request.",
                    )
                except Exception:
                    logger.debug("Could not cancel superseded chat turn", exc_info=True)

            if root_id not in self.chat_histories:
                self.get_chat_history(root_id)
            else:
                self._merge_spoken_rows(root_id)
            entry: dict[str, Any] = {"role": "user", "content": cleaned_text}
            if source_platform:
                entry["source_platform"] = source_platform
            self.chat_histories[root_id].append(entry)

            has_children = (
                session.query(Chat.id)
                .filter(Chat.parent_id == root_id)
                .limit(1)
                .scalar()
                is not None
            )
            if not root.input and not root.parent_id and not has_children:
                root.input = cleaned_text
                root.modified_date = datetime.now(timezone.utc)
                if metadata:
                    root.params = json.dumps({**_load_chat_params(root.params), **metadata})
                _set_active_turn_chat_row_id(root, int(root.id))
                session.commit()
                try:
                    from distr.core.chat_turns import ensure_turn_started

                    ensure_turn_started(int(root_id), int(root.id))
                except Exception:
                    logger.debug("Could not initialize durable chat turn", exc_info=True)
                record_chat_audit_event(
                    chat_id=int(root_id),
                    chat_row_id=int(root.id) if root.id is not None else None,
                    role="user",
                    content=cleaned_text,
                    source_platform=source_platform,
                )
                persisted_row_id = int(root.id)
            else:
                new_chat = Chat(
                    parent_id=root_id,
                    title=cleaned_text.split("\n")[0][:50],
                    input=cleaned_text,
                    response="",
                    params=json.dumps(metadata),
                    created_date=datetime.now(timezone.utc),
                    modified_date=datetime.now(timezone.utc),
                )
                session.add(new_chat)
                session.commit()
                session.refresh(new_chat)
                _set_active_turn_chat_row_id(root, int(new_chat.id))
                session.commit()
                try:
                    from distr.core.chat_turns import ensure_turn_started

                    ensure_turn_started(int(root_id), int(new_chat.id))
                except Exception:
                    logger.debug("Could not initialize durable chat turn", exc_info=True)
                _audit_kwargs = dict(
                    chat_id=int(root_id),
                    chat_row_id=int(new_chat.id) if new_chat.id is not None else None,
                    role="user",
                    content=cleaned_text,
                    source_platform=source_platform,
                )
                def _run_chat_audit_async(kw=_audit_kwargs):
                    try:
                        record_chat_audit_event(**kw)
                    except Exception:
                        logger.debug("Async record_chat_audit_event failed", exc_info=True)
                threading.Thread(
                    target=_run_chat_audit_async,
                    name="chat-audit-event",
                    daemon=True,
                ).start()
                persisted_row_id = int(new_chat.id)

            self.emit("chat_updated", root_id)

            if chat and chat.is_new:
                new_title = self.generate_title(cleaned_text, chat_id=root_id)
                chat.title = new_title
                chat.is_new = False
                session.commit()
                self.emit("chat_updated", root_id)
            return persisted_row_id
        except Exception as e:
            logger.error("Error adding user message: %s", e)
            return None
        finally:
            session.close()

    def add_assistant_message(
        self,
        chat_id: int,
        text_content: str,
        is_hidden: bool = False,
        *,
        is_final: bool = True,
        turn_id: Optional[int] = None,
        as_standalone: bool = False,
    ) -> Optional[int]:
        persisted_row_id: Optional[int] = None
        if chat_id not in self.chat_histories:
            self.get_chat_history(chat_id)

        session = get_session()
        try:
            chat = session.get(Chat, chat_id)
            target = chat
            root = None
            params: dict[str, Any] = {}
            as_notice_row = False
            if chat:
                root_id = _thread_root_id(session, int(chat_id))
                root = session.get(Chat, root_id)
                params = _load_chat_params(getattr(root, "params", None))
                explicit_turn_id = turn_id
                bound_turn_id = current_bound_chat_turn(int(root_id))
                active_row_id = (
                    explicit_turn_id
                    or bound_turn_id
                    or params.get("active_turn_chat_row_id")
                )
                candidate = None
                if active_row_id:
                    try:
                        candidate = session.get(Chat, int(active_row_id))
                    except (TypeError, ValueError):
                        candidate = None
                    if candidate is not None and _thread_root_id(session, int(candidate.id)) != root_id:
                        candidate = None
                if as_standalone and root is not None:
                    as_notice_row = True
                elif candidate is not None:
                    # Explicitly bound (turn_id / live response context) or the
                    # root's active pointer: this call owns that row and may
                    # update it in place, including while answering.
                    target = candidate
                elif chat.children:
                    latest = max(chat.children, key=lambda x: x.created_date)
                    if not (latest.response or "").strip():
                        target = latest
                    else:
                        # No binding at all, and the newest row is already
                        # answered: unbound assistant text (for example a
                        # proactive initiative notice) must become its own row.
                        # Overwriting here erased the user's completed answer
                        # (see chat id 1976).
                        as_notice_row = True

            if as_notice_row and root is not None:
                child = Chat(
                    parent_id=int(root.id),
                    title=None,
                    input=None,
                    response=text_content,
                    provider=root.provider,
                    model_name=root.model_name,
                    voice_provider=root.voice_provider,
                    voice_model=root.voice_model,
                    is_hidden=is_hidden,
                    created_date=datetime.now(timezone.utc),
                    modified_date=datetime.now(timezone.utc),
                )
                session.add(child)
                root.modified_date = datetime.now(timezone.utc)
                session.commit()
                persisted_row_id = int(child.id) if child.id is not None else None
                record_chat_audit_event(
                    chat_id=int(chat_id),
                    chat_row_id=persisted_row_id,
                    role="assistant",
                    content=text_content,
                    hidden=is_hidden,
                )
            elif target:
                active_turn_id = int(target.id) if target.id is not None else None
                persisted_row_id = active_turn_id
                target.response = text_content
                target.is_hidden = is_hidden
                target.modified_date = datetime.now(timezone.utc)
                if (
                    root
                    and is_final
                    and str(params.get("active_turn_chat_row_id") or "") == str(active_turn_id or "")
                ):
                    _clear_active_turn_chat_row_id(root)
                session.commit()
                if is_final and not is_hidden and active_turn_id is not None:
                    try:
                        from distr.core.orchestrator_user_text import prepare_spoken_user_text
                        from distr.core.chat_turns import begin_synthesis, complete_turn

                        begin_synthesis(int(root.id if root else chat_id), active_turn_id)
                        complete_turn(
                            int(root.id if root else chat_id),
                            turn_id=active_turn_id,
                            display_text=text_content,
                            speech_text=prepare_spoken_user_text(text_content),
                        )
                    except Exception:
                        logger.debug("Could not finalize durable chat turn", exc_info=True)
                record_chat_audit_event(
                    chat_id=int(chat_id),
                    chat_row_id=int(target.id) if target.id is not None else None,
                    role="assistant",
                    content=text_content,
                    hidden=is_hidden,
                )

            # In-memory mirror. A notice row is always an additional assistant
            # message; a normal reply updates the live turn's text in place.
            if as_notice_row:
                self.chat_histories[chat_id].append(
                    {"role": "assistant", "content": text_content}
                )
            elif (
                self.chat_histories[chat_id]
                and self.chat_histories[chat_id][-1]["role"] == "assistant"
            ):
                self.chat_histories[chat_id][-1]["content"] = text_content
            else:
                self.chat_histories[chat_id].append(
                    {"role": "assistant", "content": text_content}
                )

            if not is_hidden:
                self.emit("chat_updated", chat_id)
                try:
                    from distr.core.chat_title_auto import schedule_chat_title_refresh

                    if is_final and not as_notice_row:
                        schedule_chat_title_refresh(chat_id, emit_update=True)
                except Exception:
                    logger.debug("Could not schedule chat title refresh", exc_info=True)
        except Exception as e:
            logger.error("Error adding assistant message: %s", e)
        finally:
            session.close()
        if not is_hidden and is_final and not as_notice_row:
            try:
                from distr.core.work_intake import get_work_intake_service

                get_work_intake_service().record_direct_response(
                    source="web",
                    source_thread_id=str(chat_id),
                    response_text=text_content,
                    intake_uid=current_work_intake_uid(),
                )
            except Exception:
                logger.debug("Could not correlate final chat response to work intake", exc_info=True)
        return persisted_row_id

    def add_assistant_notice(
        self, chat_id: int, text_content: str, *, hidden: bool = False
    ) -> Optional[int]:
        """Persist an assistant-only notice on its own row.

        Proactive/system notices must never reuse a user turn row, or they would
        replace that turn's answer. Always creates a distinct child row and emits
        ``chat_updated`` so the UI reloads it.
        """
        row_id = ChatService.append_assistant_notice(
            int(chat_id), text_content, hidden=hidden
        )
        if not hidden:
            self.emit("chat_updated", chat_id)
        return row_id

    # ---- model/provider ----

    def update_model(self, model_name: str) -> None:
        self.current_model = model_name
        logger.info("ChatManagerCore: Model updated to %s", model_name)
        session = get_session()
        try:
            settings = session.query(Settings).first()
            if settings:
                settings.llm_model = model_name
                session.commit()
        except Exception as e:
            logger.error("ChatManagerCore: Error saving model: %s", e)
        finally:
            session.close()

    def update_provider(self, provider: str) -> None:
        self.current_provider = provider
        logger.info("ChatManagerCore: Provider updated to %s", provider)
        session = get_session()
        try:
            settings = session.query(Settings).first()
            if settings:
                settings.llm_provider = provider
                session.commit()
        except Exception as e:
            logger.error("ChatManagerCore: Error saving provider: %s", e)
        finally:
            session.close()

    # ---- title generation ----

    def generate_title(
        self,
        text_content: str,
        chat_id: int = None,
        provider: str = None,
        model_name: str = None,
    ) -> str:
        try:
            if chat_id:
                session = get_session()
                try:
                    chat = session.get(Chat, chat_id)
                    if chat:
                        provider = provider or getattr(chat, "provider", None)
                        model_name = model_name or getattr(chat, "model_name", None)
                finally:
                    session.close()
            if not provider or not model_name:
                session = get_session()
                try:
                    settings = session.query(Settings).first()
                    if not provider:
                        provider = (
                            getattr(settings, "conversational_llm_provider", None)
                            or getattr(settings, "agent_provider", None)
                            if settings
                            else None
                        ) or "Ollama"
                    if not model_name:
                        model_name = (
                            getattr(settings, "conversational_llm_model", None)
                            or getattr(settings, "agent_model", None)
                            if settings
                            else None
                        ) or self.current_model
                finally:
                    session.close()

            model_lower = (model_name or "").lower()
            if any(x in model_lower for x in ["embed", "embedding", "nomic-embed"]):
                return (
                    text_content[:40] + "..."
                    if len(text_content) > 40
                    else text_content
                )

            if provider in ("OpenAI", "Anthropic", "OpenRouter", "Groq", "KiloCode", "Google Gemini"):
                return (
                    text_content[:40] + "..."
                    if len(text_content) > 40
                    else text_content
                )

            prompt = f'Create a 2-5 word title for this message. Reply with ONLY the title, nothing else.\n\nMessage: "{text_content}"\n\nTitle:'
            try:
                from ollama import Client

                response = Client().chat(
                    model=model_name, messages=[{"role": "user", "content": prompt}]
                )
                title = response["message"]["content"].strip()
            except Exception as e:
                logger.warning(
                    "Error generating title with Ollama (model: %s): %s", model_name, e
                )
                return (
                    text_content[:40] + "..."
                    if len(text_content) > 40
                    else text_content
                )

            if title.startswith('"') and title.endswith('"'):
                title = title[1:-1]
            if title.startswith("'") and title.endswith("'"):
                title = title[1:-1]
            title = (
                title.replace("**", "")
                .replace("*", "")
                .replace("#", "")
                .replace("`", "")
            )
            for prefix in [
                "Title:",
                "title:",
                "Here's a title:",
                "Short title:",
                "Chat title:",
            ]:
                if title.lower().startswith(prefix.lower()):
                    title = title[len(prefix) :].strip()
            title = title.split("\n")[0].strip()
            if len(title) > 60 or "[" in title or title.count(" ") > 10:
                title = (
                    text_content[:40].strip() + "..."
                    if len(text_content) > 40
                    else text_content
                )
            return title.strip() if title.strip() else text_content[:40] + "..."
        except Exception as e:
            logger.error("Error generating title: %s", e)
            return text_content[:40] + "..." if len(text_content) > 40 else text_content

    def update_chat_title(self, chat_id: int, title: str) -> None:
        session = get_session()
        try:
            chat = session.query(Chat).get(chat_id)
            if chat:
                chat.title = title
                session.commit()
                self.emit("chat_updated", chat_id)
        except Exception as e:
            logger.error("Error updating chat title: %s", e)
        finally:
            session.close()

    # ---- utilities ----

    @staticmethod
    def clean_text(text_content: str) -> str:
        paragraphs = text_content.split("\n")
        cleaned = []
        current = []
        for line in paragraphs:
            line = line.strip()
            if line:
                current.append(line)
            elif current:
                cleaned.append(" ".join(current))
                current = []
        if current:
            cleaned.append(" ".join(current))
        return "\n\n".join(cleaned)
