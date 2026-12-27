"""
LLMs routes — /llms, /llms/*, /ollama/*
"""
import asyncio
import logging
from typing import Callable
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from ._shared import OllamaPullRequest, LLMSettings, route_handler

logger = logging.getLogger(__name__)


class LayaActionRequest(BaseModel):
    action: str


def _is_available_model_entry(model) -> bool:
    """Return True unless the provider marks this model/endpoint unavailable."""
    if not isinstance(model, dict):
        return True

    explicit_false_flags = (
        model.get("available"),
        model.get("is_available"),
        model.get("isAvailable"),
        model.get("enabled"),
        model.get("is_enabled"),
    )
    if any(flag is False for flag in explicit_false_flags):
        return False

    status = str(model.get("status") or "").strip().lower()
    if status in {"unavailable", "disabled", "inactive", "offline", "deprecated"}:
        return False

    availability = str(model.get("availability") or "").strip().lower()
    if availability in {"unavailable", "disabled", "inactive", "offline"}:
        return False

    return True


def _catalog_cache_key(provider_key: str, llm_type: str) -> str:
    """Model-catalog cache key. Media providers are fetched per modality (image/video),
    so they must not share one cache file across Image and Video Generation."""
    if provider_key in {"pixazo", "kie"} and llm_type in {"image", "video"}:
        return f"{provider_key}_{llm_type}"
    return provider_key


_CLOUD_ONLY_MODEL_PREFIXES = (
    "gpt-",
    "o1-",
    "o3-",
    "o4-",
    "o5-",
    "astra",
    "claude-",
    "gemini-",
    "openai/",
    "anthropic/",
    "google/",
    "deepseek/",
    "x-ai/",
    "mistralai/",
)


def _sanitize_provider_model_pair(provider: str, model: str) -> tuple[str, str]:
    """Prevent disabled providers or Ollama from retaining foreign cloud model IDs."""
    prov = (provider or "").strip().lower()
    mod = (model or "").strip()
    if not prov:
        return "", ""
    if prov == "ollama" and mod.lower().startswith(_CLOUD_ONLY_MODEL_PREFIXES):
        return prov, ""
    return prov, mod


def _supports_llm_type(model, llm_type: str, provider_key: str) -> bool:
    """Return True when a catalog model is suitable for the requested LLM type."""
    if llm_type == "planning":
        # Plan consumes text JSON, and its own services apply validated changes.
        # Tool calling is not required. Do not offer non-chat endpoints merely
        # because a provider omitted its supports_tools flag.
        row = model if isinstance(model, dict) else {"id": str(model)}
        ident = str(row.get("id") or row.get("name") or "").lower()
        excluded = ("embedding", "rerank", "moderation", "whisper", "transcribe",
                    "transcription", "realtime", "tts", "dall-e", "gpt-image")
        if any(token in ident for token in excluded):
            return False
        inputs = row.get("input_modalities") or []
        outputs = row.get("output_modalities") or []
        if inputs and "text" not in {str(value).lower() for value in inputs}:
            return False
        if outputs and "text" not in {str(value).lower() for value in outputs}:
            return False
        return True
    if not isinstance(model, dict):
        if llm_type in {"conversational", "coding", "workflow", "step_runner", "kanban",
                        "vision", "computer_use"}:
            return _is_text_chat_model(model, provider_key, llm_type)
        return llm_type != "image"

    model_id = str(model.get("id") or model.get("name") or "").strip().lower()
    input_modalities = [str(x).lower() for x in (model.get("input_modalities") or [])]
    output_modalities = [str(x).lower() for x in (model.get("output_modalities") or [])]
    supports_tools = bool(model.get("supports_tools", not (provider_key == "ollama")))

    if llm_type in {"conversational", "coding", "workflow", "step_runner", "kanban"}:
        return supports_tools and _is_text_chat_model(model, provider_key, llm_type)
    if llm_type in {"vision", "computer_use"}:
        if "image" not in input_modalities:
            return False
        # Must answer in text: drop image/video generators, speech, embeddings and deciders.
        if output_modalities and "text" not in output_modalities:
            return False
        if set(output_modalities) & {"image", "video"}:
            return False
        return _is_text_chat_model(model, provider_key, llm_type)
    if llm_type == "video":
        if "video" not in output_modalities:
            return False
        return "text-to-image" not in model_id and not model_id.endswith("/image")
    if llm_type != "image":
        return True

    if "image" in output_modalities:
        return (
            "video" not in output_modalities
            and not model_id.startswith("openrouter/auto")
            and "music" not in model_id
        )

    # Provider-specific fallbacks for image generation when catalog metadata is incomplete.
    if provider_key == "openai":
        return (
            model_id.startswith("gpt-image-")
            or model_id in {"dall-e-2", "dall-e-3"}
        )
    if provider_key == "openrouter":
        return (
            "-image" in model_id
            or model_id.endswith("/image")
            or "image-gen" in model_id
            or "imagen" in model_id
        )
    if provider_key == "ollama":
        return any(token in model_id for token in (
            "flux",
            "sdxl",
            "stable-diffusion",
            "dreamshaper",
            "playground",
        ))

    return False


# Model-name markers for endpoints that are not text chat models. Some catalogs
# (notably Gemini) report every model as text-in / text-out with tools, so the
# name is the only reliable signal for these.
_NON_CHAT_MODEL_TOKENS = (
    "embedding", "rerank", "moderation", "whisper", "transcribe", "transcription",
    "realtime", "tts", "native-audio", "-live", "live-", "translate", "nano-banana",
    "imagen", "dall-e", "gpt-image", "robotics", "decision", "decider", "gliner",
    "nvclip", "detector", "calibration", "computer-use", "lyria", "music",
)
_MEDIA_ONLY_OUTPUTS = {"image", "video", "audio", "speech", "embeddings", "decisions"}


def _model_row(model) -> dict:
    return model if isinstance(model, dict) else {"id": str(model or "")}


def _model_ident(model) -> str:
    row = _model_row(model)
    return str(row.get("id") or row.get("name") or "").strip().lower()


def _outputs(model) -> set[str]:
    return {str(x).lower() for x in (_model_row(model).get("output_modalities") or [])}


def _is_image_generation_model(model, provider_key: str) -> bool:
    ident = _model_ident(model)
    outputs = _outputs(model)
    if "image" in outputs and "video" not in outputs:
        # Routers (openrouter/auto*) are not image generators.
        return not ident.startswith("openrouter/auto")
    if provider_key == "gemini" or ident.startswith("google/gemini"):
        return ident.endswith("-image") or "-image-preview" in ident or "nano-banana" in ident
    return False


def _is_text_chat_model(model, provider_key: str, llm_type: str = "") -> bool:
    """True for models that answer in text (chat / coding / planning work)."""
    ident = _model_ident(model)
    tokens = _NON_CHAT_MODEL_TOKENS
    if llm_type == "computer_use":
        # Computer-use models belong on the Computer Use tab.
        tokens = tuple(t for t in tokens if t != "computer-use")
    outputs = _outputs(model)
    if outputs and "text" not in outputs:
        return False
    if outputs & {"image", "video"}:
        return False
    if any(token in ident for token in tokens):
        return False
    if "gemini-omni" in ident:
        return False
    if _is_image_generation_model(model, provider_key):
        return False
    if provider_key in {"pixazo", "kie"}:
        return False
    return True


def _category_for_llm_type(llm_type: str) -> str:
    llm_type = (llm_type or "").strip().lower()
    if llm_type in {"coding"}:
        return "coding"
    if llm_type in {"vision"}:
        return "vision"
    if llm_type in {"image"}:
        return "image_generation"
    return "tool_calling"


def _live_settings_payload(settings) -> dict:
    """Live provider/model for LLMs > Computer Use / Live, with the effective default resolved."""
    from distr.core.agent.services.s2s import resolve_live_s2s_selection

    effective = resolve_live_s2s_selection(settings)
    return {
        "live_provider": (settings.get("live_provider") or "").strip().lower(),
        "live_model": (settings.get("live_model") or "").strip(),
        "live_tts_enabled": bool(settings.get("live_tts_enabled", False)),
        "live_effective_provider": effective.provider if effective else "",
        "live_effective_model": effective.model if effective else "",
        "live_effective_label": effective.label if effective else "",
    }


