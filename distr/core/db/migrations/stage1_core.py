"""Stage 1 migrations: core settings, audio/voice, LLM providers, and chat columns."""
import logging
import json
import re
from datetime import datetime
from sqlalchemy import text, inspect
from distr.core.db import engine, Session, Base, Settings
from distr.core.hotkeys import DEFAULTS as HOTKEY_DEFAULTS
from .helpers import ensure_project_removal_schema

logger = logging.getLogger(__name__)


def run_stage1_migrations():
    ensure_project_removal_schema(engine)
    
    # Handle database migration for hands_free_mode column
    try:
        with Session() as session:
            session.execute(text("SELECT hands_free_mode FROM settings LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN hands_free_mode BOOLEAN DEFAULT 0"))
                conn.commit()
                logger.info("Added hands_free_mode column to settings table")
            except Exception as e:
                logger.warning(f"Could not add hands_free_mode column: {e}")

    # Handle database migration for global PTT hotkey columns
    try:
        with Session() as session:
            session.execute(text("SELECT global_ptt_hotkey_enabled FROM settings LIMIT 1"))
    except Exception:
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN global_ptt_hotkey_enabled BOOLEAN DEFAULT 1"))
                conn.commit()
                logger.info("Added global_ptt_hotkey_enabled column to settings table")
            except Exception as e:
                logger.warning(f"Could not add global_ptt_hotkey_enabled column: {e}")

    try:
        with Session() as session:
            session.execute(text("SELECT global_ptt_hotkey_combo FROM settings LIMIT 1"))
    except Exception:
        with engine.connect() as conn:
            try:
                conn.execute(text(f"ALTER TABLE settings ADD COLUMN global_ptt_hotkey_combo VARCHAR DEFAULT '{HOTKEY_DEFAULTS['global_ptt_hotkey_combo']}'"))
                conn.commit()
                logger.info("Added global_ptt_hotkey_combo column to settings table")
            except Exception as e:
                logger.warning(f"Could not add global_ptt_hotkey_combo column: {e}")

    try:
        with Session() as session:
            session.execute(text("SELECT oracle_size_hotkey_decrease_modifier FROM settings LIMIT 1"))
    except Exception:
        with engine.connect() as conn:
            try:
                conn.execute(text(f"ALTER TABLE settings ADD COLUMN oracle_size_hotkey_decrease_modifier VARCHAR DEFAULT '{HOTKEY_DEFAULTS['oracle_size_hotkey_decrease_modifier']}'"))
                conn.commit()
                logger.info("Added oracle_size_hotkey_decrease_modifier column to settings table")
            except Exception as e:
                logger.warning(f"Could not add oracle_size_hotkey_decrease_modifier column: {e}")

    try:
        with Session() as session:
            session.execute(text("SELECT oracle_size_hotkey_decrease_key FROM settings LIMIT 1"))
    except Exception:
        with engine.connect() as conn:
            try:
                conn.execute(text(f"ALTER TABLE settings ADD COLUMN oracle_size_hotkey_decrease_key VARCHAR DEFAULT '{HOTKEY_DEFAULTS['oracle_size_hotkey_decrease_key']}'"))
                conn.commit()
                logger.info("Added oracle_size_hotkey_decrease_key column to settings table")
            except Exception as e:
                logger.warning(f"Could not add oracle_size_hotkey_decrease_key column: {e}")

    try:
        with Session() as session:
            session.execute(text("SELECT oracle_size_hotkey_increase_modifier FROM settings LIMIT 1"))
    except Exception:
        with engine.connect() as conn:
            try:
                conn.execute(text(f"ALTER TABLE settings ADD COLUMN oracle_size_hotkey_increase_modifier VARCHAR DEFAULT '{HOTKEY_DEFAULTS['oracle_size_hotkey_increase_modifier']}'"))
                conn.commit()
                logger.info("Added oracle_size_hotkey_increase_modifier column to settings table")
            except Exception as e:
                logger.warning(f"Could not add oracle_size_hotkey_increase_modifier column: {e}")

    try:
        with Session() as session:
            session.execute(text("SELECT oracle_size_hotkey_increase_key FROM settings LIMIT 1"))
    except Exception:
        with engine.connect() as conn:
            try:
                conn.execute(text(f"ALTER TABLE settings ADD COLUMN oracle_size_hotkey_increase_key VARCHAR DEFAULT '{HOTKEY_DEFAULTS['oracle_size_hotkey_increase_key']}'"))
                conn.commit()
                logger.info("Added oracle_size_hotkey_increase_key column to settings table")
            except Exception as e:
                logger.warning(f"Could not add oracle_size_hotkey_increase_key column: {e}")
    
    # Handle database migration for accepted_eula column
    try:
        with Session() as session:
            session.execute(text("SELECT accepted_eula FROM settings LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN accepted_eula BOOLEAN DEFAULT 0"))
                conn.commit()
                logger.info("Added accepted_eula column to settings table")
            except Exception as e:
                logger.warning(f"Could not add accepted_eula column: {e}")
    
    # Handle database migration for recording_filename column
    try:
        with Session() as session:
            session.execute(text("SELECT recording_filename FROM actions LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE actions ADD COLUMN recording_filename VARCHAR"))
                conn.commit()
                logger.info("Added recording_filename column to actions table")
            except Exception as e:
                logger.warning(f"Could not add recording_filename column: {e}")
    
    # Handle database migration for last_run_date column on actions
    try:
        with Session() as session:
            session.execute(text("SELECT last_run_date FROM actions LIMIT 1"))
    except Exception:
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE actions ADD COLUMN last_run_date DATETIME"))
                conn.commit()
                logger.info("Added last_run_date column to actions table")
            except Exception as e:
                logger.warning(f"Could not add last_run_date column: {e}")
    
    # Handle database migration for chat_voice_enabled column
    try:
        with Session() as session:
            session.execute(text("SELECT chat_voice_enabled FROM settings LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN chat_voice_enabled BOOLEAN DEFAULT 1"))
                conn.commit()
                logger.info("Added chat_voice_enabled column to settings table")
            except Exception as e:
                logger.warning(f"Could not add chat_voice_enabled column: {e}")
    
    # Handle database migration for welcome_greet_me column
    try:
        with Session() as session:
            session.execute(text("SELECT welcome_greet_me FROM settings LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN welcome_greet_me BOOLEAN DEFAULT 1"))
                conn.commit()
                logger.info("Added welcome_greet_me column to settings table")
            except Exception as e:
                logger.warning(f"Could not add welcome_greet_me column: {e}")

    # Handle database migration for telegram_send_online_notice column
    try:
        with Session() as session:
            session.execute(text("SELECT telegram_send_online_notice FROM settings LIMIT 1"))
    except Exception:
        # Lifecycle notices are opt-in; frequent restarts must not spam Telegram.
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN telegram_send_online_notice BOOLEAN DEFAULT 0"))
                conn.commit()
                logger.info("Added telegram_send_online_notice column to settings table")
            except Exception as e:
                logger.warning(f"Could not add telegram_send_online_notice column: {e}")
    
    # Handle database migration for always_confirm_file_operations column
    try:
        with Session() as session:
            session.execute(text("SELECT always_confirm_file_operations FROM settings LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN always_confirm_file_operations BOOLEAN DEFAULT 1"))
                conn.commit()
                logger.info("Added always_confirm_file_operations column to settings table")
            except Exception as e:
                logger.warning(f"Could not add always_confirm_file_operations column: {e}")
    
    # Handle database migration for translation_device column
    try:
        with Session() as session:
            session.execute(text("SELECT translation_device FROM settings LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN translation_device VARCHAR DEFAULT 'System Default'"))
                conn.commit()
                logger.info("Added translation_device column to settings table")
            except Exception as e:
                logger.warning(f"Could not add translation_device column: {e}")
    
    # Handle database migration for transcription_model column
    try:
        with Session() as session:
            session.execute(text("SELECT transcription_model FROM settings LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN transcription_model VARCHAR DEFAULT 'Whisper.cpp (Local & Offline)'"))
                conn.commit()
                logger.info("Added transcription_model column to settings table")
            except Exception as e:
                logger.warning(f"Could not add transcription_model column: {e}")
    
    # Handle database migration for locked_input and locked_output columns
    try:
        with Session() as session:
            session.execute(text("SELECT locked_input FROM settings LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN locked_input VARCHAR DEFAULT 'System Default'"))
                conn.commit()
                logger.info("Added locked_input column to settings table")
            except Exception as e:
                logger.warning(f"Could not add locked_input column: {e}")
    
    try:
        with Session() as session:
            session.execute(text("SELECT locked_output FROM settings LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN locked_output VARCHAR DEFAULT 'System Default'"))
                conn.commit()
                logger.info("Added locked_output column to settings table")
            except Exception as e:
                logger.warning(f"Could not add locked_output column: {e}")
    
    # Handle database migration for locked_input_list and locked_output_list columns
    try:
        with Session() as session:
            session.execute(text("SELECT locked_input_list FROM settings LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN locked_input_list TEXT"))
                conn.commit()
                logger.info("Added locked_input_list column to settings table")
            except Exception as e:
                logger.warning(f"Could not add locked_input_list column: {e}")
    
    try:
        with Session() as session:
            session.execute(text("SELECT locked_output_list FROM settings LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN locked_output_list TEXT"))
                conn.commit()
                logger.info("Added locked_output_list column to settings table")
            except Exception as e:
                logger.warning(f"Could not add locked_output_list column: {e}")
    
    # Handle database migration for vad_threshold column
    try:
        with Session() as session:
            session.execute(text("SELECT vad_threshold FROM settings LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN vad_threshold INTEGER DEFAULT 50"))
                conn.commit()
                logger.info("Added vad_threshold column to settings table")
            except Exception as e:
                logger.warning(f"Could not add vad_threshold column: {e}")
    
    # Handle database migration for rube_enabled column
    try:
        with Session() as session:
            session.execute(text("SELECT rube_enabled FROM settings LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN rube_enabled BOOLEAN DEFAULT 0"))
                conn.commit()
                logger.info("Added rube_enabled column to settings table")
            except Exception as e:
                logger.warning(f"Could not add rube_enabled column: {e}")
    
    # Handle database migration for rube_token column
    try:
        with Session() as session:
            session.execute(text("SELECT rube_token FROM settings LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN rube_token VARCHAR DEFAULT ''"))
                conn.commit()
                logger.info("Added rube_token column to settings table")
            except Exception as e:
                logger.warning(f"Could not add rube_token column: {e}")
    
    # Handle database migration for openrouter_enabled column
    try:
        with Session() as session:
            session.execute(text("SELECT openrouter_enabled FROM settings LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN openrouter_enabled BOOLEAN DEFAULT 0"))
                conn.commit()
                logger.info("Added openrouter_enabled column to settings table")
            except Exception as e:
                logger.warning(f"Could not add openrouter_enabled column: {e}")
    
    # Handle database migration for openrouter_key column
    try:
        with Session() as session:
            session.execute(text("SELECT openrouter_key FROM settings LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN openrouter_key VARCHAR DEFAULT ''"))
                conn.commit()
                logger.info("Added openrouter_key column to settings table")
            except Exception as e:
                logger.warning(f"Could not add openrouter_key column: {e}")
    
    # Handle database migration for groq_enabled column
    try:
        with Session() as session:
            session.execute(text("SELECT groq_enabled FROM settings LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN groq_enabled BOOLEAN DEFAULT 0"))
                conn.commit()
                logger.info("Added groq_enabled column to settings table")
            except Exception as e:
                logger.warning(f"Could not add groq_enabled column: {e}")
    
    # Handle database migration for groq_key column
    try:
        with Session() as session:
            session.execute(text("SELECT groq_key FROM settings LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN groq_key VARCHAR DEFAULT ''"))
                conn.commit()
                logger.info("Added groq_key column to settings table")
            except Exception as e:
                logger.warning(f"Could not add groq_key column: {e}")
    
    # Handle database migration for kilo_enabled column
    try:
        with Session() as session:
            session.execute(text("SELECT kilo_enabled FROM settings LIMIT 1"))
    except Exception:
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN kilo_enabled BOOLEAN DEFAULT 0"))
                conn.commit()
                logger.info("Added kilo_enabled column to settings table")
            except Exception as e:
                logger.warning(f"Could not add kilo_enabled column: {e}")
    
    # Handle database migration for kilo_key column
    try:
        with Session() as session:
            session.execute(text("SELECT kilo_key FROM settings LIMIT 1"))
    except Exception:
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN kilo_key VARCHAR DEFAULT ''"))
                conn.commit()
                logger.info("Added kilo_key column to settings table")
            except Exception as e:
                logger.warning(f"Could not add kilo_key column: {e}")
    
    # Handle database migration for gemini_enabled column
    try:
        with Session() as session:
            session.execute(text("SELECT gemini_enabled FROM settings LIMIT 1"))
    except Exception:
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN gemini_enabled BOOLEAN DEFAULT 0"))
                conn.commit()
                logger.info("Added gemini_enabled column to settings table")
            except Exception as e:
                logger.warning(f"Could not add gemini_enabled column: {e}")
    
    # Handle database migration for gemini_key column
    try:
        with Session() as session:
            session.execute(text("SELECT gemini_key FROM settings LIMIT 1"))
    except Exception:
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN gemini_key VARCHAR DEFAULT ''"))
                conn.commit()
                logger.info("Added gemini_key column to settings table")
            except Exception as e:
                logger.warning(f"Could not add gemini_key column: {e}")

    # Handle database migration for nvidia_enabled column
    try:
        with Session() as session:
            session.execute(text("SELECT nvidia_enabled FROM settings LIMIT 1"))
    except Exception:
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN nvidia_enabled BOOLEAN DEFAULT 0"))
                conn.commit()
                logger.info("Added nvidia_enabled column to settings table")
            except Exception as e:
                logger.warning(f"Could not add nvidia_enabled column: {e}")

    # Handle database migration for nvidia_key column
    try:
        with Session() as session:
            session.execute(text("SELECT nvidia_key FROM settings LIMIT 1"))
    except Exception:
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN nvidia_key VARCHAR DEFAULT ''"))
                conn.commit()
                logger.info("Added nvidia_key column to settings table")
            except Exception as e:
                logger.warning(f"Could not add nvidia_key column: {e}")

    # Handle database migration for pixazo_enabled column
    try:
        with Session() as session:
            session.execute(text("SELECT pixazo_enabled FROM settings LIMIT 1"))
    except Exception:
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN pixazo_enabled BOOLEAN DEFAULT 0"))
                conn.commit()
                logger.info("Added pixazo_enabled column to settings table")
            except Exception as e:
                logger.warning(f"Could not add pixazo_enabled column: {e}")

    # Handle database migration for pixazo_key column
    try:
        with Session() as session:
            session.execute(text("SELECT pixazo_key FROM settings LIMIT 1"))
    except Exception:
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN pixazo_key VARCHAR DEFAULT ''"))
                conn.commit()
                logger.info("Added pixazo_key column to settings table")
            except Exception as e:
                logger.warning(f"Could not add pixazo_key column: {e}")

    # Handle database migration for kie_enabled and kie_key columns
    for col_name, col_def in [("kie_enabled", "BOOLEAN DEFAULT 0"), ("kie_key", "VARCHAR DEFAULT ''")]:
        try:
            with Session() as session:
                session.execute(text(f"SELECT {col_name} FROM settings LIMIT 1"))
        except Exception:
            with engine.connect() as conn:
                try:
                    conn.execute(text(f"ALTER TABLE settings ADD COLUMN {col_name} {col_def}"))
                    conn.commit()
                    logger.info(f"Added {col_name} column to settings table")
                except Exception as e:
                    logger.warning(f"Could not add {col_name} column: {e}")

    # Handle database migration for pixazo_voice column
    try:
        with Session() as session:
            session.execute(text("SELECT pixazo_voice FROM settings LIMIT 1"))
    except Exception:
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN pixazo_voice VARCHAR DEFAULT 'voxcpm'"))
                conn.commit()
                logger.info("Added pixazo_voice column to settings table")
            except Exception as e:
                logger.warning(f"Could not add pixazo_voice column: {e}")

    # Handle database migration for pixazo_dit_steps column
    try:
        with Session() as session:
            session.execute(text("SELECT pixazo_dit_steps FROM settings LIMIT 1"))
    except Exception:
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN pixazo_dit_steps INTEGER DEFAULT 6"))
                conn.commit()
                logger.info("Added pixazo_dit_steps column to settings table")
            except Exception as e:
                logger.warning(f"Could not add pixazo_dit_steps column: {e}")

    # Handle database migration for video_llm_provider column
    try:
        with Session() as session:
            session.execute(text("SELECT video_llm_provider FROM settings LIMIT 1"))
    except Exception:
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN video_llm_provider VARCHAR DEFAULT ''"))
                conn.commit()
                logger.info("Added video_llm_provider column to settings table")
            except Exception as e:
                logger.warning(f"Could not add video_llm_provider column: {e}")

    # Handle database migration for video_llm_model column
    try:
        with Session() as session:
            session.execute(text("SELECT video_llm_model FROM settings LIMIT 1"))
    except Exception:
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN video_llm_model VARCHAR DEFAULT ''"))
                conn.commit()
                logger.info("Added video_llm_model column to settings table")
            except Exception as e:
                logger.warning(f"Could not add video_llm_model column: {e}")

    # Handle database migration for cursor_enabled column
    try:
        with Session() as session:
            session.execute(text("SELECT cursor_enabled FROM settings LIMIT 1"))
    except Exception:
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN cursor_enabled BOOLEAN DEFAULT 0"))
                conn.commit()
                logger.info("Added cursor_enabled column to settings table")
            except Exception as e:
                logger.warning(f"Could not add cursor_enabled column: {e}")

    # Handle database migration for cursor_key column
    try:
        with Session() as session:
            session.execute(text("SELECT cursor_key FROM settings LIMIT 1"))
    except Exception:
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN cursor_key VARCHAR DEFAULT ''"))
                conn.commit()
                logger.info("Added cursor_key column to settings table")
            except Exception as e:
                logger.warning(f"Could not add cursor_key column: {e}")
    
    # Handle database migration for model_name column in chats table
    try:
        with Session() as session:
            session.execute(text("SELECT model_name FROM chats LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE chats ADD COLUMN model_name VARCHAR DEFAULT NULL"))
                conn.commit()
                logger.info("Added model_name column to chats table")
            except Exception as e:
                logger.warning(f"Could not add model_name column: {e}")
    
    # Handle database migration for provider column in chats table
    try:
        with Session() as session:
            session.execute(text("SELECT provider FROM chats LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE chats ADD COLUMN provider VARCHAR DEFAULT NULL"))
                conn.commit()
                logger.info("Added provider column to chats table")
            except Exception as e:
                logger.warning(f"Could not add provider column: {e}")
    
    # Handle database migration for openai_voice column
    try:
        with Session() as session:
            session.execute(text("SELECT openai_voice FROM settings LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN openai_voice VARCHAR DEFAULT 'alloy'"))
                conn.commit()
                logger.info("Added openai_voice column to settings table")
            except Exception as e:
                logger.warning(f"Could not add openai_voice column: {e}")

    # Handle database migration for f5tts_voice column
    try:
        with Session() as session:
            session.execute(text("SELECT f5tts_voice FROM settings LIMIT 1"))
    except Exception:
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN f5tts_voice VARCHAR DEFAULT 'default'"))
                conn.commit()
                logger.info("Added f5tts_voice column to settings table")
            except Exception as e:
                logger.warning(f"Could not add f5tts_voice column: {e}")

    # Handle database migration for voxcpm_voice column
    try:
        with Session() as session:
            session.execute(text("SELECT voxcpm_voice FROM settings LIMIT 1"))
    except Exception:
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN voxcpm_voice VARCHAR DEFAULT 'default'"))
                conn.commit()
                logger.info("Added voxcpm_voice column to settings table")
            except Exception as e:
                logger.warning(f"Could not add voxcpm_voice column: {e}")

    # Handle database migration for supertonic_voice column
    try:
        with Session() as session:
            session.execute(text("SELECT supertonic_voice FROM settings LIMIT 1"))
    except Exception:
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN supertonic_voice VARCHAR DEFAULT 'M1'"))
                conn.commit()
                logger.info("Added supertonic_voice column to settings table")
            except Exception as e:
                logger.warning(f"Could not add supertonic_voice column: {e}")

    # Handle database migration for chatterbox_voice column
    try:
        with Session() as session:
            session.execute(text("SELECT chatterbox_voice FROM settings LIMIT 1"))
    except Exception:
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN chatterbox_voice VARCHAR DEFAULT 'default'"))
                conn.commit()
                logger.info("Added chatterbox_voice column to settings table")
            except Exception as e:
                logger.warning(f"Could not add chatterbox_voice column: {e}")

    # Handle database migration for coqui_voice column (Coqui TTS offline voices)
    try:
        with Session() as session:
            session.execute(text("SELECT coqui_voice FROM settings LIMIT 1"))
    except Exception:
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN coqui_voice VARCHAR DEFAULT 'p225'"))
                conn.commit()
                logger.info("Added coqui_voice column to settings table")
            except Exception as e:
                logger.warning(f"Could not add coqui_voice column: {e}")

    # Legacy settings columns: qwen3_voice is unused since Qwen3-TTS was removed; kept so existing databases still load. replicate_* columns are still in use.
    for col, dtype, default in [
        ("qwen3_voice", "VARCHAR", "'aiden'"),
        ("replicate_api_token", "VARCHAR", "''"),
        ("replicate_enabled", "BOOLEAN", "0"),
    ]:
        try:
            with Session() as session:
                session.execute(text(f"SELECT {col} FROM settings LIMIT 1"))
        except Exception:
            with engine.connect() as conn:
                try:
                    conn.execute(text(f"ALTER TABLE settings ADD COLUMN {col} {dtype} DEFAULT {default}"))
                    conn.commit()
                    logger.info("Added %s column to settings table", col)
                except Exception as e:
                    logger.warning("Could not add %s column: %s", col, e)

    # ElevenLabs voice_settings (only used when voice_provider is ElevenLabs)
    for col, default in [
        ("elevenlabs_stability", "0.5"),
        ("elevenlabs_similarity_boost", "0.6"),
        ("elevenlabs_style", "0.25"),
        ("elevenlabs_use_speaker_boost", "1"),
    ]:
        try:
            with Session() as session:
                session.execute(text(f"SELECT {col} FROM settings LIMIT 1"))
        except Exception:
            with engine.connect() as conn:
                try:
                    dtype = "BOOLEAN" if "speaker_boost" in col else "REAL"
                    conn.execute(text(f"ALTER TABLE settings ADD COLUMN {col} {dtype} DEFAULT {default}"))
                    conn.commit()
                    logger.info(f"Added {col} column to settings table")
                except Exception as e:
                    logger.warning(f"Could not add {col} column: {e}")

    # Handle database migration for conversational_llm_provider column
    try:
        with Session() as session:
            session.execute(text("SELECT conversational_llm_provider FROM settings LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN conversational_llm_provider VARCHAR DEFAULT 'Ollama'"))
                conn.commit()
                logger.info("Added conversational_llm_provider column to settings table")
            except Exception as e:
                logger.warning(f"Could not add conversational_llm_provider column: {e}")
    
    # Handle database migration for conversational_llm_model column
    try:
        with Session() as session:
            session.execute(text("SELECT conversational_llm_model FROM settings LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN conversational_llm_model VARCHAR DEFAULT ''"))
                conn.commit()
                logger.info("Added conversational_llm_model column to settings table")
            except Exception as e:
                logger.warning(f"Could not add conversational_llm_model column: {e}")
    
    # Handle database migration for coding_llm_provider column
    try:
        with Session() as session:
            session.execute(text("SELECT coding_llm_provider FROM settings LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN coding_llm_provider VARCHAR DEFAULT 'Ollama'"))
                conn.commit()
                logger.info("Added coding_llm_provider column to settings table")
            except Exception as e:
                logger.warning(f"Could not add coding_llm_provider column: {e}")
    
    # Handle database migration for coding_llm_model column
    try:
        with Session() as session:
            session.execute(text("SELECT coding_llm_model FROM settings LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN coding_llm_model VARCHAR DEFAULT ''"))
                conn.commit()
                logger.info("Added coding_llm_model column to settings table")
            except Exception as e:
                logger.warning(f"Could not add coding_llm_model column: {e}")

    # Handle database migration for workflow/legacy workflow LLM columns
    for _col, _default in [
        ("step_runner_llm_provider", "''"),
        ("step_runner_llm_model", "''"),
    ]:
        try:
            with Session() as session:
                session.execute(text(f"SELECT {_col} FROM settings LIMIT 1"))
        except Exception:
            with engine.connect() as conn:
                try:
                    conn.execute(text(f"ALTER TABLE settings ADD COLUMN {_col} VARCHAR DEFAULT {_default}"))
                    conn.commit()
                    logger.info("Added %s column to settings table", _col)
                except Exception as e:
                    logger.warning("Could not add %s column: %s", _col, e)

    # Handle database migration for vision_llm_provider column
    try:
        with Session() as session:
            session.execute(text("SELECT vision_llm_provider FROM settings LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN vision_llm_provider VARCHAR DEFAULT 'Ollama'"))
                conn.commit()
                logger.info("Added vision_llm_provider column to settings table")
            except Exception as e:
                logger.warning(f"Could not add vision_llm_provider column: {e}")
    
    # Handle database migration for vision_llm_model column
    try:
        with Session() as session:
            session.execute(text("SELECT vision_llm_model FROM settings LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN vision_llm_model VARCHAR DEFAULT ''"))
                conn.commit()
                logger.info("Added vision_llm_model column to settings table")
            except Exception as e:
                logger.warning(f"Could not add vision_llm_model column: {e}")
    
    # Handle database migration for image_llm_provider column
    try:
        with Session() as session:
            session.execute(text("SELECT image_llm_provider FROM settings LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN image_llm_provider VARCHAR DEFAULT 'Ollama'"))
                conn.commit()
                logger.info("Added image_llm_provider column to settings table")
            except Exception as e:
                logger.warning(f"Could not add image_llm_provider column: {e}")
    
    # Handle database migration for image_llm_model column
    try:
        with Session() as session:
            session.execute(text("SELECT image_llm_model FROM settings LIMIT 1"))
    except Exception:
        # Column doesn't exist, add it
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN image_llm_model VARCHAR DEFAULT ''"))
                conn.commit()
                logger.info("Added image_llm_model column to settings table")
            except Exception as e:
                logger.warning(f"Could not add image_llm_model column: {e}")

    # Handle database migration for computer_use LLM columns
    for _col, _default in [("computer_use_provider", "''"), ("computer_use_model", "''"),
                       ("live_provider", "''"), ("live_model", "''")]:
        try:
            with Session() as session:
                session.execute(text(f"SELECT {_col} FROM settings LIMIT 1"))
        except Exception:
            with engine.connect() as conn:
                try:
                    conn.execute(text(f"ALTER TABLE settings ADD COLUMN {_col} VARCHAR DEFAULT {_default}"))
                    conn.commit()
                    logger.info("Added %s column to settings table", _col)
                except Exception as e:
                    logger.warning("Could not add %s column: %s", _col, e)

    # Decisions Live spoken replies toggle (Enable TTS response), off by default
    try:
        with Session() as session:
            session.execute(text("SELECT live_tts_enabled FROM settings LIMIT 1"))
    except Exception:
        with engine.connect() as conn:
            try:
                conn.execute(text("ALTER TABLE settings ADD COLUMN live_tts_enabled BOOLEAN DEFAULT 0"))
                conn.commit()
                logger.info("Added live_tts_enabled column to settings table")
            except Exception as e:
                logger.warning("Could not add live_tts_enabled column: %s", e)

    # Basejump Live speed profile, confirmation policy, budget cap, and cost/speed engine controls
    for _col_name, _col_ddl in (
        ("live_profile", "TEXT DEFAULT 'balanced'"),
        ("live_confirm_policy", "TEXT DEFAULT 'destructive'"),
        ("live_budget_cap_usd", "REAL DEFAULT 1.0"),
        ("live_no_auto_stop", "BOOLEAN DEFAULT 1"),
        ("live_socket_mode", "TEXT DEFAULT 'turn_scoped'"),
        ("live_idle_sleep_s", "REAL DEFAULT 3.5"),
        ("live_capture_max_width", "INTEGER DEFAULT 1280"),
        ("live_zero_idle_frames", "BOOLEAN DEFAULT 1"),
        ("live_local_reflexes", "BOOLEAN DEFAULT 1"),
        ("live_predictive_cursor", "BOOLEAN DEFAULT 1"),
        ("live_roi_crop_enabled", "BOOLEAN DEFAULT 1"),
        ("live_deictic_mouse_enabled", "BOOLEAN DEFAULT 1"),
        ("live_menubar_reflexes_enabled", "BOOLEAN DEFAULT 1"),
        ("live_tts_route_agent", "BOOLEAN DEFAULT 0"),
        ("live_voice_captions_enabled", "BOOLEAN DEFAULT 0"),
        ("live_screen_annotations_enabled", "BOOLEAN DEFAULT 1"),
    ):
        try:
            with Session() as session:
                session.execute(text(f"SELECT {_col_name} FROM settings LIMIT 1"))
        except Exception:
            with engine.connect() as conn:
                try:
                    conn.execute(text(f"ALTER TABLE settings ADD COLUMN {_col_name} {_col_ddl}"))
                    conn.commit()
                    logger.info("Added %s column to settings table", _col_name)
                except Exception as e:
                    logger.warning("Could not add %s column: %s", _col_name, e)

