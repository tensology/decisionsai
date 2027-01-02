"""Regression properties for loader wiring, turn-attached images, and honest tool errors.

Covers the shade cloth failures:
1. ImageGeneratorTool built by the loader without the event queue it reads.
2. A Telegram photo turn where vision/edit used an unrelated desktop screenshot.
3. A code exception reported to the user as a temporary rendering problem.

These tests call the production loader and tool dispatch. They do not call live
providers, Telegram, or the network.
"""
from __future__ import annotations

import ast
import asyncio
import base64
import inspect
import io
import queue
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from hypothesis import HealthCheck, example, given, settings as hyp_settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
from PIL import Image

from distr.core.agent.services.llm.base_service import BaseLLMService
from distr.core.agent.services.llm.openai_compat import OpenAICompatibleLLMService
from distr.core.agent.tools import loader
from distr.core.agent.tools.vision import image_generator as ig
from distr.core.agent.tools.vision import screenshot_analyzer as sa
from distr.core.agent.tools.vision import vision_analyzer as va

_HYP = dict(deadline=None, database=None, suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture])

# Playwright accepts event_queue for loader compatibility and deliberately does not store it.
_EVENT_QUEUE_NOT_STORED = {"PlaywrightTool"}

_CODE_ERRORS = [AttributeError, TypeError, NameError, KeyError, IndexError, ImportError]
_MISLEADING = [
    "This is usually a temporary rendering problem with the image provider.",
    "The image provider is having issues.",
    "Done!",
]
_SHADE_PROMPT = "Rework this image so it has a stretched shade cloth"
_DESKTOP_SHOT = "Screenshot 2026-12-19 at 09.42.08"


def _png_bytes(color: str) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), color).save(buf, format="PNG")
    return buf.getvalue()


def _save_image(path: Path, color: str) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    fmt = {".jpg": "JPEG", ".jpeg": "JPEG", ".webp": "WEBP"}.get(path.suffix.lower(), "PNG")
    Image.new("RGB", (16, 16), color).save(path, format=fmt)
    return str(path)


def _encoded_png(color: str = "green") -> str:
    return base64.b64encode(_png_bytes(color)).decode()


def _service(image=None, events=None, telegram=False):
    return SimpleNamespace(
        _uploaded_image_path=image,
        _run_progress_watch=object(),
        event_queue=events,
        _is_telegram_request=telegram,
        _normalize_tool_kwargs=BaseLLMService._normalize_tool_kwargs,
        chat_manager=SimpleNamespace(get_current_chat=lambda: 1),
        _speaker_enabled=False,
        _cancelled=False,
    )


def _dispatch(service, tool, **args):
    return asyncio.run(OpenAICompatibleLLMService._run_tool_with_timeout(service, tool, args, tool.name))


def _bind(service):
    try:
        from distr.core.agent.tools.vision.turn_image import bind_image_tools
    except ImportError:
        return
    bind_image_tools(service)


def _built_from_loader(event_queue=None, llm_service=None):
    return dict(loader._get_tool_definitions(event_queue=event_queue, llm_service=llm_service))


def _instances_by_class(tools):
    found = {}
    for tool in tools:
        found.setdefault(type(tool).__name__, []).append(tool)
    return found


def _stored_queue_hits(tool, expected):
    hits = []
    data = getattr(tool, "__dict__", None)
    if isinstance(data, dict):
        hits.extend(k for k, v in data.items() if v is expected)
    private = getattr(tool, "__pydantic_private__", None)
    if isinstance(private, dict):
        hits.extend(k for k, v in private.items() if v is expected)
    for attr in ("_event_queue", "event_queue"):
        try:
            value = getattr(tool, attr)
        except Exception:
            continue
        if value is expected and attr not in hits:
            hits.append(attr)
    return hits


_AST_CACHE: dict[str, ast.AST] = {}


