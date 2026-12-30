import asyncio
import base64
import io
import queue
import tempfile
from types import SimpleNamespace

import pytest

from distr.core.agent.services.llm.base_service import BaseLLMService
from distr.core.agent.services.llm.openai_compat import OpenAICompatibleLLMService
from distr.core.agent.tools import loader
from distr.core.agent.tools.vision import image_generator as ig
from distr.core.agent.tools.vision import screenshot_analyzer as sa
from distr.core.agent.tools.vision import vision_analyzer as va
from distr.core.agent.tools.vision.turn_image import ImageToolCodeError, bind_image_tools, image_error_reply


@pytest.fixture
def images(tmp_path, monkeypatch):
    from PIL import Image

    paths = {}
    for name in ("telegram", "desktop", "previous"):
        path = tmp_path / f"{name}.png"
        Image.new("RGB", (16, 16), "green").save(path)
        paths[name] = str(path)

    monkeypatch.setattr(loader, "_tool_cache", {})
    monkeypatch.setattr(ig, "_IMAGE_CONTEXT_FILE", tmp_path / "context.json")
    monkeypatch.setattr(ig.ImageGeneratorTool, "_last_generated_image", paths["previous"])
    ig.remember_image_context(generated_path=paths["previous"])
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(va, "get_last_dropped_image", lambda: paths["desktop"])
    monkeypatch.setattr(ig, "get_dropped_images", lambda: [paths["desktop"]])
    return paths


@pytest.fixture
def generator(images, tmp_path, monkeypatch):
    calls = []
    output = io.BytesIO()
    from PIL import Image
    Image.new("RGB", (16, 16), "blue").save(output, format="PNG")
    encoded = base64.b64encode(output.getvalue()).decode()

    def build(event_queue=None):
        definitions = dict(loader._get_tool_definitions(event_queue=event_queue))
        tool = ig.ImageGeneratorTool(**definitions["ImageGeneratorTool"])

        def render(prompt, model, refs, style):
            calls.append(list(refs or []))
            return encoded

        object.__setattr__(tool, "_resolve_image_provider_candidates", lambda: [("openrouter", "test-model")])
        object.__setattr__(tool, "_generate_with_openrouter", render)
        return tool

    return SimpleNamespace(build=build, calls=calls, output=str(tmp_path / "edited.png"))


@pytest.fixture
def vision(images, monkeypatch):
    seen = []
    monkeypatch.setattr("distr.core.settings.load_settings_from_db", lambda *a, **k: {})
    monkeypatch.setattr(va, "resolve_vision_llm_config", lambda settings: ("openrouter", "test-model"))

    def convert(path, **kwargs):
        seen.append(path)
        return None, None

    monkeypatch.setattr("distr.core.agent.services.llm.image_utils.convert_image_to_base64", convert)
    return SimpleNamespace(tool=va.VisionAnalyzerTool(), seen=seen)


@pytest.fixture
def jobs(monkeypatch):
    queued = []

    class Jobs:
        def enqueue(self, title, fn, **kwargs):
            queued.append((fn, kwargs))
            return SimpleNamespace(job_id="test")

    monkeypatch.setattr("distr.core.agent.job_queue.get_agent_job_queue", lambda: Jobs())
    return queued


def service_for(image=None, events=None):
    return SimpleNamespace(
        _uploaded_image_path=image,
        _run_progress_watch=object(),
        event_queue=events,
        _normalize_tool_kwargs=BaseLLMService._normalize_tool_kwargs,
    )


def dispatch(service, tool, **args):
    return asyncio.run(OpenAICompatibleLLMService._run_tool_with_timeout(service, tool, args, tool.name))


def test_loader_wires_image_generator_event_queue(generator, jobs, images):
    events = queue.Queue()
    tool = generator.build(events)
    assert tool._event_queue is events
    result = tool._run(prompt="Replace the roof with shade cloth", output_path=generator.output)
    assert result.startswith("Queued image generation job")
    assert jobs[0][1]["event_queue"] is events
    assert jobs[0][0]()["success"] is True


def test_generator_uses_llm_service_event_queue():
    events = queue.Queue()
    tool = ig.ImageGeneratorTool(llm_service=SimpleNamespace(event_queue=events))
    assert tool._event_queue is events


@pytest.mark.parametrize("remove_attribute", [False, True])
def test_generator_without_event_queue_runs_synchronously(generator, remove_attribute):
    tool = generator.build()
    assert tool._event_queue is None
    if remove_attribute:
        tool.__dict__.pop("_event_queue", None)
    result = tool._run(prompt="Edit this image", output_path=generator.output)
    assert result.startswith("✅ Image generated successfully")


