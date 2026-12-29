"""Phase 1: Hermetic Everyday DST Sandbox & Virtual Clock.

Wires the real everyday personal-assistant runtime components together inside an
isolated per-seed temporary home directory so multi-turn chaos simulations can
run deterministically in milliseconds with zero writes to the real user home.
"""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import random
import tempfile
import threading
import time
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import patch

import numpy as np

from distr.core.agent.loop_guard import (
    ReadLoopGuard,
    observe_tool_calls,
    observe_tool_results,
    silent_budget_instruction,
    stop_instruction,
)
from distr.core.agent.services.llm.context_selection import select_messages_for_context
from distr.core.agent.services.llm.fast_action_detector import detect_fast_action
from distr.core.agent.services.llm.mixins.telegram import TelegramMixin
from distr.core.agent.services.llm.tool_execution_policy import (
    remember_successful_tool_call,
    tool_execution_block_reason,
)
from distr.core.agent.services.stt.whisper import WhisperSTTService
from distr.core.agent.tools.files.file_operations import FileOperationsTool
from distr.core.agent.tools.vision import image_generator as ig
from distr.core.agent.tools.vision.vision_analyzer import (
    VisionAnalyzerInput,
    _resolve_missing_image_path,
)
from distr.core.integrations.telegram.telegram_reflex import try_handle_reflex


class VirtualClock:
    """Deterministic monotonic clock for DST simulations."""

    def __init__(self, start: float = 1000.0) -> None:
        self._now = float(start)

    def now(self) -> float:
        return self._now

    def advance(self, seconds: float) -> float:
        self._now += max(0.0, float(seconds))
        return self._now


@dataclass
class TurnTrace:
    turn_index: int
    surface: str  # "desktop_voice" | "telegram"
    user_prompt: str
    raw_user_message: str
    provider_messages: list[dict[str, Any]] = field(default_factory=list)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    tool_blocks: list[dict[str, Any]] = field(default_factory=list)
    telegram_sent: list[dict[str, Any]] = field(default_factory=list)
    artifacts_created: list[str] = field(default_factory=list)
    maps_links: list[str] = field(default_factory=list)
    assistant_reply: str = ""
    guard_verdict: str = ""
    startup_latency_ms: float = 0.0
    stt_calls: list[str] = field(default_factory=list)
    stt_output: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


class _SandboxTelegramService(TelegramMixin):
    """Minimal host exposing TelegramMixin gates on top of the sandbox message list."""

    def __init__(self, *, is_telegram: bool, messages: list[dict[str, Any]]) -> None:
        self._is_telegram_request = is_telegram
        self._messages = messages