def register_routes(router, templates):
    # OpenAI batch model is selectable; live hands-free always pairs with gpt-live-transcribe.
    # Labels are parsed by resolve_stt_config() (model before '+' inside parentheses).
    _STT_CHOICES = {
        "parakeet_v3": "Parakeet v3 (Local ONNX · Recommended)",
        "whisper_onnx_small": "Whisper Small (Local ONNX)",
        "canary_180m_flash": "Canary 180M Flash (Local ONNX)",
        "whisper_onnx_turbo": "Whisper Turbo (Local ONNX)",
        "vosk": "Vosk (Local & Offline)",
        "whisper": "Whisper.cpp (Local & Offline)",
        "assemblyai": "AssemblyAI (assemblyai-stt-3.7)",
        "openai_gpt-transcribe": "OpenAI (gpt-transcribe + gpt-live-transcribe)",
        "openai_gpt-4o-transcribe": "OpenAI (gpt-4o-transcribe + gpt-live-transcribe)",
        "openai_gpt-4o-mini-transcribe": "OpenAI (gpt-4o-mini-transcribe + gpt-live-transcribe)",
        "openai_whisper-1": "OpenAI (whisper-1 + gpt-live-transcribe)",
        # Legacy id kept for older clients; maps to current recommended pair.
        "openai_whisper": "OpenAI (gpt-transcribe + gpt-live-transcribe)",
    }

    def _stt_short_from_full(raw: str) -> str:
        raw = (raw or "Whisper.cpp (Local & Offline)").strip()
        stt_map_to_short = {
            "parakeet v3 (local onnx)": "parakeet_v3",
            "parakeet:v3": "parakeet_v3",
            "whisper small (local onnx)": "whisper_onnx_small",
            "whisper:small": "whisper_onnx_small",
            "canary 180m flash (local onnx)": "canary_180m_flash",
            "canary:180m-flash": "canary_180m_flash",
            "whisper turbo (local onnx)": "whisper_onnx_turbo",
            "whisper:turbo": "whisper_onnx_turbo",
            "vosk (local & offline)": "vosk",
            "vosk (offline)": "vosk",
            "whisper.cpp (local & offline)": "whisper",
            "assemblyai (universal-2)": "assemblyai",
            "assemblyai (universal-3-5-pro)": "assemblyai",
            "assemblyai (nano)": "assemblyai",
            "assemblyai (best)": "assemblyai",
            "openai whisper (whisper-1)": "openai_whisper-1",
            "openai (gpt-transcribe + gpt-live-transcribe)": "openai_gpt-transcribe",
            "openai (gpt-4o-transcribe + gpt-live-transcribe)": "openai_gpt-4o-transcribe",
            "openai (gpt-4o-mini-transcribe + gpt-live-transcribe)": "openai_gpt-4o-mini-transcribe",
            "openai (whisper-1 + gpt-live-transcribe)": "openai_whisper-1",
        }
        lowered = raw.lower()
        if lowered in stt_map_to_short:
            return stt_map_to_short[lowered]
        if "openai" in lowered:
            # Prefer specific batch model id when present in the label.
            for model_id, choice_id in (
                ("gpt-4o-mini-transcribe", "openai_gpt-4o-mini-transcribe"),
                ("gpt-4o-transcribe", "openai_gpt-4o-transcribe"),
                ("gpt-transcribe", "openai_gpt-transcribe"),
                ("whisper-1", "openai_whisper-1"),
            ):
                if model_id in lowered:
                    return choice_id
            return "openai_gpt-transcribe"
        if "assemblyai" in lowered:
            return "assemblyai"
        if "vosk" in lowered:
            return "vosk"
        return "whisper"

    def _stt_option_available(settings: dict, stt_id: str) -> tuple[bool, str]:
        if stt_id in {"parakeet_v3", "whisper_onnx_small", "canary_180m_flash", "whisper_onnx_turbo"}:
            from distr.core.audio.onnx_local_speech import runtime_available

            if runtime_available():
                return True, ""
            return False, "Install onnx-asr==0.13.0 to enable local ONNX speech models."
        if stt_id == "assemblyai":
            if settings.get("assemblyai_enabled") and (settings.get("assemblyai_key") or "").strip():
                return True, ""
            return False, "AssemblyAI needs an enabled API key in API Keys."
        if stt_id.startswith("openai"):
            if settings.get("openai_enabled") and (settings.get("openai_key") or "").strip():
                return True, ""
            return False, "OpenAI transcription needs an enabled OpenAI API key in API Keys."
        return True, ""

    def _available_stt_options(settings: dict) -> tuple[list[dict], dict]:
        options = []
        hidden = {}
        # Hide legacy openai_whisper alias from the dropdown (same label as openai_gpt-transcribe).
        visible_ids = [k for k in _STT_CHOICES if k != "openai_whisper"]
        for stt_id in visible_ids:
            label = _STT_CHOICES[stt_id]
            available, reason = _stt_option_available(settings, stt_id)
            item = {"id": stt_id, "name": label, "available": available, "reason": reason}
            if available:
                options.append(item)
            else:
                hidden[stt_id] = item
        return options, hidden

    def _fallback_stt_choice(options: list[dict]) -> str:
        preferred = ("parakeet_v3", "whisper", "vosk")
        ids = {o["id"] for o in options}
        for stt_id in preferred:
            if stt_id in ids:
                return stt_id
        return options[0]["id"] if options else "whisper"

    @router.get("/llms")
    @route_handler("load LLMs settings")
    async def get_llms_settings():
        """Get current LLMs settings from DB (conversational_llm_*, coding_llm_*, vision_llm_*, image_llm_*)."""
        from distr.core.laya_runtime import get_mode
        from distr.core.settings import load_settings_from_db
        from distr.core.agent.constants import DEFAULT_OLLAMA_MODELS_BY_TYPE
        settings = load_settings_from_db()

        def _provider(val):
            return (val or "ollama").strip().lower()

        def _model(val, llm_type=None):
            m = (val or "").strip()
            if not m and llm_type:
                m = DEFAULT_OLLAMA_MODELS_BY_TYPE.get(llm_type, "")
            return m

        _raw_stt = (settings.get("transcription_model") or "Whisper.cpp (Local & Offline)").strip()
        _stt_short = _stt_short_from_full(_raw_stt)
        if _stt_short == "openai_whisper":
            _stt_short = "openai_gpt-transcribe"
        _stt_options, _hidden_stt_options = _available_stt_options(settings)
        _stt_unavailable = _hidden_stt_options.get(_stt_short)
        if _stt_unavailable:
            _stt_short = _fallback_stt_choice(_stt_options)

        from distr.core.project_cli_backends import normalize_route_backend_id

        _vis_prov, _vis_mod = _sanitize_provider_model_pair(
            _provider(settings.get("vision_llm_provider")),
            _model(settings.get("vision_llm_model"), "vision"),
        )
        _vid_prov, _vid_mod = _sanitize_provider_model_pair(
            (settings.get("video_llm_provider") or "").strip().lower(),
            (settings.get("video_llm_model") or "").strip(),
        )
        _cu_prov, _cu_mod = _sanitize_provider_model_pair(
            (settings.get("computer_use_provider") or "").strip().lower(),
            (settings.get("computer_use_model") or "").strip(),
        )

        return JSONResponse({
            "stt_model": _stt_short,
            "stt_options": _stt_options,
            "stt_unavailable": _stt_unavailable,
            "conversational_provider": _provider(settings.get("conversational_llm_provider")),
            "conversational_model": _model(settings.get("conversational_llm_model"), "conversational"),
            "coding_provider": _provider(settings.get("coding_llm_provider")),
            "coding_model": _model(settings.get("coding_llm_model"), "coding"),
            "vision_provider": _vis_prov,
            "vision_model": _vis_mod,
            "image_provider": _provider(settings.get("image_llm_provider")),
            "image_model": _model(settings.get("image_llm_model"), "image"),
            "video_provider": _vid_prov,
            "video_model": _vid_mod,
            "computer_use_provider": _cu_prov,
            "computer_use_model": _cu_mod,
            **_live_settings_payload(settings),
            "project_cli_low_backend": normalize_route_backend_id(settings.get("project_cli_low_backend") or "cursor"),
            "project_cli_low_model": (settings.get("project_cli_low_model") or "auto").strip(),
            "project_cli_medium_backend": normalize_route_backend_id(settings.get("project_cli_medium_backend") or "codex"),
            "project_cli_medium_model": (settings.get("project_cli_medium_model") or "auto").strip(),
            "project_cli_high_backend": normalize_route_backend_id(settings.get("project_cli_high_backend") or "codex"),
            "project_cli_high_model": (settings.get("project_cli_high_model") or "gpt-5.3-codex").strip(),
            "project_cli_low_codex_intelligence": (settings.get("project_cli_low_codex_intelligence") or "").strip(),
            "project_cli_low_codex_speed": (settings.get("project_cli_low_codex_speed") or "").strip(),
            "project_cli_medium_codex_intelligence": (settings.get("project_cli_medium_codex_intelligence") or "").strip(),
            "project_cli_medium_codex_speed": (settings.get("project_cli_medium_codex_speed") or "").strip(),
            "project_cli_high_codex_intelligence": (settings.get("project_cli_high_codex_intelligence") or "").strip(),
            "project_cli_high_codex_speed": (settings.get("project_cli_high_codex_speed") or "").strip(),
            # Read-only here; edited in Workflows -> Complexity routing.
            **{
                f"project_cli_{level}_{suffix}": str(settings.get(f"project_cli_{level}_{suffix}") or "").strip()
                for level in ("low", "medium", "high")
                for suffix in ("model_provider", "fallback_backend", "fallback_model", "fallback_model_provider")
            },
            **{f"project_cli_{level}_auto": bool(settings.get(f"project_cli_{level}_auto")) for level in ("low", "medium", "high")},
            "laya_mode": get_mode(),
            "instant_dictation": settings.get("instant_dictation", True),
        })

    @router.post("/llms")
    @route_handler("save LLMs settings")
    async def save_llms_settings(settings_data: LLMSettings):
        """Save LLMs settings to DB."""
        from distr.core.laya_runtime import get_mode
        from distr.core.settings import load_settings_from_db, save_settings_to_db

        settings = load_settings_from_db()

        def _agent_llm_settings_fingerprint(s: dict) -> tuple:
            """Stable tuple of LLMs-tab fields that affect the running agent or tools.

            Excludes ``transcription_model`` on purpose: the speech-to-text model has
            its own dedicated notification (``notify_stt_model_saved_for_running_agent``)
            which swaps only the STT processor. Including it here made an STT-only save
            also fire a conversational-LLM/TTS hot-swap, churning the pipeline and
            breaking live dictation capture.
            """
            return (
                (s.get("conversational_llm_provider") or "ollama").strip().lower(),
                (s.get("conversational_llm_model") or "").strip(),
                (s.get("coding_llm_provider") or "ollama").strip().lower(),
                (s.get("coding_llm_model") or "").strip(),
                (s.get("vision_llm_provider") or "ollama").strip().lower(),
                (s.get("vision_llm_model") or "").strip(),
                (s.get("image_llm_provider") or "ollama").strip().lower(),
                (s.get("image_llm_model") or "").strip(),
                (s.get("video_llm_provider") or "").strip().lower(),
                (s.get("video_llm_model") or "").strip(),
                (s.get("computer_use_provider") or "").strip().lower(),
                (s.get("computer_use_model") or "").strip(),
                (s.get("project_cli_low_backend") or "").strip().lower(),
                (s.get("project_cli_low_model") or "").strip(),
                (s.get("project_cli_medium_backend") or "").strip().lower(),
                (s.get("project_cli_medium_model") or "").strip(),
                (s.get("project_cli_high_backend") or "").strip().lower(),
                (s.get("project_cli_high_model") or "").strip(),
                get_mode(),
            )

        _fp_before = _agent_llm_settings_fingerprint(settings)

        _stt = (settings_data.stt_model or "whisper").strip().lower()
        if _stt == "openai_whisper":
            _stt = "openai_gpt-transcribe"
        _stt_options, _hidden_stt_options = _available_stt_options(settings)
        _stt_available_ids = {o["id"] for o in _stt_options}
        if _stt not in _STT_CHOICES:
            _stt = "whisper"
        if _stt not in _stt_available_ids:
            reason = (_hidden_stt_options.get(_stt) or {}).get("reason") or "This speech-to-text backend is not available."
            return JSONResponse({"detail": reason}, status_code=400)
        settings["transcription_model"] = _STT_CHOICES.get(_stt, "Whisper.cpp (Local & Offline)")
        conv_provider = (settings_data.conversational_provider or "ollama").strip()
        conv_model = (settings_data.conversational_model or "").strip()

        from distr.core.openai_s2s import is_openai_s2s_model, strip_realtime_from_settings_models

        s2s_selected = is_openai_s2s_model(conv_model)
        if s2s_selected:
            # S2S is chat-scoped: stamp loaded chat only; never poison global Completions defaults.
            from distr.core.chat import ChatService
            chat_id = ChatService.get_current_chat_id()
            if chat_id:
                try:
                    from distr.core.db import get_session, Chat
                    with get_session() as db:
                        chat = db.get(Chat, int(chat_id))
                        if chat:
                            chat.provider = "openai"
                            chat.model_name = conv_model
                            db.commit()
                except Exception as exc:
                    logger.warning("Could not stamp S2S model on loaded chat: %s", exc)
            # Keep existing Completions globals; do not write Realtime into them
            strip_realtime_from_settings_models(settings)
        else:
            settings["conversational_llm_provider"] = conv_provider
            settings["conversational_llm_model"] = conv_model
            # Sync legacy fields
            settings["llm_provider"] = settings["conversational_llm_provider"]
            settings["llm_model"] = settings["conversational_llm_model"]
            settings["agent_provider"] = settings["conversational_llm_provider"]
            settings["agent_model"] = settings["conversational_llm_model"]
            strip_realtime_from_settings_models(settings)
        coding_p, coding_m = _sanitize_provider_model_pair(settings_data.coding_provider or "ollama", settings_data.coding_model or "")
        vision_p, vision_m = _sanitize_provider_model_pair(settings_data.vision_provider or "ollama", settings_data.vision_model or "")
        image_p, image_m = _sanitize_provider_model_pair(settings_data.image_provider or "ollama", settings_data.image_model or "")
        video_p, video_m = _sanitize_provider_model_pair(settings_data.video_provider or "", settings_data.video_model or "")
        cu_p, cu_m = _sanitize_provider_model_pair(settings_data.computer_use_provider or "", settings_data.computer_use_model or "")
        settings["coding_llm_provider"] = coding_p
        settings["coding_llm_model"] = coding_m
        settings["vision_llm_provider"] = vision_p
        settings["vision_llm_model"] = vision_m
        settings["image_llm_provider"] = image_p
        settings["image_llm_model"] = image_m
        settings["video_llm_provider"] = video_p
        settings["video_llm_model"] = video_m
        settings["computer_use_provider"] = cu_p
        settings["computer_use_model"] = cu_m
        # Decisions Live provider/model (LLMs > Computer Use / Live). Only written when sent.
        if settings_data.live_provider is not None or settings_data.live_model is not None:
            live_p = (settings_data.live_provider or "").strip().lower()
            live_m = (settings_data.live_model or "").strip()
            if live_p and live_m:
                from distr.core.agent.services.s2s import DEFAULT_LIVE_S2S_MODELS
                if not any(o.provider == live_p and o.model == live_m for o in DEFAULT_LIVE_S2S_MODELS):
                    live_p, live_m = "", ""
            else:
                live_p, live_m = "", ""
            settings["live_provider"] = live_p
            settings["live_model"] = live_m
        # Decisions Live "Enable TTS response" (off by default). Only written when sent.
        if settings_data.live_tts_enabled is not None:
            settings["live_tts_enabled"] = bool(settings_data.live_tts_enabled)
        # Complexity routing is edited only in Workflows > Complexity routing.
        from distr.core.laya_runtime import set_mode
        set_mode(settings_data.laya_mode)
        settings["instant_dictation"] = bool(settings_data.instant_dictation)

        save_settings_to_db(settings)

        # Hot-swap live agent from web UI (FastAPI thread): marshal onto Qt main thread + agent commands.
        from distr.core.services.settings_service import (
            notify_conversational_llm_saved_for_running_agent,
            notify_stt_model_saved_for_running_agent,
            notify_tool_settings_refreshed_for_running_agent,
        )

        notify_stt_model_saved_for_running_agent(settings.get("transcription_model") or "")

        # Always refresh live tool/modality settings (Vision, Coding, Image, Video, Computer Use)
        # in the running agent subprocess without overriding an active agent's own chat model.
        _fp_after = _agent_llm_settings_fingerprint(settings)
        if _fp_before != _fp_after or s2s_selected:
            notify_tool_settings_refreshed_for_running_agent()

            # Conversational settings are defaults for new agents; do NOT hijack an active
            # agent that already has its own model configured. Only hot-swap if S2S was
            # explicitly selected on the loaded chat or the active chat has no custom model.
            from distr.core.chat import ChatService
            chat_id = ChatService.get_current_chat_id()
            if s2s_selected:
                notify_conversational_llm_saved_for_running_agent(
                    "openai",
                    conv_model,
                    chat_id,
                )
            elif _fp_before[:2] != _fp_after[:2]:
                chat_has_custom_model = False
                if chat_id:
                    try:
                        from distr.core.db import get_session, Chat
                        with get_session() as db:
                            chat = db.get(Chat, int(chat_id))
                            if chat and (chat.model_name or "").strip():
                                chat_has_custom_model = True
                    except Exception:
                        pass
                if not chat_has_custom_model:
                    notify_conversational_llm_saved_for_running_agent(
                        (settings.get("conversational_llm_provider") or "ollama").strip(),
                        (settings.get("conversational_llm_model") or "").strip(),
                        chat_id,
                    )

        return JSONResponse({"success": True, "message": "LLMs settings saved"})

    @router.get("/llms/laya/status")
    @route_handler("load Laya status")
    async def get_laya_status():
        from distr.core.laya_runtime import status

        return JSONResponse(await asyncio.to_thread(status))

    @router.post("/llms/laya/action")
    @route_handler("run Laya action")
    async def post_laya_action(data: LayaActionRequest):
        from distr.core import laya_runtime

        action = str(data.action or "").strip().lower()
        handlers = {
            "install": laya_runtime.install,
            "update": laya_runtime.install,
            "test": laya_runtime.test_integration,
            "remove": laya_runtime.remove,
        }
        handler = handlers.get(action)
        if handler is None:
            return JSONResponse({"detail": "Unknown Laya action"}, status_code=422)
        result = await asyncio.to_thread(handler)
        return JSONResponse({"success": True, "result": result, "status": laya_runtime.status()})

    @router.get("/llms/s2s-locks")
    @route_handler("get S2S UI lock matrix", fallback={
        "s2s_active": False,
        "lock_stt": False,
        "lock_conversational_provider": False,
        "lock_tts_provider": False,
        "lock_openai_tts_model": False,
        "lock_conversational_model": False,
        "voice_set": None,
        "default_voice": None,
    })
    async def get_s2s_locks(model: str = ""):
        """Return STT/LLM/TTS lock flags. If model omitted, use loaded chat model_name."""
        from distr.core.openai_s2s import s2s_ui_locks
        mid = (model or "").strip()
        if not mid:
            try:
                from distr.core.settings import load_settings_from_db
                from distr.core.db import get_session, Chat
                settings = load_settings_from_db()
                from distr.core.chat import ChatService
                chat_id = ChatService.get_current_chat_id()
                if chat_id:
                    with get_session() as db:
                        chat = db.get(Chat, int(chat_id))
                        if chat and chat.model_name:
                            mid = (chat.model_name or "").strip()
            except Exception:
                mid = ""
        return JSONResponse(s2s_ui_locks(mid))

    @router.get("/llms/available-providers")
    @route_handler("get available LLM providers", fallback={"providers": [{"id": "ollama", "name": "Ollama"}]})
    async def get_available_llm_providers(type: str = ""):
        """Return only LLM providers that are configured (enabled + API key). Ollama always available."""
        from distr.core.settings import load_settings_from_db
        settings = load_settings_from_db()
        providers = [{"id": "ollama", "name": "Ollama"}]
        if type == 'planning':
            from distr.core.project_cli_backends.codex_proposal import available_models
            if available_models():
                providers.append({'id':'codex', 'name':'OpenAI'})
        _provider_checks = [
            ("openai", "OpenAI", "openai_enabled", "openai_key"),
            ("anthropic", "Anthropic", "anthropic_enabled", "anthropic_key"),
            ("groq", "Groq", "groq_enabled", "groq_key"),
            ("openrouter", "OpenRouter", "openrouter_enabled", "openrouter_key"),
            ("kilocode", "Kilo", "kilo_enabled", "kilo_key"),
            ("gemini", "Google Gemini", "gemini_enabled", "gemini_key"),
            ("nvidia", "NVIDIA", "nvidia_enabled", "nvidia_key"),
        ]
        for pid, pname, enabled_key, key_key in _provider_checks:
            from distr.core.services.settings_service import thirdparty_llm_provider_ready
            if thirdparty_llm_provider_ready(settings, enabled_key, key_key):
                providers.append({"id": pid, "name": pname})
        return JSONResponse({"providers": providers})

    @router.get("/llms/provider-status")
    @route_handler("get provider status pills", fallback={"providers": []})
    async def get_llm_provider_status():
        from distr.core.settings import load_settings_from_db
        from distr.core.services.settings_service import thirdparty_llm_provider_ready

        settings = load_settings_from_db()
        checks = [
            ("ollama", "Ollama", True, "Local", "Runs on this machine"),
            (
                "openai",
                "OpenAI",
                thirdparty_llm_provider_ready(settings, "openai_enabled", "openai_key"),
                "Connected" if thirdparty_llm_provider_ready(settings, "openai_enabled", "openai_key") else "Key missing",
                "API-backed provider",
            ),
            (
                "anthropic",
                "Anthropic",
                thirdparty_llm_provider_ready(settings, "anthropic_enabled", "anthropic_key"),
                "Connected" if thirdparty_llm_provider_ready(settings, "anthropic_enabled", "anthropic_key") else "Key missing",
                "API-backed provider",
            ),
            (
                "groq",
                "Groq",
                thirdparty_llm_provider_ready(settings, "groq_enabled", "groq_key"),
                "Connected" if thirdparty_llm_provider_ready(settings, "groq_enabled", "groq_key") else "Key missing",
                "API-backed provider",
            ),
            (
                "openrouter",
                "OpenRouter",
                thirdparty_llm_provider_ready(settings, "openrouter_enabled", "openrouter_key"),
                "Connected" if thirdparty_llm_provider_ready(settings, "openrouter_enabled", "openrouter_key") else "Key missing",
                "Aggregator / price-aware provider",
            ),
            (
                "kilocode",
                "Kilo",
                thirdparty_llm_provider_ready(settings, "kilo_enabled", "kilo_key"),
                "Connected" if thirdparty_llm_provider_ready(settings, "kilo_enabled", "kilo_key") else "Key missing",
                "Kilo gateway provider",
            ),
            (
                "gemini",
                "Google Gemini",
                thirdparty_llm_provider_ready(settings, "gemini_enabled", "gemini_key"),
                "Connected" if thirdparty_llm_provider_ready(settings, "gemini_enabled", "gemini_key") else "Key missing",
                "API-backed provider",
            ),
            (
                "nvidia",
                "NVIDIA",
                thirdparty_llm_provider_ready(settings, "nvidia_enabled", "nvidia_key"),
                "Connected" if thirdparty_llm_provider_ready(settings, "nvidia_enabled", "nvidia_key") else "Key missing",
                "API-backed provider",
            ),
            (
                "pixazo",
                "Pixazo",
                thirdparty_llm_provider_ready(settings, "pixazo_enabled", "pixazo_key"),
                "Connected" if thirdparty_llm_provider_ready(settings, "pixazo_enabled", "pixazo_key") else "Key missing",
                "Media provider",
            ),
            (
                "kie",
                "Kie.ai",
                thirdparty_llm_provider_ready(settings, "kie_enabled", "kie_key"),
                "Connected" if thirdparty_llm_provider_ready(settings, "kie_enabled", "kie_key") else "Key missing",
                "Media provider (Kling, Veo, Nano Banana)",
            ),
        ]
        providers = [
            {
                "id": provider_id,
                "name": provider_name,
                "ready": bool(ready),
                "balance_label": balance_label,
                "detail": detail,
                "state": "ready" if ready else ("local" if provider_id == "ollama" else "missing"),
            }
            for provider_id, provider_name, ready, balance_label, detail in checks
        ]
        return JSONResponse({"providers": providers})

    @router.get("/llms/available-media-providers")
    @route_handler("get available media providers", fallback={"providers": []})
    async def get_available_media_providers():
        """Return media-only providers (Pixazo, Kie.ai) when configured."""
        from distr.core.services.settings_service import thirdparty_llm_provider_ready
        from distr.core.settings import load_settings_from_db

        settings = load_settings_from_db()
        providers = []
        if thirdparty_llm_provider_ready(settings, "pixazo_enabled", "pixazo_key"):
            providers.append({"id": "pixazo", "name": "Pixazo"})
        if thirdparty_llm_provider_ready(settings, "kie_enabled", "kie_key"):
            providers.append({"id": "kie", "name": "Kie.ai"})
        return JSONResponse({"providers": providers})

    _BASEJUMP_DOCTOR_TTL_S = 10.0
    _basejump_doctor_cache: dict = {"ts": 0.0, "data": None}
    _VALID_LIVE_PROFILES = {"reflex", "balanced", "saver"}
    _VALID_CONFIRM_POLICIES = {"destructive", "all_clicks", "dry_run"}
    _VALID_SOCKET_MODES = {"turn_scoped", "continuous"}
    _VALID_CAPTURE_WIDTHS = {960, 1280, 1920}

    def _get_basejump_doctor_cached(force: bool = False) -> dict:
        import time as _time
        from distr.core.agent.services.live.doctor import run_basejump_doctor

        now = _time.monotonic()
        if (
            not force
            and _basejump_doctor_cache["data"] is not None
            and (now - float(_basejump_doctor_cache["ts"])) < _BASEJUMP_DOCTOR_TTL_S
        ):
            return _basejump_doctor_cache["data"]
        data = run_basejump_doctor()
        _basejump_doctor_cache["ts"] = now
        _basejump_doctor_cache["data"] = data
        return data

    def _query_recent_basejump_spend_and_latencies() -> tuple[float, int, list[dict]]:
        """Read recent Basejump Live spend from SQLite cost_ledger (fast path), with JSONL fallback."""
        import json as _json
        from pathlib import Path

        recent_spend = 0.0
        recent_runs = 0
        recent_latencies: list[dict] = []

        # Fast path: SQLite cost_ledger_entries (indexed by source/recorded_at)
        try:
            from distr.core.cost_ledger.service import list_entries

            ledger = list_entries(limit=20, source="live")
            items = ledger.get("items") or []
            if items:
                recent_runs = len(items)
                for row in items:
                    val = row.get("total_cost_usd")
                    if val is None:
                        val = row.get("cost_usd")
                    recent_spend += float(val or 0.0)
        except Exception:
            pass

        # Lightweight tail check of latest 5 run dirs for real turn latency timings (and fallback spend if ledger empty)
        runs_root = Path.home() / ".decisions" / "logs" / "base-jump-live" / "runs"
        if runs_root.is_dir():
            try:
                run_dirs = sorted(
                    (p for p in runs_root.iterdir() if p.is_dir()),
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                )[: (20 if recent_runs == 0 else 5)]
            except Exception:
                run_dirs = []
            for rdir in run_dirs:
                ev_path = rdir / "events.jsonl"
                if not ev_path.is_file():
                    continue
                try:
                    raw_lines = ev_path.read_text(encoding="utf-8", errors="replace").splitlines()
                except Exception:
                    continue
                if recent_runs == 0:
                    for line in raw_lines:
                        if '"cost_summary"' in line or '"total_cost_usd"' in line:
                            try:
                                ev = _json.loads(line)
                                cs = ev.get("cost_summary") if isinstance(ev, dict) else None
                                if isinstance(cs, dict) and cs.get("total_cost_usd") is not None:
                                    recent_spend += float(cs["total_cost_usd"] or 0.0)
                                    recent_runs += 1
                                    break
                            except Exception:
                                continue
                if len(recent_latencies) < 5:
                    for line in reversed(raw_lines):
                        if '"ground_ms"' in line or '"resolve_ms"' in line or '"ocr_ms"' in line:
                            try:
                                ev = _json.loads(line)
                                if not isinstance(ev, dict):
                                    continue
                                ms = ev.get("ground_ms") or ev.get("resolve_ms") or ev.get("ocr_ms")
                                if ms is not None and 0.0 < float(ms) < 15000.0:
                                    recent_latencies.append(
                                        {
                                            "run_id": rdir.name[-8:],
                                            "label": str(ev.get("tool") or ev.get("verb") or ev.get("via") or "step")[:24],
                                            "via": str(ev.get("via") or ""),
                                            "ms": round(float(ms), 1),
                                        }
                                    )
                                    if len(recent_latencies) >= 5:
                                        break
                            except Exception:
                                continue
        return round(recent_spend, 4), recent_runs, recent_latencies

    def _build_basejump_pricing_payload(
        eff_provider: str,
        eff_model: str,
        recent_spend: float = 0.0,
        recent_runs: int = 0,
    ) -> dict:
        from distr.core.cost_ledger.pricing import estimate_live_socket_cost_usd, is_local_provider, rates_for

        rate_map = rates_for(eff_provider or "gemini", model=eff_model or None)
        sock_per_min = estimate_live_socket_cost_usd(
            60.0,
            with_video=True,
            provider=eff_provider or "gemini",
        )
        return {
            "provider": eff_provider,
            "model": eff_model,
            "tier_label": (
                "Local ($0 cloud)"
                if is_local_provider(eff_provider)
                else (f"{eff_provider.title()} dynamic rate" if eff_provider else "Not configured")
            ),
            "input_per_1m": None if is_local_provider(eff_provider) else rate_map.get("input"),
            "output_per_1m": None if is_local_provider(eff_provider) else rate_map.get("output"),
            "socket_per_min_usd": round(float(sock_per_min or 0.0), 5),
            "recent_spend_usd": round(float(recent_spend or 0.0), 4),
            "recent_runs_count": int(recent_runs or 0),
        }

    def _collect_basejump_status_sync(provider: str, model: str, force_doctor: bool) -> dict:
        from distr.core.agent.services.s2s import (
            LIVE_PROVIDER_NAMES,
            configured_live_providers,
            list_live_s2s_models,
            resolve_live_s2s_selection,
        )
        from distr.core.provider_alerts import get_provider_billing_url
        from distr.core.settings import load_settings_from_db

        settings = load_settings_from_db() or {}
        ready = configured_live_providers(settings)
        effective = resolve_live_s2s_selection(settings)

        eff_provider = (provider or (effective.provider if effective else "") or "").strip().lower()
        eff_model = (model or (effective.model if effective else "") or "").strip()
        eff_label = (effective.label if effective else "") or (f"{eff_provider} / {eff_model}".strip(" /"))
        is_configured = bool(ready) and bool(eff_provider)

        billing_url = get_provider_billing_url(eff_provider) or "https://aistudio.google.com/spend"
        recent_spend, recent_runs, recent_latencies = _query_recent_basejump_spend_and_latencies()
        pricing_payload = _build_basejump_pricing_payload(eff_provider, eff_model, recent_spend, recent_runs)

        live_providers = []
        seen_p: set[str] = set()
        live_models = []
        for opt in list_live_s2s_models():
            if opt.provider not in seen_p:
                seen_p.add(opt.provider)
                live_providers.append(
                    {
                        "id": opt.provider,
                        "name": LIVE_PROVIDER_NAMES.get(opt.provider, opt.provider.title()),
                        "configured": opt.provider in ready,
                    }
                )
            live_models.append(
                {
                    "provider": opt.provider,
                    "model": opt.model,
                    "label": opt.label,
                    "implemented": opt.implemented,
                    "configured": opt.provider in ready,
                }
            )

        raw_profile = str(settings.get("live_profile") or "balanced").strip().lower()
        live_profile = raw_profile if raw_profile in _VALID_LIVE_PROFILES else "balanced"
        raw_confirm = str(settings.get("live_confirm_policy") or "destructive").strip().lower()
        live_confirm_policy = raw_confirm if raw_confirm in _VALID_CONFIRM_POLICIES else "destructive"
        try:
            live_budget_cap_usd = round(max(0.05, min(50.0, float(settings.get("live_budget_cap_usd", 1.0)))), 2)
        except (TypeError, ValueError):
            live_budget_cap_usd = 1.0
        live_no_auto_stop = bool(settings.get("live_no_auto_stop", True))
        raw_sock = str(settings.get("live_socket_mode") or "turn_scoped").strip().lower()
        live_socket_mode = raw_sock if raw_sock in _VALID_SOCKET_MODES else "turn_scoped"
        try:
            live_idle_sleep_s = round(max(1.0, min(30.0, float(settings.get("live_idle_sleep_s", 3.5)))), 1)
        except (TypeError, ValueError):
            live_idle_sleep_s = 3.5
        try:
            cap_w = int(settings.get("live_capture_max_width", 1280))
            live_capture_max_width = cap_w if cap_w in _VALID_CAPTURE_WIDTHS else 1280
        except (TypeError, ValueError):
            live_capture_max_width = 1280
        live_zero_idle_frames = bool(settings.get("live_zero_idle_frames", True))
        live_local_reflexes = bool(settings.get("live_local_reflexes", True))
        live_predictive_cursor = bool(settings.get("live_predictive_cursor", True))
        live_roi_crop_enabled = bool(settings.get("live_roi_crop_enabled", True))
        live_deictic_mouse_enabled = bool(settings.get("live_deictic_mouse_enabled", True))
        live_menubar_reflexes_enabled = bool(settings.get("live_menubar_reflexes_enabled", True))
        live_tts_route_agent = bool(settings.get("live_tts_route_agent", False))
        live_voice_captions_enabled = bool(settings.get("live_voice_captions_enabled", False))
        live_screen_annotations_enabled = bool(settings.get("live_screen_annotations_enabled", True))
        agent_tts_provider = str(settings.get("tts_provider") or settings.get("voice_provider") or "kokoro").strip()

        # Real telemetry summary from recent recorded step latencies
        lat_vals = sorted(
            float(item["ms"])
            for item in recent_latencies
            if isinstance(item, dict) and item.get("ms") is not None
        )
        local_vias = {"ane_ocr", "ax", "ax-text", "menubar_reflex", "rewind", "routine", "instant_reflex", "scene_graph"}
        local_hits = sum(
            1
            for item in recent_latencies
            if isinstance(item, dict) and str(item.get("via") or "").strip().lower() in local_vias
        )
        telemetry_payload = {
            "sample_count": len(lat_vals),
            "p50_ms": round(lat_vals[len(lat_vals) // 2], 1) if lat_vals else None,
            "p95_ms": round(lat_vals[min(len(lat_vals) - 1, int(len(lat_vals) * 0.95))], 1) if lat_vals else None,
            "local_ratio_pct": round((local_hits / float(len(lat_vals))) * 100.0, 1) if lat_vals else None,
        }

        return {
            "configured": is_configured,
            "configured_providers": sorted(ready),
            "effective_provider": eff_provider,
            "effective_model": eff_model,
            "effective_label": eff_label,
            "live_provider": str(settings.get("live_provider") or eff_provider),
            "live_model": str(settings.get("live_model") or eff_model),
            "live_providers": live_providers,
            "live_models": live_models,
            "live_tts_enabled": bool(settings.get("live_tts_enabled", False)),
            "live_tts_route_agent": live_tts_route_agent,
            "live_voice_captions_enabled": live_voice_captions_enabled,
            "live_screen_annotations_enabled": live_screen_annotations_enabled,
            "agent_tts_provider": agent_tts_provider,
            "live_profile": live_profile,
            "live_budget_cap_usd": live_budget_cap_usd,
            "live_confirm_policy": live_confirm_policy,
            "live_no_auto_stop": live_no_auto_stop,
            "live_socket_mode": live_socket_mode,
            "live_idle_sleep_s": live_idle_sleep_s,
            "live_capture_max_width": live_capture_max_width,
            "live_zero_idle_frames": live_zero_idle_frames,
            "live_local_reflexes": live_local_reflexes,
            "live_predictive_cursor": live_predictive_cursor,
            "live_roi_crop_enabled": live_roi_crop_enabled,
            "live_deictic_mouse_enabled": live_deictic_mouse_enabled,
            "live_menubar_reflexes_enabled": live_menubar_reflexes_enabled,
            "billing_url": billing_url,
            "pricing": pricing_payload,
            "telemetry": telemetry_payload,
            "recent_turn_latencies": recent_latencies,
            "doctor": _get_basejump_doctor_cached(force=force_doctor),
        }

    @router.get("/basejump-status")
    @route_handler("get Basejump Live status", fallback={"configured": False})
    async def get_basejump_status(provider: str = "", model: str = "", force_doctor: bool = False):
        """Return unified Basejump Live activation state, catalog, profiles, pricing, and cached doctor readiness."""
        payload = await asyncio.to_thread(_collect_basejump_status_sync, provider, model, bool(force_doctor))
        return JSONResponse(payload)

    @router.post("/basejump-settings")
    @route_handler("save Basejump Live settings")
    async def save_basejump_settings(payload: dict):
        """Save Basejump Live settings and return updated pricing in one round-trip."""
        from distr.core.provider_alerts import get_provider_billing_url
        from distr.core.settings import load_settings_from_db, save_settings_to_db

        def _save_sync() -> dict:
            settings = load_settings_from_db() or {}
            if "live_provider" in payload and payload["live_provider"] is not None:
                settings["live_provider"] = str(payload["live_provider"]).strip().lower()
            if "live_model" in payload and payload["live_model"] is not None:
                settings["live_model"] = str(payload["live_model"]).strip()
            if "live_tts_enabled" in payload and payload["live_tts_enabled"] is not None:
                settings["live_tts_enabled"] = bool(payload["live_tts_enabled"])
            if "live_profile" in payload and payload["live_profile"] is not None:
                prof = str(payload["live_profile"]).strip().lower()
                if prof in _VALID_LIVE_PROFILES:
                    settings["live_profile"] = prof
            if "live_confirm_policy" in payload and payload["live_confirm_policy"] is not None:
                pol = str(payload["live_confirm_policy"]).strip().lower()
                if pol in _VALID_CONFIRM_POLICIES:
                    settings["live_confirm_policy"] = pol
            if "live_budget_cap_usd" in payload and payload["live_budget_cap_usd"] is not None:
                try:
                    settings["live_budget_cap_usd"] = round(
                        max(0.05, min(50.0, float(payload["live_budget_cap_usd"]))), 2
                    )
                except (TypeError, ValueError):
                    pass
            if "live_no_auto_stop" in payload and payload["live_no_auto_stop"] is not None:
                settings["live_no_auto_stop"] = bool(payload["live_no_auto_stop"])
            if "live_socket_mode" in payload and payload["live_socket_mode"] is not None:
                sm = str(payload["live_socket_mode"]).strip().lower()
                if sm in _VALID_SOCKET_MODES:
                    settings["live_socket_mode"] = sm
            if "live_idle_sleep_s" in payload and payload["live_idle_sleep_s"] is not None:
                try:
                    settings["live_idle_sleep_s"] = round(
                        max(1.0, min(30.0, float(payload["live_idle_sleep_s"]))), 1
                    )
                except (TypeError, ValueError):
                    pass
            if "live_capture_max_width" in payload and payload["live_capture_max_width"] is not None:
                try:
                    cw = int(payload["live_capture_max_width"])
                    if cw in _VALID_CAPTURE_WIDTHS:
                        settings["live_capture_max_width"] = cw
                except (TypeError, ValueError):
                    pass
            if "live_zero_idle_frames" in payload and payload["live_zero_idle_frames"] is not None:
                settings["live_zero_idle_frames"] = bool(payload["live_zero_idle_frames"])
            if "live_local_reflexes" in payload and payload["live_local_reflexes"] is not None:
                settings["live_local_reflexes"] = bool(payload["live_local_reflexes"])
            if "live_predictive_cursor" in payload and payload["live_predictive_cursor"] is not None:
                settings["live_predictive_cursor"] = bool(payload["live_predictive_cursor"])
            if "live_roi_crop_enabled" in payload and payload["live_roi_crop_enabled"] is not None:
                settings["live_roi_crop_enabled"] = bool(payload["live_roi_crop_enabled"])
            if "live_deictic_mouse_enabled" in payload and payload["live_deictic_mouse_enabled"] is not None:
                settings["live_deictic_mouse_enabled"] = bool(payload["live_deictic_mouse_enabled"])
            if "live_menubar_reflexes_enabled" in payload and payload["live_menubar_reflexes_enabled"] is not None:
                settings["live_menubar_reflexes_enabled"] = bool(payload["live_menubar_reflexes_enabled"])
            if "live_tts_route_agent" in payload and payload["live_tts_route_agent"] is not None:
                settings["live_tts_route_agent"] = bool(payload["live_tts_route_agent"])
            if "live_voice_captions_enabled" in payload and payload["live_voice_captions_enabled"] is not None:
                settings["live_voice_captions_enabled"] = bool(payload["live_voice_captions_enabled"])
            if "live_screen_annotations_enabled" in payload and payload["live_screen_annotations_enabled"] is not None:
                settings["live_screen_annotations_enabled"] = bool(payload["live_screen_annotations_enabled"])
            save_settings_to_db(settings)
            hot_applied = False
            try:
                from distr.gui.oracle.live_runtime import hot_apply_active_live_settings

                hot_applied = bool(hot_apply_active_live_settings(settings))
            except Exception:
                hot_applied = False
            eff_prov = str(settings.get("live_provider") or "").strip().lower()
            eff_mod = str(settings.get("live_model") or "").strip()
            recent_spend, recent_runs, _ = _query_recent_basejump_spend_and_latencies()
            return {
                "success": True,
                "hot_applied": hot_applied,
                "live_provider": eff_prov,
                "live_model": eff_mod,
                "live_tts_enabled": bool(settings.get("live_tts_enabled", False)),
                "live_tts_route_agent": bool(settings.get("live_tts_route_agent", False)),
                "live_voice_captions_enabled": bool(settings.get("live_voice_captions_enabled", False)),
                "live_screen_annotations_enabled": bool(settings.get("live_screen_annotations_enabled", True)),
                "agent_tts_provider": str(settings.get("tts_provider") or settings.get("voice_provider") or "kokoro").strip(),
                "live_profile": str(settings.get("live_profile") or "balanced"),
                "live_confirm_policy": str(settings.get("live_confirm_policy") or "destructive"),
                "live_budget_cap_usd": float(settings.get("live_budget_cap_usd", 1.0)),
                "live_no_auto_stop": bool(settings.get("live_no_auto_stop", True)),
                "live_socket_mode": str(settings.get("live_socket_mode") or "turn_scoped"),
                "live_idle_sleep_s": float(settings.get("live_idle_sleep_s", 3.5)),
                "live_capture_max_width": int(settings.get("live_capture_max_width", 1280)),
                "live_zero_idle_frames": bool(settings.get("live_zero_idle_frames", True)),
                "live_local_reflexes": bool(settings.get("live_local_reflexes", True)),
                "live_predictive_cursor": bool(settings.get("live_predictive_cursor", True)),
                "live_roi_crop_enabled": bool(settings.get("live_roi_crop_enabled", True)),
                "live_deictic_mouse_enabled": bool(settings.get("live_deictic_mouse_enabled", True)),
                "live_menubar_reflexes_enabled": bool(settings.get("live_menubar_reflexes_enabled", True)),
                "billing_url": get_provider_billing_url(eff_prov) or "https://aistudio.google.com/spend",
                "pricing": _build_basejump_pricing_payload(eff_prov, eff_mod, recent_spend, recent_runs),
            }

        result = await asyncio.to_thread(_save_sync)
        return JSONResponse(result)

    @router.post("/basejump-remediate")
    @route_handler("run Basejump Live readiness remediation")
    async def remediate_basejump_readiness(payload: dict):
        """Run a safe, whitelisted readiness fix (macOS privacy deep-link or local ANE OCR build)."""
        import subprocess as _sp
        import sys as _sys
        from pathlib import Path

        action = str((payload or {}).get("action") or "").strip().lower()
        allowed = {"open_accessibility", "open_screen_recording", "build_ane_ocr"}
        if action not in allowed:
            return JSONResponse({"ok": False, "error": f"unsupported_action:{action}"}, status_code=400)

        def _run_fix() -> dict:
            if action in {"open_accessibility", "open_screen_recording"}:
                if _sys.platform != "darwin":
                    return {"ok": False, "error": "macOS only"}
                pane = (
                    "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"
                    if action == "open_accessibility"
                    else "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"
                )
                _sp.Popen(["open", pane], stdout=_sp.DEVNULL, stderr=_sp.DEVNULL)
                return {"ok": True, "action": action, "message": "Opened macOS System Settings"}

            repo_root = Path(__file__).resolve().parents[5]
            script = repo_root / "native" / "ane_ocr" / "build_local.sh"
            if not script.is_file():
                return {"ok": False, "error": "build_local.sh not found"}
            proc = _sp.run(
                ["bash", str(script)],
                cwd=str(script.parent),
                capture_output=True,
                text=True,
                timeout=120,
            )
            doctor = _get_basejump_doctor_cached(force=True)
            if proc.returncode != 0:
                return {
                    "ok": False,
                    "action": action,
                    "error": (proc.stderr or proc.stdout or "build failed")[-300:],
                    "doctor": doctor,
                }
            return {"ok": True, "action": action, "message": "ANE OCR grounder built", "doctor": doctor}

        res = await asyncio.to_thread(_run_fix)
        return JSONResponse(res)

    @router.post("/basejump-benchmark")
    @route_handler("run Basejump Live local speed benchmark")
    async def benchmark_basejump_local():
        """Non-destructive local latency benchmark: capture + ANE OCR + AX snapshot (0 cloud spend, 0 clicks)."""
        import time as _time

        def _bench_sync() -> dict:
            t_start = _time.perf_counter()
            capture_ms = None
            ane_ocr_ms = None
            ane_boxes = 0
            ax_ms = None
            img = None

            # 1. Fast synthetic/live display capture probe
            try:
                from PIL import Image
                import mss  # type: ignore

                t0 = _time.perf_counter()
                with mss.mss() as sct:
                    mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
                    raw = sct.grab(mon)
                    img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
                    if img.width > 1280:
                        ratio = 1280.0 / float(img.width)
                        img = img.resize((1280, max(1, int(round(img.height * ratio)))))
                capture_ms = round((_time.perf_counter() - t0) * 1000.0, 1)
            except Exception:
                capture_ms = None

            # 2. Local Apple Vision ANE OCR probe
            try:
                from distr.core.agent.services.live.ane_grounder import (
                    get_default_ane_grounder,
                    is_ane_grounder_available,
                )

                if is_ane_grounder_available() and img is not None:
                    t0 = _time.perf_counter()
                    boxes, reported_ms = get_default_ane_grounder().scan_image(img)
                    ane_ocr_ms = round(reported_ms or ((_time.perf_counter() - t0) * 1000.0), 1)
                    ane_boxes = len(boxes)
            except Exception:
                ane_ocr_ms = None

            # 3. AX foreground inspection + MenuBar reflex index + Deictic pointer probe
            fg_pid = 0
            menubar_ms = None
            menubar_items = 0
            deictic_ms = None
            try:
                from distr.core.agent.services.live.actuator import default_macos_foreground_inspector

                t0 = _time.perf_counter()
                fg_info = default_macos_foreground_inspector() or {}
                ax_ms = round((_time.perf_counter() - t0) * 1000.0, 1)
                fg_pid = int(fg_info.get("frontmost_pid") or 0)
            except Exception:
                ax_ms = None

            if fg_pid > 0:
                try:
                    from distr.core.agent.services.live.menubar_reflex import MenuBarReflexRouter

                    t0 = _time.perf_counter()
                    items = MenuBarReflexRouter().get_items(fg_pid)
                    menubar_ms = round((_time.perf_counter() - t0) * 1000.0, 1)
                    menubar_items = len(items)
                except Exception:
                    menubar_ms = None

            try:
                from distr.core.agent.services.live.pointer_intent import PointerIntentTracker

                t0 = _time.perf_counter()
                PointerIntentTracker().snapshot_deictic_context()
                deictic_ms = round((_time.perf_counter() - t0) * 1000.0, 1)
            except Exception:
                deictic_ms = None

            total_ms = round((_time.perf_counter() - t_start) * 1000.0, 1)
            return {
                "ok": True,
                "capture_ms": capture_ms,
                "ane_ocr_ms": ane_ocr_ms,
                "ane_boxes": ane_boxes,
                "ax_ms": ax_ms,
                "menubar_ms": menubar_ms,
                "menubar_items": menubar_items,
                "deictic_ms": deictic_ms,
                "total_local_ms": total_ms,
            }

        res = await asyncio.to_thread(_bench_sync)
        return JSONResponse(res)

    @router.get("/llms/live-models")
    @route_handler("get Decisions Live models", fallback={"providers": [], "models": []})
    async def get_live_models():
        """Live (real-time S2S) providers and models for LLMs > Computer Use / Live."""
        from distr.core.agent.services.s2s import (
            LIVE_PROVIDER_NAMES,
            configured_live_providers,
            list_live_s2s_models,
        )
        from distr.core.settings import load_settings_from_db

        settings = load_settings_from_db() or {}
        ready = configured_live_providers(settings)
        providers = []
        for opt in list_live_s2s_models():
            if opt.provider not in [p["id"] for p in providers]:
                providers.append({
                    "id": opt.provider,
                    "name": LIVE_PROVIDER_NAMES.get(opt.provider, opt.provider.title()),
                    "configured": opt.provider in ready,
                })
        models = [
            {
                "provider": opt.provider,
                "model": opt.model,
                "label": opt.label,
                "implemented": opt.implemented,
                "configured": opt.provider in ready,
            }
            for opt in list_live_s2s_models()
        ]
        return JSONResponse({"providers": providers, "models": models, **_live_settings_payload(settings)})

    @router.get("/llms/models")
    @route_handler("get models", fallback={"models": []})
    async def get_llm_models(type: str, provider: str):
        """Get available models for a specific LLM type and provider."""
        if type == 'planning' and provider == 'codex':
            from distr.core.project_cli_backends.codex_proposal import available_models
            return JSONResponse({'models': available_models()})
        from distr.core.chat import provider_slug
        from distr.core.services.model_catalog_cache import (
            get_or_fetch_model_catalog,
            normalize_auth_fingerprint,
        )
        from distr.core.settings import load_settings_from_db
        from distr.gui.utils.get_ollama_models import (
            get_installed_ollama_models,
            get_openai_models,
            get_anthropic_models,
            get_groq_models,
            get_kilo_models,
            get_gemini_models,
            get_nvidia_models,
        )
        from distr.gui.utils.get_pixazo_models import get_pixazo_models
        from distr.gui.utils.get_openrouter_models import _fetch_openrouter_models_from_api

        settings = load_settings_from_db()
        models = []
        provider_key = provider_slug(provider)

        def _provider_fetcher_and_fingerprint() -> tuple[Callable[[], list], str | None] | tuple[None, None]:
            if provider_key == "ollama":
                return (lambda: get_installed_ollama_models(), None)
            if provider_key == "openai" and settings.get("openai_enabled"):
                api_key = (settings.get("openai_key") or "").strip()
                if api_key:
                    return (lambda: get_openai_models(api_key), normalize_auth_fingerprint(api_key))
            if provider_key == "anthropic" and settings.get("anthropic_enabled"):
                api_key = (settings.get("anthropic_key") or "").strip()
                if api_key:
                    return (lambda: get_anthropic_models(api_key), normalize_auth_fingerprint(api_key))
            if provider_key == "groq" and settings.get("groq_enabled"):
                api_key = (settings.get("groq_key") or "").strip()
                if api_key:
                    return (lambda: get_groq_models(api_key), normalize_auth_fingerprint(api_key))
            if provider_key == "openrouter" and settings.get("openrouter_enabled"):
                api_key = (settings.get("openrouter_key") or "").strip()
                if api_key:
                    return (lambda: _fetch_openrouter_models_from_api(api_key), normalize_auth_fingerprint(api_key))
            if provider_key == "kilocode" and settings.get("kilo_enabled"):
                api_key = (settings.get("kilo_key") or "").strip()
                if api_key:
                    return (lambda: get_kilo_models(api_key), normalize_auth_fingerprint(api_key))
            if provider_key == "gemini" and settings.get("gemini_enabled"):
                api_key = (settings.get("gemini_key") or "").strip()
                if api_key:
                    return (lambda: get_gemini_models(api_key), normalize_auth_fingerprint(api_key))
            if provider_key == "nvidia" and settings.get("nvidia_enabled"):
                api_key = (settings.get("nvidia_key") or "").strip()
                if api_key:
                    return (lambda: get_nvidia_models(api_key), normalize_auth_fingerprint(api_key))
            if provider_key == "pixazo" and settings.get("pixazo_enabled"):
                api_key = (settings.get("pixazo_key") or "").strip()
                if api_key:
                    media_type = "image" if type == "image" else "video" if type == "video" else None
                    return (lambda: get_pixazo_models(media_type), normalize_auth_fingerprint(api_key))
            if provider_key == "kie" and settings.get("kie_enabled"):
                api_key = (settings.get("kie_key") or "").strip()
                if api_key:
                    from distr.gui.utils.get_kie_models import get_kie_models
                    media_type = "image" if type == "image" else "video" if type == "video" else None
                    return (lambda: get_kie_models(api_key, media_type), normalize_auth_fingerprint(api_key))
            return (None, None)

        fetcher, auth_fingerprint = _provider_fetcher_and_fingerprint()
        if fetcher:
            models = get_or_fetch_model_catalog(
                _catalog_cache_key(provider_key, type),
                fetcher=fetcher,
                auth_fingerprint=auth_fingerprint,
            )
        elif provider_key:
            logger.warning("No model fetcher for provider=%r (slug=%r)", provider, provider_key)

        # Providers may return endpoint/model rows that exist but are not currently
        # available. Hide those entries from all UI dropdowns.
        models = [m for m in models if _is_available_model_entry(m)]

        if models:
            def _is_dict(m):
                return isinstance(m, dict)

            filtered = [m for m in models if _supports_llm_type(m, type, provider_key)]
            # Modality-specific types are strict: never fall back to the unfiltered list
            # (that is how non-vision or image models leaked into the wrong tabs).
            if type in {"image", "video", "vision", "computer_use", "planning",
                        "conversational", "coding", "workflow", "step_runner", "kanban"}:
                models = filtered
            elif filtered:
                models = filtered

            # Clean display names and attach context window metadata for UI.
            from distr.core.services.context_window import context_window_for_model

            for m in models:
                if _is_dict(m) and "name" in m:
                    m["name"] = m["name"].replace(" (tools)", "")
                    while "(free) (free)" in m["name"]:
                        m["name"] = m["name"].replace("(free) (free)", "(free)")
                if _is_dict(m):
                    model_id = (m.get("id") or m.get("name") or "").strip()
                    if model_id and not m.get("context_window"):
                        m["context_window"] = context_window_for_model(provider_key, model_id)

        if not models and provider_key:
            logger.warning(
                "No %s models returned for provider=%r (slug=%r)",
                type,
                provider,
                provider_key,
            )

        payload = {"models": models}
        if not models and provider_key:
            payload["empty_reason"] = "missing_key" if fetcher is None else "no_matching_models"
        if provider_key == "openrouter" and type not in {"image", "video"}:
            from distr.gui.utils.get_openrouter_models import RECOMMENDED_OPENROUTER_MODEL

            rec_rows = []
            other_rows = []
            for m in models:
                mid = (m.get("id") if isinstance(m, dict) else str(m or "")).strip()
                if mid == RECOMMENDED_OPENROUTER_MODEL:
                    if isinstance(m, dict):
                        m["recommended"] = True
                        cur_name = str(m.get("name") or mid)
                        if "(recommended)" not in cur_name.lower():
                            m["name"] = f"{cur_name} (Recommended)"
                    rec_rows.append(m)
                else:
                    other_rows.append(m)
            if rec_rows:
                models = rec_rows + other_rows
                payload["models"] = models
            payload["recommended_model"] = {
                "id": RECOMMENDED_OPENROUTER_MODEL,
                "provider": "openrouter",
            }

        if type == "computer_use" and models:
            _cu_rec = {
                "openrouter": "anthropic/claude-sonnet-5.5",
                "anthropic": "claude-sonnet-5-5",
                "openai": "gpt-6.2-sol",
                "gemini": "gemini-3.8-flash",
                "ollama": "qwen3-vl:2b",
            }.get(provider_key, "")
            if _cu_rec:
                cu_rec_rows, cu_other_rows = [], []
                for m in models:
                    mid = (m.get("id") if isinstance(m, dict) else str(m or "")).strip()
                    if mid == _cu_rec:
                        if isinstance(m, dict):
                            m["recommended"] = True
                            cur_name = str(m.get("name") or mid)
                            if "(recommended)" not in cur_name.lower():
                                m["name"] = f"{cur_name} (Recommended)"
                        cu_rec_rows.append(m)
                    else:
                        cu_other_rows.append(m)
                if cu_rec_rows:
                    models = cu_rec_rows + cu_other_rows
                    payload["models"] = models
                payload["recommended_model"] = {"id": _cu_rec, "provider": provider_key}
        return JSONResponse(payload)

    @router.get("/llms/model-profile")
    @route_handler("get model profile", fallback={"profile": None})
    async def get_llm_model_profile(type: str, provider: str, model: str):
        from distr.core.chat import provider_slug
        from distr.core.services.context_window import context_window_for_model
        from distr.core.services.llm_benchmark_service import (
            _fallback_profile,
            _profile_from_row,
            find_benchmark_row,
            normalize_model_key,
        )
        from distr.core.services.model_catalog_cache import (
            get_or_fetch_model_catalog,
            normalize_auth_fingerprint,
        )
        from distr.core.services.model_recommendations import load_recommendations
        from distr.core.settings import load_settings_from_db
        from distr.gui.utils.get_ollama_models import (
            get_installed_ollama_models,
            get_openai_models,
            get_anthropic_models,
            get_groq_models,
            get_kilo_models,
            get_gemini_models,
            get_nvidia_models,
        )
        from distr.gui.utils.get_pixazo_models import get_pixazo_models
        from distr.gui.utils.get_openrouter_models import _fetch_openrouter_models_from_api

        settings = load_settings_from_db()
        provider_key = provider_slug(provider)
        llm_type = (type or "").strip().lower()
        model_name = (model or "").strip()

        def _provider_fetcher_and_fingerprint():
            if provider_key == "ollama":
                return (lambda: get_installed_ollama_models(), None)
            if provider_key == "openai" and settings.get("openai_enabled"):
                api_key = (settings.get("openai_key") or "").strip()
                if api_key:
                    return (lambda: get_openai_models(api_key), normalize_auth_fingerprint(api_key))
            if provider_key == "anthropic" and settings.get("anthropic_enabled"):
                api_key = (settings.get("anthropic_key") or "").strip()
                if api_key:
                    return (lambda: get_anthropic_models(api_key), normalize_auth_fingerprint(api_key))
            if provider_key == "groq" and settings.get("groq_enabled"):
                api_key = (settings.get("groq_key") or "").strip()
                if api_key:
                    return (lambda: get_groq_models(api_key), normalize_auth_fingerprint(api_key))
            if provider_key == "openrouter" and settings.get("openrouter_enabled"):
                api_key = (settings.get("openrouter_key") or "").strip()
                if api_key:
                    return (lambda: _fetch_openrouter_models_from_api(api_key), normalize_auth_fingerprint(api_key))
            if provider_key == "kilocode" and settings.get("kilo_enabled"):
                api_key = (settings.get("kilo_key") or "").strip()
                if api_key:
                    return (lambda: get_kilo_models(api_key), normalize_auth_fingerprint(api_key))
            if provider_key == "gemini" and settings.get("gemini_enabled"):
                api_key = (settings.get("gemini_key") or "").strip()
                if api_key:
                    return (lambda: get_gemini_models(api_key), normalize_auth_fingerprint(api_key))
            if provider_key == "nvidia" and settings.get("nvidia_enabled"):
                api_key = (settings.get("nvidia_key") or "").strip()
                if api_key:
                    return (lambda: get_nvidia_models(api_key), normalize_auth_fingerprint(api_key))
            if provider_key == "pixazo" and settings.get("pixazo_enabled"):
                api_key = (settings.get("pixazo_key") or "").strip()
                if api_key:
                    media_type = "image" if llm_type == "image" else "video" if llm_type == "video" else None
                    return (lambda: get_pixazo_models(media_type), normalize_auth_fingerprint(api_key))
            return (None, None)

        fetcher, auth_fingerprint = _provider_fetcher_and_fingerprint()
        catalog_models = []
        if fetcher:
            try:
                catalog_models = get_or_fetch_model_catalog(
                    _catalog_cache_key(provider_key, llm_type),
                    fetcher=fetcher,
                    auth_fingerprint=auth_fingerprint,
                )
            except Exception:
                catalog_models = []

        benchmark_key = normalize_model_key(model_name)
        benchmark_row = find_benchmark_row(model_name, provider_key) if benchmark_key else None
        benchmark_profile = _profile_from_row(benchmark_row, llm_type=llm_type, requested_provider=provider) if benchmark_row else _fallback_profile(model_name, provider, llm_type)

        catalog_match = None
        for row in catalog_models:
            if not isinstance(row, dict):
                continue
            row_id = str(row.get("id") or "").strip()
            row_name = str(row.get("name") or "").strip()
            if row_id == model_name or normalize_model_key(row_id) == benchmark_key or normalize_model_key(row_name) == benchmark_key:
                catalog_match = row
                break

        rec_data = load_recommendations(provider_key)
        provider_rec = (rec_data.get("providers") or {}).get(provider_key) or {}
        categories = provider_rec.get("categories") or {}
        preferred_category = _category_for_llm_type(llm_type)

        def _find_recommendation_lane():
            search_categories = [preferred_category] + [k for k in categories.keys() if k != preferred_category]
            for cat_key in search_categories:
                entry = categories.get(cat_key) or {}
                for lane_name in ("paid", "free"):
                    lane = entry.get(lane_name)
                    if not isinstance(lane, dict):
                        continue
                    lane_id = normalize_model_key(lane.get("model_id"))
                    lane_name_key = normalize_model_key(lane.get("model_name"))
                    if benchmark_key and benchmark_key in {lane_id, lane_name_key}:
                        return lane, cat_key
            return None, ""

        recommendation_lane, matched_category = _find_recommendation_lane()

        input_modalities = []
        output_modalities = []
        supports_tools = False
        if isinstance(catalog_match, dict):
            input_modalities = [str(x) for x in (catalog_match.get("input_modalities") or [])]
            output_modalities = [str(x) for x in (catalog_match.get("output_modalities") or [])]
            supports_tools = bool(catalog_match.get("supports_tools"))

        capabilities = []
        if supports_tools:
            capabilities.append("Tool calling")
        if "image" in [x.lower() for x in input_modalities]:
            capabilities.append("Vision input")
        if "image" in [x.lower() for x in output_modalities]:
            capabilities.append("Image generation")
        if "video" in [x.lower() for x in output_modalities]:
            capabilities.append("Video generation")
        if matched_category == "coding" or any(token in benchmark_key for token in ("code", "coder", "codex")):
            capabilities.append("Coding")
        if llm_type in {"workflow", "computer_use"}:
            capabilities.append("Workflow")

        pricing = (recommendation_lane or {}).get("pricing") or {}
        quality = (recommendation_lane or {}).get("quality") or {}
        context_window = (recommendation_lane or {}).get("context_window") or 0
        if not context_window and model_name:
            context_window = context_window_for_model(provider_key, model_name)

        profile = {
            "id": benchmark_profile.get("id") or benchmark_key or model_name.lower(),
            "provider": provider_key,
            "provider_label": provider or provider_key,
            "model_id": (catalog_match or {}).get("id") or (recommendation_lane or {}).get("model_id") or model_name,
            "model_label": (catalog_match or {}).get("name") or benchmark_profile.get("label") or (recommendation_lane or {}).get("model_name") or model_name,
            "performance_score": benchmark_profile.get("performance_score", 0),
            "value_score": benchmark_profile.get("value_score", 0),
            "benchmark_count": benchmark_profile.get("submission_count", 0),
            "last_benchmark_date": benchmark_profile.get("latest_date") or "",
            "best_for": (recommendation_lane or {}).get("description") or benchmark_profile.get("best_use_case") or benchmark_profile.get("summary") or "",
            "summary": benchmark_profile.get("summary") or (recommendation_lane or {}).get("description") or "",
            "context_window": int(context_window or 0) if context_window else (benchmark_profile.get("metrics") or {}).get("context_window"),
            "released": (recommendation_lane or {}).get("released") or "",
            "pricing": pricing,
            "quality": quality,
            "capabilities": capabilities,
            "supports_tools": supports_tools,
            "input_modalities": input_modalities,
            "output_modalities": output_modalities,
            "sources": (recommendation_lane or {}).get("sources") or [],
        }
        benchmark_metrics = benchmark_profile.get("metrics") or {}
        if benchmark_profile.get("performance_score") is not None:
            profile["performance_score"] = benchmark_profile.get("performance_score")
        if benchmark_profile.get("value_score") is not None:
            profile["value_score"] = benchmark_profile.get("value_score")
        if benchmark_profile.get("sources"):
            profile["benchmark_sources"] = benchmark_profile.get("sources") or []
        profile["benchmark_metrics"] = benchmark_metrics
        if benchmark_metrics.get("context_window") and not profile.get("context_window"):
            profile["context_window"] = benchmark_metrics.get("context_window")
        if benchmark_metrics.get("blended_price_per_1m") is not None:
            profile["pricing"]["blended_per_1m"] = benchmark_metrics.get("blended_price_per_1m")
        if benchmark_metrics.get("input_price_per_1m") is not None:
            profile["pricing"]["input_per_1m"] = benchmark_metrics.get("input_price_per_1m")
        if benchmark_metrics.get("output_price_per_1m") is not None:
            profile["pricing"]["output_per_1m"] = benchmark_metrics.get("output_price_per_1m")
        from distr.core.services.llm_benchmark_service import build_cross_provider_pricing
        profile["provider_prices"] = build_cross_provider_pricing(model_name or profile.get("model_label") or "")
        return JSONResponse({"profile": profile})

    @router.post("/llms/vision/validate")
    @route_handler("validate vision model", fallback={"ok": False, "reason": "Validation failed"})
    async def validate_vision_model(payload: dict | None = None):
        """Probe whether the given (or currently configured) vision model can see images.

        Nothing else validates a typed cloud model: the settings capability filter
        only covers the Ollama browser list. This sends a small solid-colour image
        and checks the model names the colour.
        """
        data = payload or {}
        provider = str(data.get("provider") or "").strip()
        model = str(data.get("model") or "").strip()
        if not provider or not model:
            from distr.core.settings import load_settings_from_db

            settings = load_settings_from_db()
            provider = provider or str(settings.get("vision_llm_provider") or "").strip()
            model = model or str(settings.get("vision_llm_model") or "").strip()

        from distr.core.agent.tools.vision.vision_probe import probe_vision_capability

        result = await asyncio.to_thread(probe_vision_capability, provider, model)
        return JSONResponse(result)

    @router.post("/llms/models/reload")
    @route_handler("reload model catalog cache", fallback={"success": False})
    async def reload_llm_models_cache(payload: dict | None = None):
        from distr.core.chat import provider_slug
        from distr.core.services.model_catalog_cache import flush_model_catalog_cache

        provider = provider_slug((payload or {}).get("provider") or "")
        removed = flush_model_catalog_cache(provider or None)
        return JSONResponse({
            "success": True,
            "provider": provider or "",
            "removed": removed,
            "message": "Model catalog cache flushed",
        })

    @router.get("/llms/recommendations")
    @route_handler("load model recommendations", fallback={"providers": {}, "last_updated": None})
    async def get_model_recommendations(provider: str = None):
        """Return cached model recommendations, optionally filtered by provider."""
        from distr.core.services.model_recommendations import load_recommendations
        data = load_recommendations(provider)
        return JSONResponse(data)

    @router.get("/llms/benchmark")
    @route_handler("load LLM benchmark modal payload", fallback={"leaderboard": [], "selected_model": None, "comparison_model": None})
    async def get_llm_benchmark(
        type: str,
        provider: str = "",
        model: str = "",
        compare_model: str = "",
        compare_provider: str = "",
        sort: str = "performance",
        limit: int = 160,
        category: str = "",
    ):
        from distr.core.services.llm_benchmark_service import build_llm_benchmark_payload

        safe_limit = min(max(int(limit or 160), 1), 250)
        payload = build_llm_benchmark_payload(
            llm_type=type,
            provider=provider,
            model=model,
            compare_model=compare_model,
            compare_provider=compare_provider,
            sort=sort,
            limit=safe_limit,
            category=category,
        )
        return JSONResponse(payload)

    @router.post("/llms/recommendations/refresh")
    @route_handler("start recommendations refresh")
    async def refresh_model_recommendations():
        """Trigger background agent to regenerate recommendations."""
        import threading
        from distr.core.services.model_recommendations import (
            refresh_recommendations, _refresh_running
        )
        if _refresh_running:
            return JSONResponse({"status": "already_running"}, status_code=409)
        threading.Thread(target=refresh_recommendations, daemon=True).start()
        return JSONResponse({"status": "started"})

    @router.get("/ollama/library")
    @route_handler("get Ollama library", fallback={"models": []})
    async def get_ollama_library():
        """Return available Ollama models from library with sizes and installed status."""
        from distr.gui.utils.get_ollama_models import get_available_ollama_models_with_sizes, fetch_and_cache_ollama_models
        models = get_available_ollama_models_with_sizes()
        if not models:
            await asyncio.to_thread(fetch_and_cache_ollama_models)
            models = get_available_ollama_models_with_sizes()
        return JSONResponse({"models": models})

    @router.post("/ollama/refresh-library")
    @route_handler("refresh Ollama library")
    async def refresh_ollama_library():
        """Refresh Ollama library cache (scrape ollama.com)."""
        from distr.gui.utils.get_ollama_models import scrape_ollama_library
        scrape_ollama_library()
        return JSONResponse({"success": True, "message": "Library refreshed"})

    @router.post("/ollama/pull")
    @route_handler("pull Ollama model")
    async def pull_ollama_model_route(body: OllamaPullRequest):
        """Pull/download an Ollama model."""
        from distr.gui.utils.get_ollama_models import pull_ollama_model
        model_name = (body.model or "").strip()
        if not model_name:
            return JSONResponse({"success": False, "message": "Model name required"})
        size = (body.size or "").strip() or None
        success, message = await asyncio.to_thread(pull_ollama_model, model_name, size)
        return JSONResponse({"success": success, "message": message})