@pytest.mark.parametrize("explicit", [True, False])
def test_vision_prefers_current_turn_attachment(images, vision, explicit):
    args = {"file_path": images["desktop"]} if explicit else {}
    dispatch(service_for(images["telegram"]), vision.tool, prompt="What is in this image?", **args)
    assert vision.seen == [images["telegram"]]


def test_vision_without_attachment_keeps_existing_selection(images, vision):
    dispatch(service_for(), vision.tool, file_path=images["previous"])
    dispatch(service_for(), vision.tool)
    vision_bound = va.VisionAnalyzerTool(llm_service=SimpleNamespace(_uploaded_image_path=images["telegram"]))
    vision_bound._run(file_path=str(images["desktop"]) + ".missing.png")
    assert vision.seen == [images["previous"], images["desktop"], images["telegram"]]


@pytest.mark.parametrize("mode", ["explicit", "fallback", "plain"])
def test_edit_prefers_current_turn_attachment(images, generator, mode):
    tool = generator.build()
    args = {"prompt": "Replace the roof with shade cloth", "output_path": generator.output}
    if mode == "explicit":
        args["reference_images"] = images["desktop"]
    elif mode == "fallback":
        args["prompt"] = "Edit this image to replace the roof"
    dispatch(service_for(images["telegram"]), tool, **args)
    assert generator.calls == [[images["telegram"]]]


def test_edit_without_attachment_keeps_previous_image(images, generator):
    tool = generator.build()
    service = service_for(images["telegram"])
    dispatch(service, tool, prompt="Edit this image", output_path=generator.output)
    service._uploaded_image_path = None
    ig.ImageGeneratorTool._last_generated_image = images["previous"]
    dispatch(service, tool, prompt="Edit this image", output_path=generator.output)
    dispatch(service, tool, prompt="Edit this image", reference_images=images["desktop"], output_path=generator.output)
    assert generator.calls[0] == [images["telegram"]]
    assert generator.calls[1][0] == images["previous"]
    assert generator.calls[2] == [images["desktop"]]


def test_queued_edit_keeps_attachment_after_turn_ends(images, generator, jobs):
    tool = generator.build(queue.Queue())
    service = service_for(images["telegram"])
    result = dispatch(service, tool, prompt="Replace the roof with shade cloth", output_path=generator.output)
    assert result.startswith("Queued image generation job")
    service._uploaded_image_path = None
    assert jobs[0][0]()["success"] is True
    assert generator.calls == [[images["telegram"]]]


def test_cached_tools_bind_to_current_service(images, vision, generator, monkeypatch):
    tool = generator.build()
    events = queue.Queue()
    service = SimpleNamespace(
        _uploaded_image_path=images["telegram"],
        event_queue=events,
        _tools_dict={"vision_analyzer": vision.tool, "image_generator": tool},
    )
    bind_image_tools(service)
    vision.tool._run(file_path=images["desktop"])
    assert vision.seen == [images["telegram"]]


def test_screenshot_analysis_uses_attachment(images, monkeypatch):
    tool = sa.ScreenshotAnalyzerTool()
    captured = []

    class StopAnalysis(Exception):
        pass

    def capture(*args, **kwargs):
        captured.append("screen")
        raise AssertionError("should not capture the screen")

    def inspect_image(intent, paths, *args, **kwargs):
        captured.extend(paths)
        raise StopAnalysis()

    monkeypatch.setattr("distr.core.settings.load_settings_from_db", lambda *a, **k: {})
    object.__setattr__(tool, "_capture_screenshots", capture)
    object.__setattr__(tool, "_check_vision_support", lambda *a, **k: None)
    object.__setattr__(tool, "_try_fast_locate", inspect_image)
    monkeypatch.setattr("distr.core.llm_factory.resolve_computer_use_config", lambda settings: (None, None))
    dispatch(service_for(images["telegram"]), tool, prompt="Describe this image", execute_action=False)
    assert captured == [images["telegram"]]


def test_generator_code_exception_returns_and_reports_plain_failure(generator):
    tool = generator.build()

    def crash():
        raise AttributeError("broken image tool")

    object.__setattr__(tool, "_resolve_image_provider_candidates", crash)
    with pytest.raises(ImageToolCodeError) as error:
        tool._run(prompt="Edit this image")
    text = str(error.value)
    assert "Image generation failed because of an internal error in Decisions" in text

    class Stream:
        async def __aiter__(self):
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(
                tool_calls=None,
                content="This is usually a temporary rendering problem with the image provider.",
            ))])

    events = queue.Queue()
    messages = [
        {"role": "user", "content": "Edit this image"},
        {"role": "tool", "name": "image_generator", "tool_call_id": "1", "content": f"Error executing tool: {text}"},
    ]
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
        content, calls = asyncio.run(OpenAICompatibleLLMService._process_follow_up(fake))
    finally:
        OpenAICompatibleLLMService._iter_stream_with_retry = original_stream
        OpenAICompatibleLLMService._last_tool_result_is_direct_speech_ack = original_direct

    expected = "Image generation failed because of an internal error in Decisions."
    assert content == expected
    assert events.get_nowait() == ("chat_stream_token", {"token": expected})
    assert events.empty()
    OpenAICompatibleLLMService._handle_follow_up_content(
        fake, "This is usually a temporary rendering problem."
    )
    assert fake._messages[-1]["content"] == expected


