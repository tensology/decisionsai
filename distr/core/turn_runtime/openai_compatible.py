"""Streaming OpenAI-compatible model adapter for native Development turns."""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any, Callable

from distr.core.turn_runtime.contracts import ModelResponse, ModelToolCall


_PROVIDERS = {
    "openai": ("openai_key", None),
    "groq": ("groq_key", "https://api.groq.com/openai/v1"),
    "openrouter": ("openrouter_key", "https://openrouter.ai/api/v1"),
    "kilocode": ("kilo_key", "https://ai-gateway.kilo.ai/api/v1"),
    "gemini": ("gemini_key", "https://generativelanguage.googleapis.com/v1beta/openai/"),
    "nvidia": ("nvidia_key", "https://integrate.api.nvidia.com/v1"),
    "ollama": (None, "http://127.0.0.1:11434/v1"),
}


def normalize_openai_provider(provider: str) -> str:
    value = str(provider or "").strip().lower()
    aliases = {
        "kilo": "kilocode",
        "kilo code": "kilocode",
        "google": "gemini",
        "google gemini": "gemini",
    }
    return aliases.get(value, value)


def supports_openai_compatible_provider(provider: str) -> bool:
    return normalize_openai_provider(provider) in _PROVIDERS


class OpenAICompatibleModelAdapter:
    """Normalize streaming text and tool calls from OpenAI-compatible providers."""

    adapter_id = "openai_compatible"

    def __init__(
        self,
        *,
        provider: str,
        model: str,
        settings: dict[str, Any],
        client: Any | None = None,
        reasoning_effort: str = "",
        use_responses_api: bool | None = None,
    ) -> None:
        self.provider = normalize_openai_provider(provider)
        self.model = str(model or "").strip()
        self.reasoning_effort = str(reasoning_effort or "").strip().lower()
        if use_responses_api is None:
            env_flag = os.environ.get("DECISIONSAI_OPENAI_RESPONSES_API", "").strip().lower()
            self.use_responses_api = self.provider == "openai" and env_flag in {"1", "true", "yes", "on"}
        else:
            self.use_responses_api = bool(use_responses_api) and self.provider == "openai"
        if self.provider not in _PROVIDERS:
            raise ValueError(f"Unsupported native model provider: {provider}")
        if not self.model or self.model == "auto":
            raise ValueError("Native model execution requires a concrete model.")
        if self.provider == "gemini":
            from distr.core.project_cli_backends.agy_models import is_agy_cli_only_model

            if is_agy_cli_only_model(self.model):
                raise ValueError(
                    f"Antigravity CLI model id {self.model!r} cannot be sent to the Gemini API. "
                    "Run this route through the agy CLI backend."
                )
        key_name, base_url = _PROVIDERS[self.provider]
        api_key = "ollama" if key_name is None else str(settings.get(key_name) or "").strip()
        if not api_key:
            raise ValueError(f"No API key is configured for {self.provider}.")
        if client is None:
            from openai import OpenAI

            kwargs: dict[str, Any] = {"api_key": api_key}
            if base_url:
                kwargs["base_url"] = base_url
            client = OpenAI(**kwargs)
        self._client = client

    @staticmethod
    def _messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        normalized: list[dict[str, Any]] = []
        for message in messages:
            role = str(message.get("role") or "user")
            if role == "assistant" and message.get("tool_calls"):
                normalized.append(
                    {
                        "role": "assistant",
                        "content": message.get("content") or "",
                        "tool_calls": [
                            {
                                "id": str(call.get("id") or ""),
                                "type": "function",
                                "function": {
                                    "name": str(call.get("name") or ""),
                                    "arguments": json.dumps(call.get("arguments") or {}, ensure_ascii=False),
                                },
                            }
                            for call in message.get("tool_calls") or []
                        ],
                    }
                )
            elif role == "tool":
                normalized.append(
                    {
                        "role": "tool",
                        "tool_call_id": str(message.get("tool_call_id") or ""),
                        "content": str(message.get("content") or ""),
                    }
                )
            else:
                normalized.append({"role": role, "content": message.get("content") or ""})
        return normalized

    @staticmethod
    def _token_parameter(model: str) -> tuple[str, int]:
        lower = model.lower()
        key = (
            "max_completion_tokens"
            if lower.startswith(("gpt-5", "gpt-6", "o1", "o3", "o4", "o5", "astra"))
            else "max_tokens"
        )
        return key, 8192

    @staticmethod
    def _resolve_reasoning_effort(provider: str, model: str, effort: str) -> str | None:
        val = str(effort or "").strip().lower()
        if not val or val in {"default", "auto", "none"}:
            return None
        if provider not in {"openai", "gemini", "openrouter", "kilocode"}:
            return None
        # Gemini /v1beta/openai/ rejects reasoning_effort="minimal" with 400 INVALID_ARGUMENT
        # on gemini-4-carbon, gemini-4-neon, and gemini-4-hydrogen (supported on gemini-helium).
        if provider == "gemini" and val == "minimal":
            ml = model.lower()
            if any(tier in ml for tier in ("gemini-4-carbon", "gemini-4-neon", "gemini-4-hydrogen")):
                return "low"
        return val

    @staticmethod
    def _responses_input(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for message in messages:
            role = str(message.get("role") or "user")
            if role == "assistant" and message.get("tool_calls"):
                if message.get("content"):
                    items.append({"role": "assistant", "content": str(message["content"])})
                for call in message.get("tool_calls") or []:
                    items.append(
                        {
                            "type": "function_call",
                            "call_id": str(call.get("id") or ""),
                            "name": str(call.get("name") or ""),
                            "arguments": json.dumps(call.get("arguments") or {}, ensure_ascii=False),
                        }
                    )
            elif role == "tool":
                items.append(
                    {
                        "type": "function_call_output",
                        "call_id": str(message.get("tool_call_id") or ""),
                        "output": str(message.get("content") or ""),
                    }
                )
            else:
                items.append({"role": role, "content": str(message.get("content") or "")})
        return items

    @staticmethod
    def _responses_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        converted: list[dict[str, Any]] = []
        for tool in tools or []:
            if not isinstance(tool, dict):
                continue
            fn = tool.get("function") if isinstance(tool.get("function"), dict) else None
            if fn is not None:
                converted.append(
                    {
                        "type": "function",
                        "name": str(fn.get("name") or ""),
                        "description": str(fn.get("description") or ""),
                        "parameters": fn.get("parameters") or {"type": "object", "properties": {}},
                    }
                )
            else:
                converted.append(dict(tool))
        return converted

    def _complete_via_responses_sync(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        on_delta: Callable[[str], None] | None,
    ) -> ModelResponse:
        kwargs: dict[str, Any] = {
            "model": self.model,
            "input": self._responses_input(messages),
            "stream": True,
            "max_output_tokens": 8192,
        }
        resolved_effort = self._resolve_reasoning_effort(
            self.provider, self.model, self.reasoning_effort
        )
        if resolved_effort:
            kwargs["reasoning"] = {"effort": resolved_effort}
        if tools:
            kwargs["tools"] = self._responses_tools(tools)

        stream = self._client.responses.create(**kwargs)
        text_parts: list[str] = []
        pending_calls: dict[str, dict[str, str]] = {}
        call_order: list[str] = []
        finish_reason = "stop"
        refused = False
        usage: dict[str, Any] = {}

        for event in stream:
            etype = str(getattr(event, "type", "") or (event.get("type") if isinstance(event, dict) else ""))
            if etype == "response.output_text.delta":
                delta = getattr(event, "delta", None) if not isinstance(event, dict) else event.get("delta")
                if delta:
                    text_parts.append(str(delta))
                    if on_delta:
                        on_delta(str(delta))
            elif etype == "response.refusal.delta":
                refused = True
            elif etype == "response.output_item.added":
                item = getattr(event, "item", None) if not isinstance(event, dict) else event.get("item")
                itype = getattr(item, "type", None) if not isinstance(item, dict) else item.get("type")
                if itype == "function_call":
                    item_id = str((getattr(item, "id", None) if not isinstance(item, dict) else item.get("id")) or "")
                    call_id = str((getattr(item, "call_id", None) if not isinstance(item, dict) else item.get("call_id")) or item_id)
                    name = str((getattr(item, "name", None) if not isinstance(item, dict) else item.get("name")) or "")
                    key = item_id or call_id or f"call-{len(call_order)}"
                    if key not in pending_calls:
                        call_order.append(key)
                        pending_calls[key] = {"id": call_id or key, "name": name, "arguments": ""}
            elif etype == "response.function_call_arguments.delta":
                item_id = str((getattr(event, "item_id", None) if not isinstance(event, dict) else event.get("item_id")) or "")
                delta = getattr(event, "delta", None) if not isinstance(event, dict) else event.get("delta")
                if item_id and delta:
                    if item_id not in pending_calls:
                        call_order.append(item_id)
                        pending_calls[item_id] = {"id": item_id, "name": "", "arguments": ""}
                    pending_calls[item_id]["arguments"] += str(delta)
            elif etype == "response.completed":
                resp = getattr(event, "response", None) if not isinstance(event, dict) else event.get("response")
                raw_usage = getattr(resp, "usage", None) if resp is not None and not isinstance(resp, dict) else (resp.get("usage") if isinstance(resp, dict) else None)
                if raw_usage:
                    usage = dict(raw_usage.model_dump()) if hasattr(raw_usage, "model_dump") else (dict(raw_usage) if isinstance(raw_usage, dict) else {})
                status = getattr(resp, "status", None) if resp is not None and not isinstance(resp, dict) else (resp.get("status") if isinstance(resp, dict) else None)
                if status == "incomplete":
                    finish_reason = "length"

        tool_calls: list[ModelToolCall] = []
        for idx, key in enumerate(call_order):
            call = pending_calls[key]
            raw_arguments = call["arguments"].strip()
            try:
                arguments = json.loads(raw_arguments) if raw_arguments else {}
            except (TypeError, ValueError, json.JSONDecodeError):
                arguments = {"_raw": raw_arguments}
            tool_calls.append(
                ModelToolCall(
                    call_id=call["id"] or f"call-{idx}",
                    name=call["name"],
                    arguments=arguments if isinstance(arguments, dict) else {"value": arguments},
                )
            )
        if tool_calls and finish_reason == "stop":
            finish_reason = "tool_calls"
        return ModelResponse(
            text="".join(text_parts),
            tool_calls=tuple(tool_calls),
            finish_reason="refusal" if refused else finish_reason,
            usage=usage,
        )

    def _complete_sync(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        on_delta: Callable[[str], None] | None,
    ) -> ModelResponse:
        if self.use_responses_api and getattr(self._client, "responses", None) is not None:
            return self._complete_via_responses_sync(messages, tools, on_delta)
        token_key, token_value = self._token_parameter(self.model)
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": self._messages(messages),
            "stream": True,
            token_key: token_value,
        }
        resolved_effort = self._resolve_reasoning_effort(
            self.provider, self.model, self.reasoning_effort
        )
        if resolved_effort:
            kwargs["reasoning_effort"] = resolved_effort
        if tools:
            kwargs["tools"] = tools
        stream = self._client.chat.completions.create(**kwargs)
        text_parts: list[str] = []
        pending_calls: dict[int, dict[str, str]] = {}
        finish_reason = "stream_incomplete"
        refused = False
        usage: dict[str, Any] = {}

        for chunk in stream:
            raw_usage = getattr(chunk, "usage", None)
            if raw_usage:
                if hasattr(raw_usage, "model_dump"):
                    usage = dict(raw_usage.model_dump() or {})
                elif isinstance(raw_usage, dict):
                    usage = dict(raw_usage)
            choices = getattr(chunk, "choices", None) or []
            if not choices:
                continue
            choice = choices[0]
            if getattr(choice, "finish_reason", None):
                finish_reason = str(choice.finish_reason)
            delta = getattr(choice, "delta", None)
            if delta is None:
                continue
            refused = refused or bool(getattr(delta, "refusal", None))
            content = getattr(delta, "content", None) or ""
            if content:
                text_parts.append(str(content))
                if on_delta:
                    on_delta(str(content))
            for raw_call in getattr(delta, "tool_calls", None) or []:
                index = int(getattr(raw_call, "index", 0) or 0)
                entry = pending_calls.setdefault(index, {"id": "", "name": "", "arguments": ""})
                if getattr(raw_call, "id", None):
                    entry["id"] = str(raw_call.id)
                function = getattr(raw_call, "function", None)
                if function is not None:
                    if getattr(function, "name", None):
                        entry["name"] += str(function.name)
                    if getattr(function, "arguments", None):
                        entry["arguments"] += str(function.arguments)

        tool_calls: list[ModelToolCall] = []
        for index, call in sorted(pending_calls.items()):
            raw_arguments = call["arguments"].strip()
            try:
                arguments = json.loads(raw_arguments) if raw_arguments else {}
            except (TypeError, ValueError, json.JSONDecodeError):
                arguments = {"_raw": raw_arguments}
            tool_calls.append(
                ModelToolCall(
                    call_id=call["id"] or f"call-{index}",
                    name=call["name"],
                    arguments=arguments if isinstance(arguments, dict) else {"value": arguments},
                )
            )
        return ModelResponse(
            text="".join(text_parts),
            tool_calls=tuple(tool_calls),
            finish_reason="refusal" if refused else finish_reason,
            usage=usage,
        )

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        on_delta: Callable[[str], None] | None = None,
    ) -> ModelResponse:
        return await asyncio.to_thread(self._complete_sync, messages, tools, on_delta)