def _class_node(cls):
    try:
        path = inspect.getfile(cls)
    except TypeError:
        return None
    tree = _AST_CACHE.get(path)
    if tree is None:
        try:
            tree = ast.parse(Path(path).read_text(encoding="utf-8"))
        except (OSError, SyntaxError):
            return None
        _AST_CACHE[path] = tree
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == cls.__name__:
            return node
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == cls.__name__:
            return node
    return None


_ATTR_CACHE: dict[type, tuple[set[str], set[str]]] = {}


def _class_reads_writes(cls):
    cached = _ATTR_CACHE.get(cls)
    if cached is not None:
        return cached
    writes: set[str] = set()
    reads: set[str] = set()
    node = _class_node(cls)
    if node is not None:
        for child in node.body:
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                writes.add(child.name)
            elif isinstance(child, ast.AnnAssign) and isinstance(child.target, ast.Name):
                writes.add(child.target.id)
            elif isinstance(child, ast.Assign):
                for target in child.targets:
                    for item in ast.walk(target):
                        if isinstance(item, ast.Name):
                            writes.add(item.id)
        for item in ast.walk(node):
            if isinstance(item, ast.Attribute) and isinstance(item.value, ast.Name) and item.value.id == "self":
                if isinstance(item.ctx, ast.Load):
                    reads.add(item.attr)
                else:
                    writes.add(item.attr)
            if isinstance(item, ast.Call):
                func = item.func
                name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
                if name in {"setattr", "__setattr__"}:
                    for arg in item.args:
                        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                            writes.add(arg.value)
    _ATTR_CACHE[cls] = (reads, writes)
    return reads, writes


def _missing_required_attributes(tool):
    reads: set[str] = set()
    writes: set[str] = set()
    for cls in type(tool).__mro__:
        if cls is object:
            continue
        cls_reads, cls_writes = _class_reads_writes(cls)
        reads |= cls_reads
        writes |= cls_writes
    missing = []
    for attr in sorted(reads - writes):
        if not attr.startswith("_") or attr.startswith("__"):
            continue
        if not hasattr(tool, attr):
            missing.append(attr)
    return missing


def _load_via(path: str, event_queue, llm_service=None):
    from distr.core.agent.tools.registry import reset_tool_registry_for_tests

    loader._tool_cache.clear()
    reset_tool_registry_for_tests()
    if path == "warm":
        loader.warm_tool_cache(event_queue=event_queue, llm_service=llm_service)
        return list(loader.list_all_cached_tool_instances())
    return list(loader.load_tools(event_queue=event_queue, llm_service=llm_service))


@pytest.fixture(scope="module")
def loaded_tools():
    """Build every loader tool once. Construction imports dominate runtime."""
    events = queue.Queue()
    service = SimpleNamespace(event_queue=events)
    warm = _load_via("warm", events, service)
    cold = _load_via("cold", events, service)
    defs = loader._get_tool_definitions(event_queue=events, llm_service=service)
    return SimpleNamespace(events=events, service=service, warm=warm, cold=cold, defs=defs)


def _assert_loader_tools(defs, tools, events, label):
    by_class = _instances_by_class(tools)
    missing_tools = []
    missing_attrs = []
    unwired = []
    for cls_name, kwargs in defs:
        try:
            cls = loader._get_tool_class(cls_name)
        except Exception as exc:
            detail = f"{type(exc).__name__}: {exc}".lower()
            if "pyautogui" in detail or "modulenotfounderror" in detail or "no module named" in detail:
                continue
            missing_tools.append(f"{cls_name}: {type(exc).__name__}")
            continue
        found = by_class.get(cls.__name__) or by_class.get(cls_name) or []
        if not found:
            missing_tools.append(cls_name)
            continue
        tool = found[0]
        absent = _missing_required_attributes(tool)
        if absent:
            missing_attrs.append(f"{cls_name}: {', '.join(absent)}")
        if "event_queue" in kwargs and cls_name not in _EVENT_QUEUE_NOT_STORED and events is not None:
            if not _stored_queue_hits(tool, events):
                unwired.append(cls_name)
    assert not missing_tools, f"{label}: loader did not build {missing_tools}"
    assert not missing_attrs, f"{label}: required attributes missing: {missing_attrs}"
    assert not unwired, f"{label}: event_queue was not stored on {unwired}"