def test_swallowed_provider_code_error_is_not_blamed_on_provider(generator, monkeypatch):
    tool = generator.build()
    object.__delattr__(tool, "_generate_with_openrouter")

    def broken_settings(*args, **kwargs):
        raise AttributeError("provider settings bug")

    monkeypatch.setattr("distr.core.settings.load_settings_from_db", broken_settings)
    result = tool._run(prompt="Edit this image", output_path=generator.output)
    assert "Image generation failed because of an internal error in Decisions" in result
    assert "openrouter" not in result.lower()


def test_provider_failure_message_is_unchanged(generator):
    tool = generator.build()

    def unavailable(*args):
        tool._last_error = "Network error: connection reset"
        return None

    object.__setattr__(tool, "_generate_with_openrouter", unavailable)
    assert tool._run(prompt="Edit this image") == "Error: Network error: connection reset"
    messages = [
        {"role": "user", "content": "Edit this image"},
        {"role": "tool", "name": "image_generator", "content": "Error: Network error: connection reset"},
    ]
    assert image_error_reply(messages) is None


def test_vision_code_exception_and_later_success(images, vision, monkeypatch):
    def crash(*args, **kwargs):
        raise TypeError("vision bug")

    monkeypatch.setattr("distr.core.agent.services.llm.image_utils.convert_image_to_base64", crash)
    monkeypatch.setattr(va, "resolve_vision_llm_config", crash)
    with pytest.raises(ImageToolCodeError, match="Image analysis failed"):
        vision.tool._run(file_path=images["telegram"])

    error = "Error: [internal image tool error] Image analysis failed because of an internal error in Decisions."
    messages = [
        {"role": "user", "content": "Look"},
        {"role": "tool", "name": "vision_analyzer", "content": error},
    ]
    assert image_error_reply(messages) == "Image analysis failed because of an internal error in Decisions."
    messages.append({"role": "tool", "name": "vision_analyzer", "content": "A house with a roof."})
    assert image_error_reply(messages) is None
    assert image_error_reply(messages[:2] + [{"role": "user", "content": "Next"}]) is None



# --- Attached-image instruction and multimodal tool selection -----------------

from distr.core.agent.services.llm.mixins.turn_activation import TurnActivationMixin
from distr.core.agent.services.llm.mixins.tool_wiring import ToolWiringMixin
from distr.core.agent import tool_retriever as tr


class _TurnService:
    pass


for _name in (
    "_image_turn_content",
    "_format_vision_message",
    "_describe_image_for_text_model",
    "_activate_requested_chat_for_turn",
):
    setattr(_TurnService, _name, getattr(TurnActivationMixin, _name))


def _turn_service(model="deepseek/deepseek-v4.1-flash-1214", provider="OpenRouter"):
    service = _TurnService()
    service.chat_manager = None
    service._messages = [{"role": "system", "content": "sys"}]
    service._model_name = model
    service._get_provider_name = lambda: provider
    service._arm_desktop_tts = lambda: None
    service._ensure_user_message_persisted = lambda *a, **k: None
    service._maybe_inject_rag_context = lambda content: content
    service._ground_state_question = lambda text, content: content
    service._apply_plan_step = lambda text, content: content
    service._ground_surface_conversation = lambda text, content: content

    async def _generate():
        return None

    service._generate_response = _generate
    return service


def _run_turn(service, text, *, uploaded_image_path=None, is_telegram=False):
    async def _go():
        await TurnActivationMixin.process_chat_input(
            service,
            text,
            is_telegram=is_telegram,
            uploaded_image_path=uploaded_image_path,
            skip_user_persist=True,
        )
        task = getattr(service, "_generation_task", None)
        if task is not None:
            await task

    asyncio.run(_go())
    return service._messages[-1]["content"]


def _content_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            part.get("text", "") for part in content if isinstance(part, dict) and part.get("type") == "text"
        )
    return str(content)


@pytest.mark.parametrize("is_telegram", [False, True])
def test_attached_image_turn_tells_model_the_saved_path(images, is_telegram):
    content = _run_turn(
        _turn_service(),
        "Replace the roof with green shade cloth.",
        uploaded_image_path=images["telegram"],
        is_telegram=is_telegram,
    )
    assert isinstance(content, list), content
    assert any(isinstance(part, dict) and part.get("type") == "image_url" for part in content)
    text = _content_text(content)
    assert "Replace the roof with green shade cloth." in text
    assert images["telegram"] in text
    assert "image_generator" in text
    assert "vision_analyzer" in text
    assert "execute_code" in text
    lowered = text.lower()
    assert "do not search" in lowered or "never search" in lowered


