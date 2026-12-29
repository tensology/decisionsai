"""100x Real-Pipeline Harness: Drives the ACTUAL OpenAICompatibleLLMService,
BackgroundChain, ToolExecutionPolicy, ReadLoopGuard, TelegramMixin, and real
everyday tools against a deterministic FakeAsyncOpenAI streaming server inside
a hermetic sandboxed $HOME.

Zero re-implementation of the agent loop: every test executes the real
await service._generate_response() code path end-to-end. Supports building
tools through the real production loader (load_tools / warm_tool_cache)
while mocking only external providers, network, and desktop I/O at the boundary.
"""
from __future__ import annotations

import asyncio
from contextlib import ExitStack
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
from queue import Queue
import tempfile
from types import SimpleNamespace
from typing import Any, Optional, Sequence
from unittest.mock import patch

from PIL import Image, ImageDraw

from distr.core.agent.services.llm.openai_compat import OpenAICompatibleLLMService
from distr.core.agent.tools import loader as tool_loader
from distr.core.agent.tools.call_domain_tool import CallDomainTool
from distr.core.agent.tools.files.file_operations import FileOperationsTool
from distr.core.agent.tools.integrations.mobile_life_tool import MobileLifeTool
from distr.core.agent.tools.integrations.send_file_to_telegram import SendFileToTelegramTool
from distr.core.agent.tools.registry import reset_tool_registry_for_tests
from distr.core.agent.tools.vision import image_generator as ig
from distr.core.agent.tools.vision.vision_analyzer import VisionAnalyzerTool


@dataclass
class ScriptedStreamTurn:
    """One scripted OpenAI streaming response (text chunks and/or tool calls)."""

    text_chunks: list[str] = field(default_factory=list)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    raise_error: Optional[Exception] = None
    delay_per_chunk_sec: float = 0.0
    # Optional deterministic synchronization gates (replaces real-time sleeps in tests):
    # - on_first_chunk is set as soon as the first chunk is about to be yielded.
    # - release_gate (if provided) is awaited before yielding the second chunk.
    on_first_chunk: Optional[asyncio.Event] = None
    release_gate: Optional[asyncio.Event] = None


class _FakeAsyncStream:
    """Async iterator yielding OpenAI ChatCompletionChunk-shaped objects."""

    def __init__(self, turn: ScriptedStreamTurn) -> None:
        self._turn = turn
        self._items: list[Any] = []
        for txt in turn.text_chunks:
            self._items.append(
                SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(content=txt, tool_calls=None),
                            finish_reason=None,
                        )
                    ]
                )
            )
        for idx, tc in enumerate(turn.tool_calls):
            raw_args = tc.get("arguments")
            if not isinstance(raw_args, str):
                raw_args = json.dumps(raw_args or {})
            # Split arguments across 2 chunks to exercise real streaming JSON assembly
            mid = max(1, len(raw_args) // 2)
            part1, part2 = raw_args[:mid], raw_args[mid:]
            tc_id = tc.get("id") or f"call_real_{idx}"
            tc_name = tc["name"]
            self._items.append(
                SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(
                                content=None,
                                tool_calls=[
                                    SimpleNamespace(
                                        index=idx,
                                        id=tc_id,
                                        function=SimpleNamespace(name=tc_name, arguments=part1),
                                    )
                                ],
                            ),
                            finish_reason=None,
                        )
                    ]
                )
            )
            if part2:
                self._items.append(
                    SimpleNamespace(
                        choices=[
                            SimpleNamespace(
                                delta=SimpleNamespace(
                                    content=None,
                                    tool_calls=[
                                        SimpleNamespace(
                                            index=idx,
                                            id=None,
                                            function=SimpleNamespace(name=None, arguments=part2),
                                        )
                                    ],
                                ),
                                finish_reason=None,
                            )
                        ]
                    )
                )
        self._idx = 0

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._turn.raise_error is not None and self._idx == 0:
            err = self._turn.raise_error
            self._idx += 1
            raise err
        if self._idx >= len(self._items):
            raise StopAsyncIteration
        if self._idx == 0 and self._turn.on_first_chunk is not None:
            self._turn.on_first_chunk.set()
        if self._idx == 1 and self._turn.release_gate is not None:
            await self._turn.release_gate.wait()
        if self._turn.delay_per_chunk_sec > 0:
            await asyncio.sleep(self._turn.delay_per_chunk_sec)
        item = self._items[self._idx]
        self._idx += 1
        return item