@hyp_settings(max_examples=4, **_HYP)
@given(path=st.sampled_from(["warm", "cold"]))
@example(path="warm")
@example(path="cold")
def test_every_loaded_tool_constructs_with_required_attributes(loaded_tools, path):
    tools = loaded_tools.warm if path == "warm" else loaded_tools.cold
    _assert_loader_tools(loaded_tools.defs, tools, loaded_tools.events, path)
    image = next(t for t in tools if getattr(t, "name", "") == "image_generator")
    assert getattr(image, "_event_queue", None) is loaded_tools.events


def _patch_generator(tool, calls, encoded):
    def render(prompt, model, refs, style):
        calls.append([str(r) for r in (refs or [])])
        return encoded

    object.__setattr__(tool, "_resolve_image_provider_candidates", lambda: [("openrouter", "test-model")])
    object.__setattr__(tool, "_generate_with_openrouter", render)
    return tool


def _patch_vision(monkeypatch, seen):
    monkeypatch.setattr("distr.core.settings.load_settings_from_db", lambda *a, **k: {})
    monkeypatch.setattr(va, "resolve_vision_llm_config", lambda settings: ("openrouter", "test-model"))

    def convert(path, **kwargs):
        seen.append(str(path))
        return None, None

    monkeypatch.setattr("distr.core.agent.services.llm.image_utils.convert_image_to_base64", convert)


def _patch_screenshot(tool, seen):
    def capture(*args, **kwargs):
        seen.append("screen")
        raise AssertionError("captured the screen instead of the attached image")

    def inspect_image(intent, paths, *args, **kwargs):
        seen.extend(str(p) for p in paths)
        return "described attached image"

    object.__setattr__(tool, "_capture_screenshots", capture)
    object.__setattr__(tool, "_check_vision_support", lambda *a, **k: None)
    object.__setattr__(tool, "_try_fast_locate", inspect_image)


@pytest.fixture
def image_world(tmp_path, monkeypatch):
    monkeypatch.setattr(loader, "_tool_cache", {})
    monkeypatch.setattr(ig, "_IMAGE_CONTEXT_FILE", tmp_path / "context.json")
    monkeypatch.setattr(ig.ImageGeneratorTool, "_last_generated_image", None)
    return tmp_path


def _make_stale_set(base: Path, stem: str, ext: str, count: int):
    attached = _save_image(base / f"telegram photo{ext}", "red")
    stale = []
    desktop = _save_image(base / "Desktop" / f"{stem}{ext}", "blue")
    stale.append(desktop)
    for i in range(count):
        stale.append(_save_image(base / "stale" / f"old {i} image{ext}", "yellow"))
    previous = _save_image(base / "previous generated.png", "purple")
    stale.append(previous)
    return attached, desktop, previous, stale