class EverydayDSTSandbox:
    """Hermetic, seeded everyday-agent runtime for Deterministic Simulation Testing."""

    def __init__(self, seed: int = 1, base_dir: Optional[Path] = None) -> None:
        self.seed = int(seed)
        self.rng = random.Random(self.seed)
        self.clock = VirtualClock(start=10_000.0)
        self._owns_dir = base_dir is None
        self._tmp_ctx = tempfile.TemporaryDirectory(prefix=f"dst_seed_{self.seed}_") if base_dir is None else None
        self.home = Path(self._tmp_ctx.name) if self._tmp_ctx is not None else Path(base_dir)
        self.downloads = self.home / "Downloads"
        self.desktop = self.home / "Desktop"
        self.documents = self.home / "Documents"
        self.decisions_dir = self.home / ".decisions"
        self.dropped_dir = self.decisions_dir / "dropped_files"
        self.cache_dir = self.decisions_dir / "cache"
        self.telegram_cache = self.cache_dir / "telegram_images"
        for d in (
            self.downloads,
            self.desktop,
            self.documents,
            self.dropped_dir,
            self.cache_dir,
            self.telegram_cache,
        ):
            d.mkdir(parents=True, exist_ok=True)

        self.image_context_file = self.cache_dir / "last_image_context.json"
        self.dropped_files_json = self.dropped_dir / "current_files.json"
        self.messages: list[dict[str, Any]] = [
            {
                "role": "system",
                "content": (
                    "You are Hayley, Paul's everyday personal assistant. "
                    "Execute explicit file, image, Telegram, and maps requests directly."
                ),
            }
        ]
        self.dropped_files: list[str] = []
        self.traces: list[TurnTrace] = []
        self.file_tool = FileOperationsTool()
        self._stack = ExitStack()
        self._entered = False

    def __enter__(self) -> "EverydayDSTSandbox":
        self._stack.enter_context(patch.object(ig, "_IMAGE_CONTEXT_FILE", self.image_context_file))
        self._stack.enter_context(patch.dict(os.environ, {"HOME": str(self.home)}))
        self._entered = True
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self._stack.close()
        self._entered = False
        if self._tmp_ctx is not None:
            self._tmp_ctx.cleanup()

    def create_sample_image(self, rel_path: str, payload: bytes = b"\x89PNG\r\n\x1a\nDSTIMG") -> Path:
        target = self.home / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        return target

    def drop_file_on_oracle(self, path: Path, *, is_image: bool = True) -> None:
        path_str = str(path)
        self.dropped_files.append(path_str)
        data = {
            "files": list(self.dropped_files),
            "dropped_folders": [],
            "file_timestamps": {p: self.clock.now() for p in self.dropped_files},
        }
        self.dropped_files_json.write_text(json.dumps(data), encoding="utf-8")
        if is_image and path.is_file():
            ig.remember_image_context(uploaded_path=path_str, clear_generated=True)
        # Mirror file_drop.py's neutral notification banner
        self.messages.append(
            {
                "role": "assistant",
                "content": (
                    f"📎 1 file(s) just dropped on Oracle:\n"
                    f"  [1] 📄 {path.name} ({path_str})\n\n"
                    "⚡ Most recently dropped item(s). If the user already gave an instruction, "
                    "execute it directly on these item(s); only ask what to do if no instruction was given."
                ),
            }
        )

    def upload_telegram_image(self, path: Path) -> None:
        ig.remember_image_context(uploaded_path=str(path), clear_generated=True)

    def decorate_user_prompt(self, user_prompt: str, *, surface: str = "desktop_voice") -> str:
        """Apply the same active-image context decoration as turn_activation.py."""
        decorated = user_prompt
        if ig.has_recent_image_context(max_age_seconds=7200.0):
            ctx = ig.load_image_context()
            parts = []
            if ctx.get("last_uploaded_image"):
                parts.append(f"original uploaded photo ({ctx['last_uploaded_image']})")
            if ctx.get("last_generated_image"):
                parts.append(f"latest generated render ({ctx['last_generated_image']})")
            if parts:
                decorated = (
                    f"{user_prompt}\n\n"
                    f"[Active image context: {', '.join(parts)} are ALREADY saved on disk and "
                    "are automatically attached as reference images when you call the `image_generator` tool.]"
                )
        return decorated

    def run_stt_clip(
        self,
        *,
        auto_detect_text: str,
        pinned_en_text: str,
        expected_lang: str = "en",
    ) -> tuple[list[str], str]:
        """Run the real WhisperSTTService._transcribe_audio_np hallucination-retry path."""
        calls: list[str] = []

        class _FakeWhisperModel:
            def transcribe(self, _audio_np, **kwargs):
                lang = kwargs.get("language", "")
                calls.append(lang)
                if lang == "":
                    return [SimpleNamespace(text=auto_detect_text)]
                return [SimpleNamespace(text=pinned_en_text)]

        svc = object.__new__(WhisperSTTService)
        svc.model = _FakeWhisperModel()
        svc._model_transcribe_lock = threading.Lock()
        svc._get_model_transcribe_lock = lambda: svc._model_transcribe_lock
        svc._ensure_model_loaded = lambda: None
        svc._reaper_key = None

        with (
            patch("distr.core.agent.language_detect.should_auto_detect_stt", return_value=True),
            patch("distr.core.i18n.get_stt_language_code", return_value=expected_lang),
        ):
            segs = svc._transcribe_audio_np(np.zeros(16000, dtype=np.float32))
        text = " ".join(getattr(s, "text", "") for s in segs).strip()
        return calls, text

    def run_turn(
        self,
        *,
        user_prompt: str,
        surface: str = "desktop_voice",
        planned_tools: Optional[list[dict[str, Any]]] = None,
        max_context_tokens: int = 2400,
        audit_delay_sec: float = 0.0,
    ) -> TurnTrace:
        """Execute one realistic turn through the wired everyday runtime."""
        turn_idx = len(self.traces) + 1
        t0 = time.perf_counter()

        # Simulate async non-blocking audit dispatch (matches chat_manager.py)
        if audit_delay_sec > 0:
            threading.Thread(
                target=lambda: time.sleep(min(audit_delay_sec, 0.05)),
                name="dst-audit",
                daemon=True,
            ).start()
        startup_ms = (time.perf_counter() - t0) * 1000.0

        decorated = self.decorate_user_prompt(user_prompt, surface=surface)
        trace = TurnTrace(
            turn_index=turn_idx,
            surface=surface,
            user_prompt=user_prompt,
            raw_user_message=decorated,
            startup_latency_ms=startup_ms,
        )

        # 1. Telegram sub-second reflex layer
        if surface == "telegram":
            reflex = try_handle_reflex(
                user_prompt,
                search_dirs=[self.downloads, self.documents, self.desktop],
            )
            if reflex.handled:
                trace.assistant_reply = reflex.text or ""
                if reflex.kind == "address_maps" and reflex.metadata.get("links"):
                    trace.maps_links = list(reflex.metadata["links"].values())
                if reflex.document_path:
                    trace.telegram_sent.append({"kind": "document", "path": reflex.document_path})
                self.messages.append({"role": "user", "content": decorated})
                self.messages.append({"role": "assistant", "content": trace.assistant_reply})
                trace.provider_messages = select_messages_for_context(
                    self.messages, max_tokens=max_context_tokens, reserve_tokens=256
                )
                self.traces.append(trace)
                return trace

        # 2. Fast action detector for dictation recovery
        fast = detect_fast_action(user_prompt)
        if fast is not None and fast.tool_name == "type_text" and fast.tool_args.get("source") == "last_dictation":
            self.messages.append({"role": "user", "content": decorated})
            trace.assistant_reply = "I've typed that for you."
            self.messages.append({"role": "assistant", "content": trace.assistant_reply})
            trace.provider_messages = select_messages_for_context(
                self.messages, max_tokens=max_context_tokens, reserve_tokens=256
            )
            self.traces.append(trace)
            return trace

        # 3. Full tool-chaining + policy + loop-guard + context-selection turn
        self.messages.append({"role": "user", "content": decorated})
        owner = SimpleNamespace(chat_manager=None, _messages=self.messages)
        guard = ReadLoopGuard.for_chat()
        guard.started_monotonic = self.clock.now()
        tg_service = _SandboxTelegramService(
            is_telegram=(surface == "telegram"),
            messages=self.messages,
        )

        for step_idx, spec in enumerate(planned_tools or [], start=1):
            tool_name = str(spec["tool_name"])
            args = dict(spec.get("arguments") or {})
            latency = float(spec.get("latency_sec", 0.5))
            call_id = f"dst_call_{turn_idx}_{step_idx}"

            block = tool_execution_block_reason(owner, tool_name, args, decorated)
            trace.tool_calls.append({"tool_name": tool_name, "arguments": args, "blocked": bool(block)})
            if block:
                trace.tool_blocks.append({"tool_name": tool_name, "arguments": args, "reason": block})
                result_text = block
            else:
                result_text = self._execute_sandbox_tool(tool_name, args, trace, tg_service)
                remember_successful_tool_call(owner, tool_name, args, decorated, result_text)

            self.clock.advance(latency)
            oa_call = {
                "id": call_id,
                "type": "function",
                "function": {"name": tool_name, "arguments": json.dumps(args)},
            }
            self.messages.append({"role": "assistant", "content": None, "tool_calls": [oa_call]})
            self.messages.append(
                {"role": "tool", "tool_call_id": call_id, "name": tool_name, "content": result_text}
            )

            verdict = observe_tool_calls(guard, [oa_call])
            if verdict != "stop":
                res_verdict = observe_tool_results(
                    guard, self.messages, last_n=1, now_monotonic=self.clock.now()
                )
                if res_verdict in ("stop", "silent_budget"):
                    verdict = res_verdict
            if verdict == "silent_budget":
                trace.guard_verdict = "silent_budget"
                self.messages.append({"role": "user", "content": silent_budget_instruction(guard)})
                break
            if verdict == "stop":
                trace.guard_verdict = "stop"
                self.messages.append({"role": "user", "content": stop_instruction(guard)})
                break

        # 4. Final provider context selection for synthesis
        trace.provider_messages = select_messages_for_context(
            self.messages, max_tokens=max_context_tokens, reserve_tokens=256
        )
        # Synthesize grounded reply based strictly on what survived in provider_messages
        has_user_prompt = any(m.get("content") == decorated for m in trace.provider_messages)
        if not has_user_prompt:
            trace.assistant_reply = "Okay, I got your file. What do you want me to do with it?"
        elif trace.artifacts_created:
            trace.assistant_reply = f"Done, created {Path(trace.artifacts_created[-1]).name}."
        else:
            trace.assistant_reply = f"Handled request: {user_prompt[:80]}"

        self.messages.append({"role": "assistant", "content": trace.assistant_reply})
        self.traces.append(trace)
        return trace

    def _execute_sandbox_tool(
        self,
        tool_name: str,
        args: dict[str, Any],
        trace: TurnTrace,
        tg_service: _SandboxTelegramService,
    ) -> str:
        # Unwrap call_domain_tool
        if tool_name == "call_domain_tool":
            inner_name = str(args.get("tool_name") or "")
            inner_args = dict(args.get("arguments") or {})
            return self._execute_sandbox_tool(inner_name, inner_args, trace, tg_service)

        if tool_name == "vision_analyzer":
            validated = VisionAnalyzerInput(**args)
            fp = validated.file_path
            if fp:
                expanded = os.path.expanduser(fp)
                if not os.path.exists(expanded):
                    relocated = _resolve_missing_image_path(expanded)
                    if not relocated:
                        return f"Error: File not found: {expanded}"
                    expanded = relocated
                return f"Vision extracted from {Path(expanded).name}: | Time | Activity | 06:00 Run | 07:00 Mobility |"
            return "Vision extracted from latest dropped image: | Time | Activity | 06:00 Run |"

        if tool_name == "file_operations":
            op = str(args.get("operation") or "")
            res = self.file_tool._run(**args)
            if op in ("create", "copy", "move") and "error" not in res.lower():
                target = args.get("destination") or args.get("path")
                if target:
                    trace.artifacts_created.append(os.path.expanduser(str(target)))
            return res

        if tool_name == "screenshot_analyzer":
            shot = self.cache_dir / f"screenshot_{int(self.clock.now())}.png"
            shot.write_bytes(b"\x89PNG\r\n\x1a\nSHOT")
            if tg_service._should_auto_send_file_to_telegram():
                trace.telegram_sent.append({"kind": "screenshot", "path": str(shot)})
            return f"Result: {shot}"

        if tool_name == "image_generator":
            out = self.desktop / f"generated_{int(self.clock.now())}.png"
            out.write_bytes(b"\x89PNG\r\n\x1a\nGEN")
            ig.remember_image_context(generated_path=str(out))
            trace.artifacts_created.append(str(out))
            if tg_service._is_telegram_request:
                trace.telegram_sent.append({"kind": "image", "path": str(out)})
            return f"Generated image saved to {out}"

        return f"Executed {tool_name}: ok"