class FakeAsyncOpenAI:
    """Drop-in replacement for AsyncOpenAI recording every API request payload."""

    def __init__(self, turns: list[ScriptedStreamTurn]) -> None:
        self._turns = list(turns)
        self.recorded_requests: list[dict[str, Any]] = []
        self.chat = SimpleNamespace(
            completions=SimpleNamespace(create=self._create)
        )

    async def _create(self, **kwargs):
        self.recorded_requests.append(
            {
                "model": kwargs.get("model"),
                "messages": list(kwargs.get("messages") or []),
                "tools": list(kwargs.get("tools") or []),
            }
        )
        if not self._turns:
            return _FakeAsyncStream(ScriptedStreamTurn(text_chunks=["Done."]))
        turn = self._turns.pop(0)
        return _FakeAsyncStream(turn)


class HarnessLLMService(OpenAICompatibleLLMService):
    """Concrete OpenAICompatibleLLMService wired to FakeAsyncOpenAI and real tools."""

    SERVICE_NAME = "HarnessOpenRouterLLMService"
    DEFAULT_MODEL = "deepseek/deepseek-v4.1-flash-1214"

    def __init__(self, fake_client: FakeAsyncOpenAI, tools: list[Any], event_queue: Queue) -> None:
        self.client = fake_client
        self._model_name = self.DEFAULT_MODEL
        self._api_key = "test-key"
        self.event_queue = event_queue
        self.chat_manager = SimpleNamespace(
            get_current_chat=lambda: 9001,
            add_assistant_message=lambda *_a, **_kw: None,
        )
        self.current_chat_id = 9001
        self._tts_service = None
        self._speaker_enabled = True
        self._is_telegram_request = False
        self._uploaded_image_path = None
        self._telegram_input_type = None
        self._external_surface = None
        self._external_request_id = None
        self._cancelled = False
        self._tools = list(tools)
        self._tools_dict = {t.name: t for t in tools}
        self._domain_tools_dict = {t.name: t for t in tools}
        self._messages = [
            {
                "role": "system",
                "content": "You are Hayley, Paul's everyday personal assistant.",
            }
        ]
        self._pushed_frames: list[Any] = []
        self._agent_name = "Hayley"
        self._processed_fast_actions: set[str] = set()
        self._generation_requested_at = 0.0
        self._interruption_cleanup_key = None
        self._response_generation = 1
        self._active_chat_stream_id = None
        self._chat_stream_terminal_emitted = False
        self._read_loop_stopped = None
        self._round_cap_notice = None
        self._telegram_fallback_text = None
        self._pending_domain_tool_hints = ""
        self._last_turn_clock_at = None
        self._system_prompt_refreshed_at = 9e18
        self._system_prompt_voice_policy_gen = -1
        self._use_tools = True
        self._background_chain = None
        self._active_bg_chain = None

    def _get_provider_name(self) -> str:
        return "openrouter"

    async def push_frame(self, frame, direction=None):
        self._pushed_frames.append(frame)

    def _refresh_system_prompt(self, *_args, **_kwargs):
        return None

    def _save_assistant_message(self, content: str, **_kwargs):
        return None


def make_real_routine_png(path: Path, lines: list[str] | None = None) -> Path:
    """Render an actual readable PNG image containing workout/daily routine text via PIL."""
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (640, 360), color=(250, 250, 250))
    draw = ImageDraw.Draw(img)
    rows = lines or [
        "DAILY ROUTINE",
        "06:00 | Morning Run | 30 min",
        "07:00 | Mobility & Stretch | 20 min",
        "08:00 | Deep Work Block | 120 min",
    ]
    y = 24
    for row in rows:
        draw.text((24, y), row, fill=(20, 20, 20))
        y += 40
    img.save(path, format="PNG")
    return path