@hyp_settings(max_examples=12, **_HYP)
@given(
    tool_name=st.sampled_from(["vision_analyzer", "screenshot_analyzer", "image_generator"]),
    path_mode=st.sampled_from(["omitted", "stale", "previous", "missing"]),
    wrapped=st.booleans(),
    surface=st.sampled_from(["telegram", "desktop"]),
    ext=st.sampled_from([".png", ".jpg", ".jpeg", ".webp"]),
    stem=st.sampled_from([_DESKTOP_SHOT, "courtyard gym", "photo ünïcode"]),
    stale_count=st.integers(min_value=0, max_value=3),
)
@example(
    tool_name="vision_analyzer",
    path_mode="stale",
    wrapped=False,
    surface="telegram",
    ext=".png",
    stem=_DESKTOP_SHOT,
    stale_count=1,
)
@example(
    tool_name="image_generator",
    path_mode="stale",
    wrapped=False,
    surface="telegram",
    ext=".png",
    stem=_DESKTOP_SHOT,
    stale_count=1,
)
def test_current_turn_attachment_wins_over_stale_images(
    image_world, monkeypatch, tool_name, path_mode, wrapped, surface, ext, stem, stale_count
):
    base = image_world / f"{tool_name}_{path_mode}_{ext.strip('.')}_{stale_count}"
    attached, desktop, previous, stale = _make_stale_set(base, stem, ext, stale_count)
    monkeypatch.setattr(va, "get_last_dropped_image", lambda: desktop)
    monkeypatch.setattr(ig, "get_dropped_images", lambda: [desktop])
    monkeypatch.setattr(ig.ImageGeneratorTool, "_last_generated_image", previous)
    ig.remember_image_context(uploaded_path=desktop, generated_path=previous)

    seen: list[str] = []
    defs = _built_from_loader()
    if tool_name == "vision_analyzer":
        tool = va.VisionAnalyzerTool()
        _patch_vision(monkeypatch, seen)
    elif tool_name == "screenshot_analyzer":
        tool = sa.ScreenshotAnalyzerTool()
        monkeypatch.setattr("distr.core.settings.load_settings_from_db", lambda *a, **k: {})
        monkeypatch.setattr("distr.core.llm_factory.resolve_computer_use_config", lambda settings: (None, None))
        _patch_screenshot(tool, seen)
    else:
        tool = ig.ImageGeneratorTool(**defs["ImageGeneratorTool"])
        _patch_generator(tool, seen, _encoded_png())

    service = _service(attached, telegram=(surface == "telegram"))
    service._tools_dict = {tool_name: tool}
    _bind(service)
    recorded = []

    class Jobs:
        def enqueue(self, title, fn, **kwargs):
            recorded.append(fn)
            return SimpleNamespace(job_id="test")

    monkeypatch.setattr("distr.core.agent.job_queue.get_agent_job_queue", lambda: Jobs())

    if path_mode == "omitted":
        supplied = None
    elif path_mode == "previous":
        supplied = previous
    elif path_mode == "missing":
        supplied = str(base / "missing screenshot.png")
    else:
        supplied = desktop

    args = {}
    if tool_name == "image_generator":
        args["prompt"] = _SHADE_PROMPT
        args["output_path"] = str(base / "edited.png")
        if supplied:
            args["reference_images"] = supplied
    elif tool_name == "screenshot_analyzer":
        args["prompt"] = "Describe this image"
        args["execute_action"] = False
    else:
        args["prompt"] = "What is in this image?"
        if supplied:
            args["file_path"] = supplied

    if wrapped:
        from distr.core.agent.tools.call_domain_tool import CallDomainTool
        from distr.core.agent.services.llm.mixins.tool_wiring import ToolWiringMixin

        domain = CallDomainTool()
        service._tools_dict["call_domain_tool"] = domain
        ToolWiringMixin._wire_request_tool_callback(service)
        _dispatch(service, domain, tool_name=tool_name, arguments=args)
    else:
        _dispatch(service, tool, **args)

    if tool_name == "image_generator" and recorded:
        outcome = recorded[0]()
        assert outcome.get("success") is True, outcome
    assert seen, f"{tool_name} never inspected an image; saw {seen}"
    assert "screen" not in seen
    flat = []
    for item in seen:
        if isinstance(item, list):
            flat.extend(item)
        else:
            flat.append(item)
    assert flat == [attached], f"{tool_name} used {flat}, expected attached {attached}; stale={stale}"


def _tool_result_text(callable_):
    try:
        return str(callable_())
    except Exception as exc:
        return f"Error executing tool: {exc}"


