"""Pydantic request models for chat routes."""
from typing import Optional, List, Dict, Any
from pydantic import BaseModel, ConfigDict, Field

class ChatRequestModel(BaseModel):
    """Base request model for chat API payloads."""

    model_config = ConfigDict(protected_namespaces=())


class SendMessageRequest(ChatRequestModel):
    """Request to send a message"""

    message: str
    agent_message: Optional[str] = None  # LLM-only text when message is a short display brief
    chat_id: Optional[int] = None  # If None, creates new chat
    speak: Optional[bool] = (
        None  # If True, frontend will play TTS after response (web chat)
    )
    provider: Optional[str] = (
        None  # Chat's LLM provider for hot-swap (prefer over DB lookup)
    )
    model_name: Optional[str] = (
        None  # Chat's LLM model for hot-swap (prefer over DB lookup)
    )
    voice_provider: Optional[str] = (
        None  # Chat's TTS voice provider (persist to chat so agent/persona match displayed voice)
    )
    voice_model: Optional[str] = (
        None  # Chat's TTS voice (e.g. Adam); persist to chat so agent says "I'm Adam" not wrong name
    )
    intake_source_message_id: Optional[str] = None
    image_path: Optional[str] = None  # Oracle chat image attachment (from POST /chat-images)
    intake_requested_outcome: Optional[str] = None
    intake_metadata: Optional[Dict[str, Any]] = None
    origin_surface: Optional[str] = None
    origin_request_id: Optional[str] = None
    input_type: Optional[str] = None


class SteerTurnRequest(ChatRequestModel):
    """Plain-English guidance for an active turn; Stop remains separate."""

    message: str


class CreateChatRequest(ChatRequestModel):
    """Request to create a new chat (used by web UI and empty-state / starting form)."""

    skin_name: Optional[str] = None
    oracle_background: Optional[str] = Field(default=None, min_length=1, max_length=255)
    agent_name: Optional[str] = Field(default=None, max_length=80)
    agent_role: str = Field(default="", max_length=4000)
    title: Optional[str] = None
    provider: Optional[str] = None
    model_name: Optional[str] = None
    voice_provider: Optional[str] = None
    voice_model: Optional[str] = None
    starting_question: Optional[str] = None
    project_id: Optional[int] = None
    route_mode: str = "auto"
    execution_profile: str = "code"
    autonomy_level: str = "full"
    speak: Optional[bool] = (
        None  # If True, agent speaks the reply (TTS). Used when starting_question is set.
    )


class UpdateChatRequest(ChatRequestModel):
    """Request to update chat. All fields optional; only provided fields are updated."""

    name: Optional[str] = Field(default=None, max_length=80)
    role: Optional[str] = Field(default=None, max_length=4000)
    skin_name: Optional[str] = None
    oracle_background: Optional[str] = Field(default=None, min_length=1, max_length=255)
    title: Optional[str] = None
    provider: Optional[str] = None
    model_name: Optional[str] = None
    voice_provider: Optional[str] = None
    voice_model: Optional[str] = None
    project_id: Optional[int] = None
    route_mode: Optional[str] = None
    execution_profile: Optional[str] = None
    autonomy_level: Optional[str] = None


class ReadChatRequest(ChatRequestModel):
    reply_id: int = Field(ge=0)


class ChatSidebarOrderRequest(ChatRequestModel):
    chat_ids: list[int] = Field(min_length=1)


class PrimaryAvatarRequest(ChatRequestModel):
    skin_name: str = Field(min_length=1, max_length=128)


class CompactChatRequest(ChatRequestModel):
    """Request to compact a chat into an orchestrator-backed checkpoint."""

    provider: Optional[str] = None
    model_name: Optional[str] = None
    reason: Optional[str] = None


class ForkChatRequest(ChatRequestModel):
    """Request to fork a chat after compacting it."""

    provider: Optional[str] = None
    model_name: Optional[str] = None
    title: Optional[str] = None


class ReadResponseRequest(ChatRequestModel):
    """Spoken-style rewrite of an assistant reply (Read response button)."""

    text: str
    chat_row_id: Optional[int] = None


class SpeakSpokenRequest(ChatRequestModel):
    text: str
    chat_id: Optional[int] = None  # Development thread the spoken text belongs to
    source_row_id: Optional[int] = None  # reply the spoken text summarises
    remote_device: bool = False  # phone read-aloud: stream to the remote app only


class TTSGenerateRequest(ChatRequestModel):
    """Request to generate TTS audio for text"""

    text: str
    provider: Optional[str] = None
    voice: Optional[str] = None
    speed: Optional[float] = 1.0
    format: Optional[str] = "wav"  # "wav" or "mp3"
    chat_id: Optional[int] = (
        None  # If set, use this chat's voice_provider/voice_model when provider/voice not provided
    )
