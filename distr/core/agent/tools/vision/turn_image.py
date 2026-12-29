"""Per-turn image selection and internal image-tool error reporting."""
import functools
import os
import sys
import weakref
from pathlib import Path

IMAGE_TOOLS = ("vision_analyzer", "screenshot_analyzer", "image_generator")
CODE_ERRORS = (
    AttributeError, TypeError, NameError, KeyError, IndexError,
    AssertionError, ImportError, NotImplementedError,
)
CODE_ERROR_MARKER = "[internal image tool error]"


def _valid_image(path):
    if not isinstance(path, (str, os.PathLike)) or not path:
        return None
    text = os.path.expanduser(str(path).strip())
    extensions = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".tiff", ".tif", ".svg", ".ico", ".heic", ".heif"}
    if Path(text).suffix.lower() in extensions and os.path.isfile(text):
        return text
    return None


def service_attached_image(service):
    return _valid_image(getattr(service, "_uploaded_image_path", None)) if service is not None else None


def is_image_tool(tool):
    return type(tool).__module__ in {
        "distr.core.agent.tools.vision.image_generator",
        "distr.core.agent.tools.vision.vision_analyzer",
        "distr.core.agent.tools.vision.screenshot_analyzer",
    } and getattr(tool, "name", None) in IMAGE_TOOLS


def bind_image_tool(tool, service):
    if not is_image_tool(tool):
        return
    try:
        ref = weakref.ref(service)
    except TypeError:
        def ref():
            return service
    object.__setattr__(tool, "_image_turn_service", ref)


def bind_image_tools(service):
    """Connect cached image tools to the service handling the current turn."""
    tools = []
    tool_dict = getattr(service, "_tools_dict", None)
    if isinstance(tool_dict, dict):
        tools.extend(tool_dict.get(name) for name in IMAGE_TOOLS)
    loader = sys.modules.get("distr.core.agent.tools.loader")
    cache = getattr(loader, "_tool_cache", None) if loader is not None else None
    if isinstance(cache, dict):
        for name in IMAGE_TOOLS:
            # Prefer this service's own instance when it has one.
            if not isinstance(tool_dict, dict) or name not in tool_dict:
                tools.append(cache.get(name))
    for tool in tools:
        if tool is not None:
            bind_image_tool(tool, service)


def bound_image_service(tool):
    try:
        ref = getattr(tool, "_image_turn_service", None)
    except Exception:
        ref = None
    return ref() if callable(ref) else None


def get_turn_attached_image(tool, kwargs=None):
    kwargs = kwargs or {}
    snapshot = kwargs.get("_turn_image_snapshot")
    if isinstance(snapshot, tuple) and len(snapshot) == 1:
        return _valid_image(snapshot[0])
    ref = getattr(tool, "_image_turn_service", None)
    if callable(ref):
        return service_attached_image(ref())
    service = getattr(tool, "_llm_service", None) or getattr(tool, "llm_service", None)
    return service_attached_image(service)


def with_turn_image(service, tool, args, captured=...):
    """Return per-call arguments carrying the current turn's attachment."""
    if not is_image_tool(tool) or not isinstance(args, dict):
        return args
    bind_image_tool(tool, service)
    result = dict(args)
    image = service_attached_image(service) if captured is ... else _valid_image(captured)
    result["_turn_image_snapshot"] = (image,)
    return result


class ImageToolCodeError(RuntimeError):
    pass


def code_error_message(action, exc):
    return (
        f"{CODE_ERROR_MARKER} {action} failed because of an internal error in Decisions "
        f"({type(exc).__name__}: {exc}). "
        "Tell the user plainly that it failed. Do not say this is temporary or blame the image provider."
    )


def report_image_code_errors(action):
    def decorate(fn):
        @functools.wraps(fn)
        def wrapper(self, *args, **kwargs):
            try:
                return fn(self, *args, **kwargs)
            except ImageToolCodeError:
                raise
            except CODE_ERRORS as exc:
                import logging
                logging.getLogger(fn.__module__).error("%s failed: %s", action, exc, exc_info=True)
                raise ImageToolCodeError(code_error_message(action, exc)) from exc
        return wrapper
    return decorate


def image_error_reply(messages):
    """Plain user-facing reply if this turn's latest image tool hit a code exception."""
    image_messages = []
    call_names = {}
    for message in reversed(list(messages or [])):
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role == "user":
            break
        if role == "tool":
            image_messages.append(message)
        elif role == "assistant":
            for call in message.get("tool_calls") or []:
                if isinstance(call, dict):
                    fn = call.get("function") or {}
                    if isinstance(fn, dict):
                        call_names[call.get("id")] = fn.get("name")
    for message in image_messages:
        content = str(message.get("content") or "")
        if CODE_ERROR_MARKER in content and content.lstrip().lower().startswith("error"):
            action = "Image analysis" if "Image analysis failed" in content else "Image generation"
            return f"{action} failed because of an internal error in Decisions."
        name = message.get("name")
        if name in (None, "", "call_domain_tool"):
            name = call_names.get(message.get("tool_call_id"), name)
        if name in IMAGE_TOOLS or content.startswith("✅ Image generated successfully"):
            return None
    return None