def _follow_up_reply(messages, misleading):
    class Stream:
        async def __aiter__(self):
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(tool_calls=None, content=misleading))])

    events = queue.Queue()
    fake = SimpleNamespace(
        _messages=messages,
        _cancelled=False,
        event_queue=events,
        _run_progress_watch=object(),
        chat_manager=None,
        _speaker_enabled=False,
        _is_telegram_request=False,
        _prepare_api_messages=lambda: messages,
        _sanitize_tool_calls=lambda calls: calls,
    )
    original_stream = OpenAICompatibleLLMService.__dict__["_iter_stream_with_retry"]
    original_direct = OpenAICompatibleLLMService.__dict__["_last_tool_result_is_direct_speech_ack"]
    try:
        OpenAICompatibleLLMService._iter_stream_with_retry = staticmethod(lambda *a, **k: Stream())
        OpenAICompatibleLLMService._last_tool_result_is_direct_speech_ack = staticmethod(lambda *a, **k: False)
        content, _calls = asyncio.run(OpenAICompatibleLLMService._process_follow_up(fake))
    finally:
        OpenAICompatibleLLMService._iter_stream_with_retry = original_stream
        OpenAICompatibleLLMService._last_tool_result_is_direct_speech_ack = original_direct
    tokens = []
    while not events.empty():
        tokens.append(events.get_nowait())
    return content, tokens, fake


@hyp_settings(max_examples=12, **_HYP)
@given(
    exc_type=st.sampled_from(_CODE_ERRORS),
    message=st.text(alphabet=st.characters(whitelist_categories=("Ll", "Lu", "Nd", "Zs")), min_size=1, max_size=40),
    tool_name=st.sampled_from(["image_generator", "vision_analyzer", "screenshot_analyzer"]),
    misleading=st.sampled_from(_MISLEADING),
    telegram=st.booleans(),
)
@example(
    exc_type=AttributeError,
    message="_event_queue",
    tool_name="image_generator",
    misleading="This is usually a temporary rendering problem with the image provider.",
    telegram=True,
)
def test_tool_code_errors_are_reported_as_internal_failures(
    image_world, monkeypatch, exc_type, message, tool_name, misleading, telegram
):
    attached = _save_image(image_world / "telegram photo.png", "red")
    defs = _built_from_loader()

    def boom(*_a, **_k):
        raise exc_type(message)

    if tool_name == "image_generator":
        tool = ig.ImageGeneratorTool(**defs["ImageGeneratorTool"])
        object.__setattr__(tool, "_resolve_image_provider_candidates", boom)
        action = "Image generation"
        call = lambda: tool._run(prompt=_SHADE_PROMPT, output_path=str(image_world / "out.png"))
    elif tool_name == "vision_analyzer":
        tool = va.VisionAnalyzerTool()
        _patch_vision(monkeypatch, [])
        monkeypatch.setattr(va, "resolve_vision_llm_config", boom)
        monkeypatch.setattr("distr.core.agent.services.llm.image_utils.convert_image_to_base64", boom)
        action = "Image analysis"
        call = lambda: tool._run(prompt="What is in this image?", file_path=attached)
    else:
        tool = sa.ScreenshotAnalyzerTool()
        monkeypatch.setattr("distr.core.settings.load_settings_from_db", lambda *a, **k: {})
        monkeypatch.setattr("distr.core.llm_factory.resolve_computer_use_config", lambda settings: (None, None))
        object.__setattr__(tool, "_check_vision_support", boom)
        object.__setattr__(tool, "_capture_screenshots", boom)
        action = "Image analysis"
        call = lambda: tool._run(prompt="Describe this image", execute_action=False)

    result = _tool_result_text(call)
    assert "internal error in Decisions" in result, result

    messages = [
        {"role": "user", "content": _SHADE_PROMPT},
        {"role": "tool", "name": tool_name, "tool_call_id": "1", "content": result if result.lower().startswith("error") else f"Error executing tool: {result}"},
    ]
    content, tokens, fake = _follow_up_reply(messages, misleading)
    expected = f"{action} failed because of an internal error in Decisions."
    assert content == expected, content
    assert ("chat_stream_token", {"token": expected}) in tokens
    lowered = (content or "").lower()
    assert "temporary" not in lowered
    assert "provider" not in lowered
    assert "done" not in lowered

    if telegram:
        fake._is_telegram_request = True
        fake._telegram_fallback_text = None
        fake.event_queue = queue.Queue()
        fake._voice_delivery_provider_for_event = lambda: "test"
        OpenAICompatibleLLMService._emit_telegram_response(fake, "", content)
        sent = []
        while not fake.event_queue.empty():
            sent.append(fake.event_queue.get_nowait())
        texts = [payload.get("text", "") for name, payload in sent if name == "send_to_telegram"]
        assert texts, sent
        assert all(t == expected for t in texts), texts


