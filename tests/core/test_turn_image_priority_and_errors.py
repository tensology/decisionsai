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