def test_attached_image_instruction_on_text_description(images, monkeypatch):
    monkeypatch.setattr(
        "distr.core.agent.services.llm.image_utils.check_vision_model_support",
        lambda model, provider: False,
    )

    async def describe(image_path, text):
        return "An outdoor gym under a translucent roof."

    monkeypatch.setattr(
        "distr.core.agent.services.llm.image_utils.analyze_image_with_vision_llm",
        describe,
    )
    monkeypatch.setattr(
        "distr.core.agent.services.llm.image_utils.resolve_vision_model",
        lambda settings=None: ("openrouter", "vision-model"),
    )
    content = _run_turn(
        _turn_service(model="plain-text-model", provider="openrouter"),
        "What is on the roof?",
        uploaded_image_path=images["telegram"],
    )
    assert isinstance(content, str), content
    assert images["telegram"] in content
    assert "image_generator" in content
    assert "vision_analyzer" in content
    assert "execute_code" in content


def test_turn_without_attachment_does_not_add_attached_image_instruction(images):
    content = _run_turn(_turn_service(), "Replace the roof with green shade cloth.")
    text = _content_text(content)
    assert "[Attached image:" not in text


def _tfidf_retriever():
    from sklearn.feature_extraction.text import TfidfVectorizer

    retriever = tr.ToolRetriever()
    docs = [
        "edit an image replace the roof with green shade cloth image generator",
        "send an email message",
        "calendar event schedule",
        "execute code python script",
    ]
    retriever._names = ["image_generator", "send_email", "calendar", "execute_code"]
    retriever._vectorizer = TfidfVectorizer()
    retriever._tfidf_matrix = retriever._vectorizer.fit_transform(docs)
    retriever._backend = "tfidf"
    retriever._index_ready.set()
    return retriever


_MULTIMODAL = [
    {"type": "text", "text": "Replace the roof with green shade cloth."},
    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
]


def test_retriever_accepts_multimodal_message_content():
    retriever = _tfidf_retriever()
    plain = retriever.retrieve("Replace the roof with green shade cloth.", "deepseek/deepseek-v4.1-flash-1214")
    multi = retriever.retrieve(_MULTIMODAL, "deepseek/deepseek-v4.1-flash-1214")
    assert plain is not None and multi is not None
    assert multi == plain
    assert retriever._retrieve_tfidf(_MULTIMODAL, 3) == retriever._retrieve_tfidf(
        "Replace the roof with green shade cloth.", 3
    )


def test_filtered_tools_accept_multimodal_message_content(monkeypatch):
    retriever = _tfidf_retriever()
    monkeypatch.setattr(tr, "get_tool_retriever", lambda: retriever)
    tools = [SimpleNamespace(name=name) for name in retriever._names + ["request_tool", "call_domain_tool"]]
    service = SimpleNamespace(
        _tools=tools,
        _tools_dict={tool.name: tool for tool in tools},
        _model_name="deepseek/deepseek-v4.1-flash-1214",
        _messages=[],
        _speaker_enabled=False,
    )
    plain = ToolWiringMixin._get_filtered_tools(service, "Replace the roof with green shade cloth.")
    multi = ToolWiringMixin._get_filtered_tools(service, _MULTIMODAL)
    assert [tool.name for tool in multi] == [tool.name for tool in plain]
    assert len(multi) < len(tools)


def test_filtered_tools_fallback_is_logged_as_warning(monkeypatch, caplog):
    def boom():
        raise RuntimeError("retriever exploded")

    monkeypatch.setattr(tr, "get_tool_retriever", boom)
    tools = [SimpleNamespace(name="execute_code")]
    service = SimpleNamespace(
        _tools=tools,
        _tools_dict={"execute_code": tools[0]},
        _model_name="deepseek/deepseek-v4.1-flash-1214",
        _messages=[],
    )
    import logging

    with caplog.at_level(logging.DEBUG, logger="distr.core.agent.services.llm.mixins.tool_wiring"):
        result = ToolWiringMixin._get_filtered_tools(service, "hello")
    assert result is tools
    assert any(
        record.levelno == logging.WARNING and "_get_filtered_tools fallback" in record.getMessage()
        for record in caplog.records
    )


def test_openai_compat_extracts_text_before_tool_selection():
    import inspect

    source = inspect.getsource(OpenAICompatibleLLMService._generate_response)
    assign = source.find("last_user_msg = msg.get")
    use = source.find("tools_list = self._tools_list_for_message(last_user_msg)")
    assert assign != -1 and use != -1 and assign < use
    between = source[assign:use]
    assert "message_text" in between