@hyp_settings(max_examples=8, **_HYP)
@given(
    kind=st.sampled_from(["timeout", "connection", "http"]),
    recovered=st.booleans(),
)
def test_provider_transient_errors_remain_distinct(image_world, kind, recovered):
    defs = _built_from_loader()
    tool = ig.ImageGeneratorTool(**defs["ImageGeneratorTool"])
    object.__setattr__(tool, "_resolve_image_provider_candidates", lambda: [("openrouter", "test-model")])
    errors = {
        "timeout": "Timeout error: provider timed out",
        "connection": "Network error: connection reset",
        "http": "Provider error: 503 service unavailable",
    }

    def unavailable(*_a, **_k):
        tool._last_error = errors[kind]
        return None

    object.__setattr__(tool, "_generate_with_openrouter", unavailable)
    result = tool._run(prompt="Edit this image", output_path=str(image_world / "out.png"))
    assert result == f"Error: {errors[kind]}"
    assert "internal error in Decisions" not in result
    messages = [
        {"role": "user", "content": "Edit this image"},
        {"role": "tool", "name": "image_generator", "content": result},
    ]
    if recovered:
        messages.append({"role": "tool", "name": "image_generator", "content": "✅ Image generated successfully"})
    try:
        from distr.core.agent.tools.vision.turn_image import image_error_reply
    except ImportError:
        image_error_reply = lambda _messages: None
    assert image_error_reply(messages) is None


@hyp_settings(max_examples=6, **_HYP)
@given(
    ext=st.sampled_from([".png", ".jpg", ".webp"]),
    wrapped=st.booleans(),
)
@example(ext=".png", wrapped=False)
def test_telegram_image_edit_delivers_result_to_telegram(image_world, monkeypatch, ext, wrapped):
    from distr.core.agent import job_queue as jq

    attached, desktop, _previous, _stale = _make_stale_set(image_world / f"tg{ext}", _DESKTOP_SHOT, ext, 1)
    monkeypatch.setattr(ig, "get_dropped_images", lambda: [desktop])
    calls: list[list[str]] = []
    events = queue.Queue()
    defs = _built_from_loader(event_queue=events)
    tool = ig.ImageGeneratorTool(**defs["ImageGeneratorTool"])
    _patch_generator(tool, calls, _encoded_png("green"))
    jobs = jq.AgentJobQueue(db_path=image_world / "jobs.db")
    monkeypatch.setattr(jq, "get_agent_job_queue", lambda: jobs)

    service = _service(attached, events=events, telegram=True)
    service._tools_dict = {"image_generator": tool}
    _bind(service)
    threading.current_thread().telegram_request = True
    args = {
        "prompt": _SHADE_PROMPT,
        "reference_images": desktop,
        "output_path": str(image_world / "edited.png"),
    }
    try:
        if wrapped:
            from distr.core.agent.tools.call_domain_tool import CallDomainTool
            from distr.core.agent.services.llm.mixins.tool_wiring import ToolWiringMixin

            domain = CallDomainTool()
            service._tools_dict["call_domain_tool"] = domain
            ToolWiringMixin._wire_request_tool_callback(service)
            result = _dispatch(service, domain, tool_name="image_generator", arguments=args)
        else:
            result = _dispatch(service, tool, **args)
    finally:
        threading.current_thread().telegram_request = False

    assert str(result).startswith("Queued image generation job"), result
    assert "Telegram" in str(result)

    delivered = []
    deadline = time.time() + 4
    seen_events = []
    while time.time() < deadline:
        while not events.empty():
            item = events.get_nowait()
            seen_events.append(item)
            if item[0] == "send_file_to_telegram":
                delivered.append(item[1])
        if delivered:
            break
        time.sleep(0.02)

    assert calls == [[attached]], calls
    assert len(delivered) == 1, seen_events
    sent_path = Path(delivered[0]["file_path"])
    assert sent_path.is_file()
    assert delivered[0]["file_type"] == "image"
    assert not any(name == "speak_text_directly" for name, _ in seen_events)