def _build_loader_tools(
    *,
    event_queue: Queue,
    chat_manager: Any,
    loader_mode: str = "cold",
    tool_names: Optional[Sequence[str]] = None,
) -> list[Any]:
    """Instantiate real tools via the production tool loader without background threads."""
    tool_loader._tool_cache.clear()
    reset_tool_registry_for_tests()
    if loader_mode == "warm":
        with (
            patch("distr.core.agent.tool_retriever.build_index_async", lambda *_a, **_k: None),
            patch("distr.core.agent.tools.sidecar_tool_watch.prime_sidecar_tool_availability", lambda *_a, **_k: None),
        ):
            tool_loader.warm_tool_cache(chat_manager=chat_manager, event_queue=event_queue)
            tools = list(tool_loader.list_all_cached_tool_instances())
    else:
        tools = list(tool_loader.load_tools(chat_manager=chat_manager, event_queue=event_queue))

    if tool_names is not None:
        wanted = set(tool_names)
        tools = [t for t in tools if getattr(t, "name", None) in wanted]
    return tools


class RealPipelineTestEnv:
    """Hermetic context manager providing a real sandboxed $HOME + real tools + HarnessLLMService.

    Set use_real_loader=True (default) to instantiate tools through the
    production distr.core.agent.tools.loader (load_tools or warm_tool_cache)
    instead of a hand-picked list. Only external providers, network, and
    desktop I/O are mocked at the boundary.
    """

    def __init__(
        self,
        turns: list[ScriptedStreamTurn],
        *,
        is_telegram: bool = False,
        use_real_loader: bool = True,
        loader_mode: str = "cold",
        tool_names: Optional[Sequence[str]] = None,
    ) -> None:
        self._turns = turns
        self._is_telegram = is_telegram
        self._use_real_loader = use_real_loader
        self._loader_mode = loader_mode
        self._tool_names = tool_names
        self._tmp = tempfile.TemporaryDirectory(prefix="real_pipeline_100x_")
        self.home = Path(self._tmp.name)
        self.downloads = self.home / "Downloads"
        self.desktop = self.home / "Desktop"
        self.documents = self.home / "Documents"
        self.cache_dir = self.home / ".decisions" / "cache"
        for d in (self.downloads, self.desktop, self.documents, self.cache_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.event_queue: Queue = Queue()
        self.fake_client = FakeAsyncOpenAI(turns)
        self._stack = ExitStack()
        self.service: Optional[HarnessLLMService] = None

    def __enter__(self) -> "RealPipelineTestEnv":
        self._stack.enter_context(patch.dict(os.environ, {"HOME": str(self.home)}))
        self._stack.enter_context(
            patch.object(ig, "_IMAGE_CONTEXT_FILE", self.cache_dir / "last_image_context.json")
        )
        chat_mgr = SimpleNamespace(
            get_current_chat=lambda: 9001,
            add_assistant_message=lambda *_a, **_kw: None,
        )
        if self._use_real_loader:
            tools = _build_loader_tools(
                event_queue=self.event_queue,
                chat_manager=chat_mgr,
                loader_mode=self._loader_mode,
                tool_names=self._tool_names,
            )
        else:
            file_tool = FileOperationsTool(event_queue=self.event_queue)
            tg_file_tool = SendFileToTelegramTool(event_queue=self.event_queue)
            mobile_tool = MobileLifeTool()
            vision_tool = VisionAnalyzerTool()
            domain_tool = CallDomainTool()
            tools = [file_tool, tg_file_tool, mobile_tool, vision_tool, domain_tool]

        svc = HarnessLLMService(self.fake_client, tools, self.event_queue)
        svc.chat_manager = chat_mgr
        svc._is_telegram_request = self._is_telegram
        # Wire CallDomainTool and RequestToolTool using the real production callback wiring
        svc._wire_request_tool_callback()
        self.service = svc
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self._stack.close()
        self._tmp.cleanup()

    def drain_events(self) -> list[tuple[str, Any]]:
        out = []
        while not self.event_queue.empty():
            out.append(self.event_queue.get_nowait())
        return out