# --- Ollama provider attached-image instruction ---

from distr.core.agent.services.llm.providers.ollama import OllamaLLMService


def _ollama_service(model):
    service = SimpleNamespace()
    service._messages = []
    service._model_name = model
    service._generation_task = None
    service._activate_requested_chat_for_turn = lambda chat_id: None
    service._ensure_user_message_persisted = lambda *a, **k: None

    async def _generate():
        return None

    service._generate_response = _generate
    service._describe_image_for_text_model = TurnActivationMixin._describe_image_for_text_model.__get__(service)
    return service


def _run_ollama_turn(service, text, *, uploaded_image_path=None, is_telegram=False):
    async def _go():
        await OllamaLLMService.process_chat_input(
            service,
            text,
            is_telegram=is_telegram,
            uploaded_image_path=uploaded_image_path,
            skip_user_persist=True,
        )
        if service._generation_task is not None:
            await service._generation_task

    asyncio.run(_go())
    return service._messages[-1]


@pytest.mark.parametrize("is_telegram", [False, True])
def test_ollama_vision_turn_tells_model_the_saved_path(images, is_telegram):
    message = _run_ollama_turn(
        _ollama_service("gemma3:12b"),
        "Replace the roof with green shade cloth.",
        uploaded_image_path=images["telegram"],
        is_telegram=is_telegram,
    )
    assert message.get("images"), message
    text = message["content"]
    assert "Replace the roof with green shade cloth." in text
    assert images["telegram"] in text
    assert "image_generator" in text
    assert "vision_analyzer" in text
    assert "execute_code" in text


def test_ollama_described_image_turn_tells_model_the_saved_path(images, monkeypatch):
    async def describe(image_path, text):
        return "An outdoor gym under a translucent roof."

    monkeypatch.setattr(
        "distr.core.agent.services.llm.image_utils.analyze_image_with_vision_llm",
        describe,
    )
    monkeypatch.setattr(
        "distr.core.agent.services.llm.image_utils.resolve_vision_model",
        lambda settings=None: ("ollama", "gemma3:12b"),
    )
    message = _run_ollama_turn(
        _ollama_service("llama3.2:3b"),
        "What is on the roof?",
        uploaded_image_path=images["telegram"],
    )
    text = message["content"]
    assert "Image description from" in text
    assert images["telegram"] in text
    assert "image_generator" in text
    assert "vision_analyzer" in text


def test_ollama_turn_without_attachment_has_no_attached_image_instruction(images):
    message = _run_ollama_turn(_ollama_service("gemma3:12b"), "Replace the roof with green shade cloth.")
    assert "[Attached image:" not in message["content"]
    assert "images" not in message


# --- Image edit fallback chain ----------------------------------------------

def _png_b64():
    from PIL import Image
    output = io.BytesIO()
    Image.new("RGB", (16, 16), "blue").save(output, format="PNG")
    return base64.b64encode(output.getvalue()).decode()


def _edit_tool(candidates):
    tool = ig.ImageGeneratorTool()
    object.__setattr__(tool, "_event_queue", None)
    object.__setattr__(tool, "_resolve_image_provider_candidates", lambda: list(candidates))
    return tool


def test_edit_never_calls_a_text_only_model(images, tmp_path):
    tool = _edit_tool([
        ("openrouter", "google/gemini-nano-banana-3"),
        ("kie", "flux-2/pro-text-to-image"),
        ("pixazo", "flux-schnell"),
        ("openai", "dall-e-3"),
        ("ollama", "flux"),
    ])
    calls = []

    def openrouter(prompt, model, refs, style):
        calls.append(("openrouter", model, list(refs or [])))
        tool._last_error = "OpenRouter balance below $1 for image output"
        return None

    def kie(prompt, model, style=None, reference_images=None):
        calls.append(("kie", model, list(reference_images or [])))
        return _png_b64()

    def text_only(name):
        def _call(*args, **kwargs):
            calls.append((name, args[1] if len(args) > 1 else "", []))
            return _png_b64()
        return _call

    object.__setattr__(tool, "_generate_with_openrouter", openrouter)
    object.__setattr__(tool, "_generate_with_kie", kie)
    object.__setattr__(tool, "_generate_with_pixazo", text_only("pixazo"))
    object.__setattr__(tool, "_generate_with_openai", text_only("openai"))
    object.__setattr__(tool, "_generate_with_ollama", text_only("ollama"))

    out = tmp_path / "edited.png"
    result = tool._run(
        prompt="Replace the roof with green shade cloth.",
        output_path=str(out),
        reference_images=images["telegram"],
        _sync_execution=True,
    )
    assert result.startswith("✅ Image generated successfully")
    assert calls[0] == ("openrouter", "google/gemini-nano-banana-3", [images["telegram"]])
    kie_calls = [c for c in calls if c[0] == "kie"]
    assert kie_calls == [("kie", "google/nano-banana-edit", [images["telegram"]])]
    assert not any(c[0] in {"pixazo", "openai", "ollama"} for c in calls)
    assert not any("text-to-image" in c[1] for c in calls)
    assert out.exists()