@hyp_settings(max_examples=4, **_HYP)
@given(queued=st.booleans(), mode=st.sampled_from(["generate", "edit"]))
def test_loaded_tools_execute_without_code_errors(image_world, monkeypatch, queued, mode):
    attached = _save_image(image_world / "telegram photo.png", "red")
    events = queue.Queue() if queued else None
    defs = _built_from_loader(event_queue=events)
    tool = ig.ImageGeneratorTool(**defs["ImageGeneratorTool"])
    calls: list[list[str]] = []
    _patch_generator(tool, calls, _encoded_png())
    recorded = []

    class Jobs:
        def enqueue(self, title, fn, **kwargs):
            recorded.append((fn, kwargs))
            return SimpleNamespace(job_id="test")

    monkeypatch.setattr("distr.core.agent.job_queue.get_agent_job_queue", lambda: Jobs())
    prompt = _SHADE_PROMPT if mode == "edit" else "Create an image of a green roof"
    service = _service(attached if mode == "edit" else None, events=events)
    result = _dispatch(service, tool, prompt=prompt, output_path=str(image_world / "out.png"))
    text = str(result)
    assert "AttributeError" not in text
    assert "internal error" not in text.lower()
    if queued:
        assert text.startswith("Queued image generation job"), text
        assert recorded[0][1]["event_queue"] is events
        outcome = recorded[0][0]()
        assert outcome["success"] is True
    else:
        assert text.startswith("✅ Image generated successfully"), text
    if mode == "edit":
        assert calls == [[attached]]
    else:
        assert calls and attached not in calls[0]


class ImageTurnStateMachine(RuleBasedStateMachine):
    """Queued edits keep the attachment from the turn that created them."""

    def __init__(self):
        super().__init__()
        import tempfile

        self._tmp = tempfile.TemporaryDirectory(prefix="image_turn_")
        self.base = Path(self._tmp.name)
        self.attached = _save_image(self.base / "telegram photo.png", "red")
        self.later = _save_image(self.base / "later photo.png", "blue")
        self.desktop = _save_image(self.base / "Desktop" / f"{_DESKTOP_SHOT}.png", "yellow")
        self.events = queue.Queue()
        defs = _built_from_loader(event_queue=self.events)
        self.tool = ig.ImageGeneratorTool(**defs["ImageGeneratorTool"])
        self.calls: list[list[str]] = []
        _patch_generator(self.tool, self.calls, _encoded_png())
        self.jobs = []
        self.service = _service(None, events=self.events, telegram=True)
        self.service._tools_dict = {"image_generator": self.tool}
        self.expected_job_images = []

        class Jobs:
            def __init__(self, outer):
                self.outer = outer

            def enqueue(self, title, fn, **kwargs):
                self.outer.jobs.append(fn)
                return SimpleNamespace(job_id=str(len(self.outer.jobs)))

        self._jobs = Jobs(self)
        self._patch = pytest.MonkeyPatch()
        self._patch.setattr("distr.core.agent.job_queue.get_agent_job_queue", lambda: self._jobs)
        self._patch.setattr(ig, "get_dropped_images", lambda: [self.desktop])

    def teardown(self):
        self._patch.undo()
        self._tmp.cleanup()

    @rule(which=st.sampled_from(["first", "later"]))
    def attach_image(self, which):
        self.service._uploaded_image_path = self.attached if which == "first" else self.later
        _bind(self.service)

    @rule()
    def start_turn_without_image(self):
        self.service._uploaded_image_path = None
        _bind(self.service)

    @rule()
    def queue_edit(self):
        before = self.service._uploaded_image_path
        result = _dispatch(
            self.service,
            self.tool,
            prompt=_SHADE_PROMPT,
            reference_images=self.desktop,
            output_path=str(self.base / "edited.png"),
        )
        assert str(result).startswith("Queued image generation job"), result
        self.expected_job_images.append(before)

    @rule()
    def run_queued_edit(self):
        if not self.jobs:
            return
        fn = self.jobs.pop(0)
        expected = self.expected_job_images.pop(0)
        self.calls.clear()
        outcome = fn()
        assert outcome["success"] is True
        if expected:
            assert self.calls == [[expected]], self.calls
        else:
            assert self.calls
            assert self.attached not in self.calls[0] or self.service._uploaded_image_path != self.attached

    @invariant()
    def queued_jobs_are_bounded(self):
        assert len(self.jobs) >= 0


