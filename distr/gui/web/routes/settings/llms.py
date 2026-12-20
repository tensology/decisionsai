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
        sort: str = "performance",
        limit: int = 160,
    ):
        from distr.core.services.llm_benchmark_service import build_llm_benchmark_payload

        safe_limit = min(max(int(limit or 160), 1), 250)
        payload = build_llm_benchmark_payload(
            llm_type=type,
            provider=provider,
            model=model,
            compare_model=compare_model,
            sort=sort,
            limit=safe_limit,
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
        from distr.gui.utils.get_ollama_models import get_available_ollama_models_with_sizes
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