def test_edit_with_all_edit_providers_failing_saves_nothing(images, tmp_path):
    tool = _edit_tool([
        ("openrouter", "google/gemini-nano-banana-3"),
        ("kie", "flux-2/pro-text-to-image"),
        ("pixazo", "flux-schnell"),
    ])
    calls = []

    def openrouter(prompt, model, refs, style):
        calls.append(("openrouter", model))
        tool._last_error = "OpenRouter balance below $1 for image output"
        return None

    def kie(prompt, model, style=None, reference_images=None):
        calls.append(("kie", model, list(reference_images or [])))
        tool._last_error = "Kie.ai edit failed: upstream rejected the image"
        return None

    def pixazo(*args, **kwargs):
        calls.append(("pixazo", "flux-schnell"))
        return _png_b64()

    object.__setattr__(tool, "_generate_with_openrouter", openrouter)
    object.__setattr__(tool, "_generate_with_kie", kie)
    object.__setattr__(tool, "_generate_with_pixazo", pixazo)

    out = tmp_path / "should-not-exist.png"
    result = tool._run(
        prompt="Replace the roof with green shade cloth.",
        output_path=str(out),
        reference_images=images["telegram"],
        _sync_execution=True,
    )
    assert result.startswith("Error:")
    assert "OpenRouter balance below $1 for image output" in result
    assert "Kie.ai edit failed: upstream rejected the image" in result
    assert not out.exists()
    assert ("pixazo", "flux-schnell") not in calls
    assert ("kie", "google/nano-banana-edit", [images["telegram"]]) in calls
    assert not any(c[0] == "kie" and "text-to-image" in c[1] for c in calls)


def test_openrouter_402_surfaces_in_the_user_facing_message(images, tmp_path, monkeypatch):
    class Resp:
        status_code = 402
        text = "payment required"

        def json(self):
            return {"error": {"message": "This request requires at least $1.00 in balance for image or video output.", "code": 402}}

    monkeypatch.setattr("distr.core.settings.load_settings_from_db", lambda *a, **k: {"openrouter_key": "or-key"})
    monkeypatch.setattr("requests.post", lambda *a, **k: Resp())

    tool = _edit_tool([("openrouter", "google/gemini-nano-banana-3")])
    out = tmp_path / "no-402.png"
    result = tool._run(
        prompt="Replace the roof with green shade cloth.",
        output_path=str(out),
        reference_images=images["telegram"],
        _sync_execution=True,
    )
    assert result.startswith("Error:")
    assert "OpenRouter balance below $1 for image output" in result
    assert not out.exists()


# --- Structured image edit contract -----------------------------------------

def test_openrouter_images_endpoint_records_non_200_status_and_error(monkeypatch):
    class Resp:
        status_code = 500
        text = "server error"

        def json(self):
            return {"error": {"message": "upstream exploded"}}

    monkeypatch.setattr("requests.post", lambda *a, **k: Resp())
    tool = _edit_tool([])
    assert tool._generate_with_openrouter_images_endpoint("prompt", "model", "key") is None
    assert tool._last_status_code == 500
    assert "HTTP 500" in tool._last_error
    assert "upstream exploded" in tool._last_error


def test_openrouter_402_exits_without_retry_or_secondary_endpoint(images, tmp_path, monkeypatch):
    class Resp:
        status_code = 402
        text = "payment required"

        def json(self):
            return {"error": {"message": "This request requires at least $1.00 in balance for image or video output.", "code": 402}}

    calls = []

    def post(*args, **kwargs):
        calls.append(args[0] if args else kwargs.get("url"))
        return Resp()

    monkeypatch.setattr("distr.core.settings.load_settings_from_db", lambda *a, **k: {"openrouter_key": "or-key"})
    monkeypatch.setattr("requests.post", post)

    tool = _edit_tool([("openrouter", "google/gemini-nano-banana-3")])
    out = tmp_path / "no-402.png"
    result = tool._run(
        prompt="Replace the roof with green shade cloth.",
        output_path=str(out),
        reference_images=images["telegram"],
        _sync_execution=True,
    )
    assert result.startswith("Error:")
    assert "OpenRouter balance below $1 for image output" in result
    assert not out.exists()
    assert len(calls) == 1
    assert calls[0].endswith("/chat/completions")
    assert tool._last_result is not None
    assert tool._last_result.success is False
    assert tool._last_result.status_code == 402
    assert tool._last_result.billing_blocked is True
    assert tool._last_result.error_code == "billing_limit"