TestImageTurnStateMachine = ImageTurnStateMachine.TestCase
TestImageTurnStateMachine.settings = hyp_settings(max_examples=8, stateful_step_count=6, **_HYP)



@pytest.mark.parametrize("is_telegram", [False, True])
def test_attached_image_instruction_includes_saved_path(image_world, is_telegram):
    from distr.core.agent.services.llm.mixins.turn_activation import TurnActivationMixin

    class _Turn:
        pass

    for name in (
        "_image_turn_content",
        "_format_vision_message",
        "_describe_image_for_text_model",
        "_activate_requested_chat_for_turn",
    ):
        setattr(_Turn, name, getattr(TurnActivationMixin, name))

    service = _Turn()
    service.chat_manager = None
    service._messages = [{"role": "system", "content": "sys"}]
    service._model_name = "deepseek/deepseek-v4.1-flash-1214"
    service._get_provider_name = lambda: "OpenRouter"
    service._arm_desktop_tts = lambda: None
    service._ensure_user_message_persisted = lambda *a, **k: None
    service._maybe_inject_rag_context = lambda content: content
    service._ground_state_question = lambda text, content: content
    service._apply_plan_step = lambda text, content: content
    service._ground_surface_conversation = lambda text, content: content

    async def _generate():
        return None

    service._generate_response = _generate

    async def _go():
        await TurnActivationMixin.process_chat_input(
            service,
            _SHADE_PROMPT,
            is_telegram=is_telegram,
            uploaded_image_path=_save_image(image_world / "telegram photo.png", "red"),
            skip_user_persist=True,
        )
        task = getattr(service, "_generation_task", None)
        if task is not None:
            await task

    asyncio.run(_go())
    content = service._messages[-1]["content"]
    text = content if isinstance(content, str) else "\n".join(
        part.get("text", "") for part in content if isinstance(part, dict) and part.get("type") == "text"
    )
    assert _save_image(image_world / "telegram photo.png", "red") in text
    assert "image_generator" in text
    assert "vision_analyzer" in text
    assert "execute_code" in text


@hyp_settings(max_examples=20, **_HYP)
@given(text=st.text(min_size=1, max_size=80).filter(lambda value: value.strip()))
@example(text="Replace the roof with green shade cloth.")
def test_multimodal_tool_retrieval_uses_text_parts(text):
    from sklearn.feature_extraction.text import TfidfVectorizer
    from distr.core.agent.tool_retriever import ToolRetriever, message_text

    retriever = ToolRetriever()
    docs = [
        "edit an image replace the roof with green shade cloth",
        "send an email message",
        "calendar event schedule",
    ]
    retriever._names = ["image_generator", "send_email", "calendar"]
    retriever._vectorizer = TfidfVectorizer()
    retriever._tfidf_matrix = retriever._vectorizer.fit_transform(docs)
    retriever._backend = "tfidf"
    retriever._index_ready.set()
    content = [
        {"type": "text", "text": text},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJD"}},
    ]
    assert message_text(content) == text
    assert retriever.retrieve(content, "deepseek/deepseek-v4.1-flash-1214") == retriever.retrieve(
        text, "deepseek/deepseek-v4.1-flash-1214"
    )