def test_kie_create_task_business_code_402_exits_without_poll_or_retry(images, tmp_path, monkeypatch):
    class CreateResp:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"code": 402, "msg": "insufficient balance"}

    posts = []
    gets = []

    def post(*args, **kwargs):
        posts.append(args[0] if args else kwargs.get("url"))
        return CreateResp()

    def get(*args, **kwargs):
        gets.append(args[0] if args else kwargs.get("url"))
        raise AssertionError("recordInfo must not be polled after business code 402")

    monkeypatch.setattr("distr.core.third_party_keys.kie_api_key", lambda: "kie-key")
    monkeypatch.setattr("distr.core.planning.gen_models._kie_upload", lambda key, path: "https://uploaded/image.png")
    monkeypatch.setattr("requests.post", post)
    monkeypatch.setattr("requests.get", get)

    tool = _edit_tool([("kie", "google/nano-banana-edit")])
    out = tmp_path / "no-kie-402.png"
    result = tool._run(
        prompt="Replace the roof with green shade cloth.",
        output_path=str(out),
        reference_images=images["telegram"],
        _sync_execution=True,
    )
    assert result.startswith("Error:")
    assert "billing limit" in result.lower()
    assert not out.exists()
    assert len(posts) == 1
    assert gets == []
    assert tool._last_result is not None
    assert tool._last_result.status_code == 402
    assert tool._last_result.billing_blocked is True
    assert tool._last_result.error_code == "billing_limit"


def test_kie_record_info_business_code_402_exits_without_retry(images, tmp_path, monkeypatch):
    class CreateResp:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"code": 200, "data": {"taskId": "task-1"}}

    class PollResp:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"code": 402, "msg": "insufficient balance"}

    posts = []
    gets = []

    def post(*args, **kwargs):
        posts.append(args[0] if args else kwargs.get("url"))
        return CreateResp()

    def get(*args, **kwargs):
        gets.append(args[0] if args else kwargs.get("url"))
        return PollResp()

    monkeypatch.setattr("distr.core.third_party_keys.kie_api_key", lambda: "kie-key")
    monkeypatch.setattr("distr.core.planning.gen_models._kie_upload", lambda key, path: "https://uploaded/image.png")
    monkeypatch.setattr("requests.post", post)
    monkeypatch.setattr("requests.get", get)

    tool = _edit_tool([("kie", "google/nano-banana-edit")])
    out = tmp_path / "no-kie-poll-402.png"
    result = tool._run(
        prompt="Replace the roof with green shade cloth.",
        output_path=str(out),
        reference_images=images["telegram"],
        _sync_execution=True,
    )
    assert result.startswith("Error:")
    assert "billing limit" in result.lower()
    assert not out.exists()
    assert len(posts) == 1
    assert len(gets) == 1
    assert tool._last_result is not None
    assert tool._last_result.status_code == 402
    assert tool._last_result.billing_blocked is True


def test_transient_failure_retries_bounded_then_falls_back(images, tmp_path, monkeypatch):
    tool = _edit_tool([
        ("openrouter", "google/gemini-nano-banana-3"),
        ("kie", "google/nano-banana-edit"),
    ])
    calls = []

    def openrouter(prompt, model, refs, style):
        calls.append(("openrouter", model))
        tool._last_status_code = 500
        tool._last_error = "HTTP 500 upstream error"
        return None

    def kie(prompt, model, style=None, reference_images=None):
        calls.append(("kie", model))
        return _png_b64()

    object.__setattr__(tool, "_generate_with_openrouter", openrouter)
    object.__setattr__(tool, "_generate_with_kie", kie)

    out = tmp_path / "retry-fallback.png"
    result = tool._run(
        prompt="Replace the roof with green shade cloth.",
        output_path=str(out),
        reference_images=images["telegram"],
        _sync_execution=True,
    )
    assert result.startswith("✅ Image generated successfully")
    assert out.exists()
    assert calls == [
        ("openrouter", "google/gemini-nano-banana-3"),
        ("openrouter", "google/gemini-nano-banana-3"),
        ("kie", "google/nano-banana-edit"),
    ]
    assert tool._last_result is not None
    assert tool._last_result.success is True
    assert tool._last_result.attempts == 3
    assert tool._last_result.output_path == str(out)
    assert ig.ImageEditRequest(prompt="p", provider="kie", model="m").is_edit is False


def test_cost_limit_stops_provider_fallback(images, tmp_path):
    tool = _edit_tool([
        ("openrouter", "google/gemini-nano-banana-3"),
        ("kie", "google/nano-banana-edit"),
    ])
    calls = []

    def openrouter(prompt, model, refs, style):
        calls.append(("openrouter", model))
        tool._last_status_code = 500
        tool._last_cost_usd = ig.MAX_IMAGE_COST_USD
        tool._last_error = "HTTP 500 upstream error"
        return None

    def kie(prompt, model, style=None, reference_images=None):
        calls.append(("kie", model))
        return _png_b64()

    object.__setattr__(tool, "_generate_with_openrouter", openrouter)
    object.__setattr__(tool, "_generate_with_kie", kie)

    out = tmp_path / "cost-limit.png"
    result = tool._run(
        prompt="Replace the roof with green shade cloth.",
        output_path=str(out),
        reference_images=images["telegram"],
        _sync_execution=True,
    )
    assert result.startswith("Error:")
    assert not out.exists()
    assert calls == [("openrouter", "google/gemini-nano-banana-3")]
    assert tool._last_result is not None
    assert tool._last_result.success is False
    assert tool._last_result.cost_usd == ig.MAX_IMAGE_COST_USD
    assert tool._last_result.attempts == 1
    assert tool._last_result.retryable is True
    assert ig.is_retryable_provider_failure(408, "request timeout") is True


def test_openrouter_402_skips_other_openrouter_models_for_same_provider(images, tmp_path):
    tool = _edit_tool([
        ("openrouter", "google/gemini-nano-banana-3"),
        ("openrouter", "google/gemini-3.1-flash-image"),
    ])
    calls = []

    def openrouter(prompt, model, refs, style):
        calls.append(("openrouter", model))
        tool._last_status_code = 402
        tool._last_error = "OpenRouter balance below $1 for image output"
        return None

    object.__setattr__(tool, "_generate_with_openrouter", openrouter)

    out = tmp_path / "no-second-openrouter.png"
    result = tool._run(
        prompt="Replace the roof with green shade cloth.",
        output_path=str(out),
        reference_images=images["telegram"],
        _sync_execution=True,
    )
    assert result.startswith("Error:")
    assert not out.exists()
    assert calls == [("openrouter", "google/gemini-nano-banana-3")]
    assert tool._last_result.status_code == 402
    assert tool._last_result.billing_blocked is True
    assert tool._last_result.error_code == "billing_limit"
    assert tool._last_result.attempts == 1


def test_observed_billing_code_survives_later_provider_failure(images, tmp_path):
    tool = _edit_tool([
        ("openrouter", "google/gemini-nano-banana-3"),
        ("kie", "google/nano-banana-edit"),
    ])
    calls = []

    def openrouter(prompt, model, refs, style):
        calls.append(("openrouter", model))
        tool._last_status_code = 402
        tool._last_error = "OpenRouter balance below $1 for image output"
        return None

    def kie(prompt, model, style=None, reference_images=None):
        calls.append(("kie", model))
        tool._last_status_code = 500
        tool._last_error = "Kie.ai edit failed: HTTP 500 upstream error"
        return None

    object.__setattr__(tool, "_generate_with_openrouter", openrouter)
    object.__setattr__(tool, "_generate_with_kie", kie)

    out = tmp_path / "no-billing-persist.png"
    result = tool._run(
        prompt="Replace the roof with green shade cloth.",
        output_path=str(out),
        reference_images=images["telegram"],
        _sync_execution=True,
    )
    assert result.startswith("Error:")
    assert not out.exists()
    assert calls[0] == ("openrouter", "google/gemini-nano-banana-3")
    assert tool._last_result.success is False
    assert tool._last_result.billing_blocked is True
    assert tool._last_result.error_code == "billing_limit"
    assert tool._last_result.attempts == 3


def test_early_validation_return_clears_previous_run_result(images, tmp_path):
    tool = _edit_tool([("openrouter", "google/gemini-nano-banana-3")])
    tool._last_error = "stale error"
    tool._last_status_code = 402
    tool._last_cost_usd = 1.5
    tool._last_result = ig.ImageEditResult(success=False, status_code=402, billing_blocked=True)

    result = tool._run(prompt="", output_path=str(tmp_path / "x.png"), _sync_execution=True)

    assert result.startswith("Error: No prompt provided")
    assert tool._last_result is None
    assert tool._last_status_code is None
    assert tool._last_cost_usd is None
    assert tool._last_error is None


def test_openai_provider_failure_records_status_and_error(monkeypatch):
    import sys

    class _RateLimited(Exception):
        status_code = 429

    class _Client:
        def __init__(self, api_key=None):
            self.images = SimpleNamespace(generate=self._raise)

        @staticmethod
        def _raise(**kwargs):
            raise _RateLimited("rate limited")

    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=_Client))
    monkeypatch.setattr(
        "distr.core.settings.load_settings_from_db", lambda: {"openai_key": "test-key"}
    )

    tool = ig.ImageGeneratorTool()
    out = tool._generate_with_openai("a cat", "gpt-image-1", [], None)

    assert out is None
    assert tool._last_status_code == 429
    assert "rate limited" in tool._last_error
