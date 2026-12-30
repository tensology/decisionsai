"""
Image Generator Tool

A tool that generates images using image generation LLMs.
Supports commands like "create an image about X", "generate an image", "make a picture".
Can use dropped images as reference for image-to-image generation.
Handles file saving to desktop or default location.
"""

import logging
import os
import base64
import hashlib
import json
from dataclasses import dataclass, field
from typing import Optional, List
from pathlib import Path
from datetime import datetime

from langchain.tools import BaseTool

from distr.core.agent.tools.vision.turn_image import (
    CODE_ERRORS, bound_image_service, code_error_message,
    get_turn_attached_image, report_image_code_errors,
)
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

# Structured image-generation contract shared with docs/image-edit-contract.md.
# Billing codes terminate the current provider attempt immediately: no retry and
# no secondary endpoint call for the same provider.
TERMINATING_BILLING_CODES = frozenset({402})
MAX_PROVIDER_ATTEMPTS = 2
MAX_TOTAL_PROVIDER_ATTEMPTS = 4
MAX_IMAGE_COST_USD = 5.0


@dataclass
class ImageEditRequest:
    """Normalized request passed to one image provider attempt."""

    prompt: str
    provider: str
    model: str
    reference_images: List[str] = field(default_factory=list)
    output_path: Optional[str] = None
    style: Optional[str] = None
    mode: str = "generate"
    max_attempts: int = MAX_PROVIDER_ATTEMPTS
    max_cost_usd: float = MAX_IMAGE_COST_USD

    @property
    def is_edit(self) -> bool:
        return bool(self.reference_images)


@dataclass
class ImageEditResult:
    """Normalized outcome of one image generation/edit run."""

    success: bool
    provider: Optional[str] = None
    model: Optional[str] = None
    image_base64: Optional[str] = None
    status_code: Optional[int] = None
    error: Optional[str] = None
    error_code: Optional[str] = None
    retryable: bool = False
    billing_blocked: bool = False
    attempts: int = 0
    cost_usd: Optional[float] = None
    output_path: Optional[str] = None


def is_terminating_billing_code(code) -> bool:
    """True for provider billing codes that must stop the current attempt at once."""
    try:
        return int(code) in TERMINATING_BILLING_CODES
    except (TypeError, ValueError):
        return False


def is_retryable_provider_failure(status_code=None, error: Optional[str] = None) -> bool:
    """Classify a provider failure for bounded retry handling."""
    if is_terminating_billing_code(status_code):
        return False
    if status_code is not None:
        try:
            code = int(status_code)
        except (TypeError, ValueError):
            code = None
        if code is not None:
            if code in (400, 401, 403, 404, 413, 422):
                return False
            return code in (408, 429) or code >= 500
    text = (error or "").lower()
    if any(token in text for token in (
        "balance below", "payment required", "insufficient", "http 402",
        "code 402", "(402)", "billing limit", "unauthorized", "not found",
        "bad request", "payload too large",
    )):
        return False
    return any(token in text for token in (
        "timeout", "timed out", "network error", "connection reset",
        "connection error", "rate limit", "http 429", "http 5",
    ))


class ImageGeneratorInput(BaseModel):
    """Input schema for image_generator tool."""
    prompt: str = Field(description="The description of the image to generate (e.g., 'a sunset over mountains', 'a cat wearing a hat')")
    output_path: Optional[str] = Field(default=None, description="Optional: Where to save the generated image. If not specified, saves to desktop. Can be 'my desktop', 'desktop', or a full file path.")
    reference_images: Optional[str] = Field(default=None, description="Optional: Comma-separated list of image file paths to use as reference. If not provided, will use dropped images from the oracle ball if available.")
    style: Optional[str] = Field(default=None, description="Optional: Style for the image (e.g., 'photorealistic', 'cartoon', 'anime', 'oil painting')")


def is_image_file(file_path: str) -> bool:
    """Check if a file is an image based on extension."""
    image_extensions = {'.png', '.jpg', '.jpeg', '.gif', '.bmp', '.webp', '.tiff', '.tif', '.svg', '.ico', '.heic', '.heif'}
    ext = Path(file_path).suffix.lower()
    return ext in image_extensions


def get_dropped_images() -> List[str]:
    """Get all image files that were dropped on the oracle ball."""
    storage_dir = os.path.join(os.path.expanduser("~"), ".decisions", "dropped_files")
    storage_file = os.path.join(storage_dir, "current_files.json")
    
    if not os.path.exists(storage_file):
        return []
    
    try:
        with open(storage_file, 'r') as f:
            data = json.load(f)
            files = data.get("files", [])
            # Filter to only existing image files
            image_files = [f for f in files if os.path.exists(f) and os.path.isfile(f) and is_image_file(f)]
            return image_files
    except Exception as e:
        logger.error(f"Error reading dropped files: {e}")
        return []


_IMAGE_CONTEXT_FILE = Path.home() / ".decisions" / "cache" / "last_image_context.json"


def remember_image_context(
    *,
    uploaded_path: Optional[str] = None,
    generated_path: Optional[str] = None,
    clear_generated: bool = False,
) -> None:
    """Persist the latest uploaded and generated image paths so follow-up re-renders survive turns and restarts."""
    try:
        state = load_image_context()
        changed = False
        if uploaded_path and os.path.exists(uploaded_path) and is_image_file(uploaded_path):
            state["last_uploaded_image"] = str(uploaded_path)
            changed = True
            if clear_generated and "last_generated_image" in state:
                state.pop("last_generated_image", None)
        if generated_path and os.path.exists(generated_path) and is_image_file(generated_path):
            state["last_generated_image"] = str(generated_path)
            changed = True
        if changed:
            import time as _time
            state["updated_at"] = _time.time()
        _IMAGE_CONTEXT_FILE.parent.mkdir(parents=True, exist_ok=True)
        _IMAGE_CONTEXT_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")
    except Exception as e:
        logger.debug("Could not persist image context: %s", e)


def load_image_context() -> dict:
    """Load persisted last uploaded / generated image paths (only existing image files)."""
    try:
        if not _IMAGE_CONTEXT_FILE.exists():
            return {}
        raw = json.loads(_IMAGE_CONTEXT_FILE.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
        out = {}
        for key in ("last_uploaded_image", "last_generated_image"):
            val = raw.get(key)
            if isinstance(val, str) and val and os.path.exists(val) and is_image_file(val):
                out[key] = val
        if isinstance(raw.get("updated_at"), (int, float)):
            out["updated_at"] = float(raw["updated_at"])
        return out
    except Exception:
        return {}


def has_recent_image_context(max_age_seconds: float = 86400.0) -> bool:
    """Return True if an uploaded or generated image was recorded recently (default 24h)."""
    import time as _time

    ctx = load_image_context()
    if not (ctx.get("last_uploaded_image") or ctx.get("last_generated_image")):
        return False
    updated_at = ctx.get("updated_at")
    if isinstance(updated_at, (int, float)):
        return (_time.time() - float(updated_at)) <= max_age_seconds
    return True


def image_to_base64(image_path: str, max_side: int = 1280) -> Optional[str]:
    """Convert an image file to base64 string, downscaling oversized images to avoid API token limits."""
    try:
        try:
            from PIL import Image
            import io

            with Image.open(image_path) as im:
                w, h = im.size
                if max(w, h) > max_side or os.path.getsize(image_path) > 1_500_000:
                    im = im.convert("RGB")
                    im.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
                    buf = io.BytesIO()
                    im.save(buf, format="JPEG", quality=88)
                    return base64.b64encode(buf.getvalue()).decode("utf-8")
        except Exception:
            pass
        with open(image_path, 'rb') as image_file:
            image_data = image_file.read()
            base64_data = base64.b64encode(image_data).decode('utf-8')
            return base64_data
    except Exception as e:
        logger.error(f"Error converting image to base64: {e}")
        return None


def resolve_output_path(output_path: Optional[str] = None, prompt: str = "", output_format: str = "png") -> str:
    """Resolve the output path for saving the generated image.
    
    Args:
        output_path: Where to save the image (folder name or full path)
        prompt: The prompt used to generate the image (for filename)
        output_format: File extension (png, jpg, svg, etc.)
    """
    from distr.core.settings import resolve_folder_path
    
    # Ensure format doesn't have a leading dot
    output_format = output_format.lstrip('.')
    
    if output_path:
        # Check if it's a folder reference
        if output_path.lower() in ['my desktop', 'desktop', 'my documents', 'documents', 'my downloads', 'downloads']:
            folder_path = resolve_folder_path(output_path)
            # Generate filename from prompt
            safe_prompt = "".join(c for c in prompt[:50] if c.isalnum() or c in (' ', '-', '_')).strip()
            safe_prompt = safe_prompt.replace(' ', '_')
            if not safe_prompt:
                safe_prompt = "generated_image"
            filename = f"{safe_prompt}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.{output_format}"
            return os.path.join(folder_path, filename)
        else:
            # Assume it's a full path
            if os.path.isdir(output_path):
                # If it's a directory, add filename
                safe_prompt = "".join(c for c in prompt[:50] if c.isalnum() or c in (' ', '-', '_')).strip()
                safe_prompt = safe_prompt.replace(' ', '_')
                if not safe_prompt:
                    safe_prompt = "generated_image"
                filename = f"{safe_prompt}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.{output_format}"
                return os.path.join(output_path, filename)
            else:
                # Full file path
                return output_path
    else:
        # Default to desktop
        desktop_path = resolve_folder_path("my desktop")
        safe_prompt = "".join(c for c in prompt[:50] if c.isalnum() or c in (' ', '-', '_')).strip()
        safe_prompt = safe_prompt.replace(' ', '_')
        if not safe_prompt:
            safe_prompt = "generated_image"
        filename = f"{safe_prompt}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.{output_format}"
        return os.path.join(desktop_path, filename)


def save_base64_image(base64_data: str, output_path: str) -> bool:
    """Save a base64-encoded image to a file."""
    try:
        # Decode base64
        image_data = base64.b64decode(base64_data)
        
        # Ensure directory exists
        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        
        # Write image
        with open(output_path, 'wb') as f:
            f.write(image_data)
        
        logger.info(f"Image saved to: {output_path}")
        return True
    except Exception as e:
        logger.error(f"Error saving image: {e}")
        return False


class ImageGeneratorTool(BaseTool):
    """
    Tool to generate images using image generation LLMs.
    
    When called, this tool:
    1. Gets the Image LLM provider and model from settings
    2. Generates an image from the prompt (optionally using reference images)
    3. Saves the image to the specified location (or desktop by default)
    4. Returns the file path of the generated image
    """
    
    name: str = "image_generator"
    description: str = (
        "🎨 USE THIS TOOL when the user wants to create, generate, or make an image. "
        "This tool can generate images from text descriptions and optionally use dropped images as reference. "
        "Examples: 'create an image about X', 'generate an image of Y', 'make a picture of Z', "
        "'create an image using the images I dropped as reference', 'generate an image and put it on my desktop', "
        "'create an SVG icon that looks like X', 'move the file to my downloads folder'. "
        "The tool automatically saves generated images to your desktop unless you specify a different location. "
        "Note: SVG requests will generate PNG images (most APIs don't support true vector SVG generation)."
    )
    args_schema: type[BaseModel] = ImageGeneratorInput
    
    # Class variable for storing the last generated image path (accessible cross-thread)
    _last_generated_image: Optional[str] = None
    
    _event_queue = None

    def __init__(self, llm_service=None, event_queue=None, **kwargs):
        super().__init__(**kwargs)
        self._llm_service = llm_service
        if event_queue is None and llm_service is not None:
            event_queue = getattr(llm_service, "event_queue", None)
        self._event_queue = event_queue
        self._last_error = None  # Store last error message for user-friendly reporting
        self._last_status_code = None
        self._last_cost_usd = None
        self._last_result = None

    def _record_code_error(self, exc):
        if isinstance(exc, CODE_ERRORS):
            message = code_error_message("Image generation", exc)
            self._code_error = message
            self._last_error = message
    
    def _resolve_image_provider_candidates(self) -> list[tuple[str, str]]:
        """Return prioritized (provider, model) candidates from configured settings.

        Always puts the user's explicit Image LLM setting first, then appends
        configured fallback providers (OpenRouter, Kie.ai, Pixazo, OpenAI) so
        image generation still works even if the image slot is unset or a
        provider returns an error.
        """
        candidates: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()

        def _add(provider: str, model: str) -> None:
            p = (provider or "").strip()
            m = (model or "").strip()
            if not p or not m:
                return
            key = (p.lower(), m.lower())
            if key not in seen:
                seen.add(key)
                candidates.append((p, m))

        try:
            from distr.core.settings import load_settings_from_db
            from distr.core.third_party_keys import kie_api_key, pixazo_api_key

            settings = load_settings_from_db() or {}
            explicit_provider = (settings.get("image_llm_provider") or "").strip()
            explicit_model = (settings.get("image_llm_model") or "").strip()
            if explicit_provider and explicit_model:
                _add(explicit_provider, explicit_model)

            if (settings.get("openrouter_key") or "").strip():
                _add("openrouter", "google/gemini-nano-banana-3")
                _add("openrouter", "google/gemini-3.1-flash-image")
            if bool(settings.get("kie_enabled", True)) and kie_api_key():
                _add("kie", "flux-2/pro-text-to-image")
            if bool(settings.get("pixazo_enabled", True)) and pixazo_api_key():
                _add("pixazo", "flux-schnell")
            if bool(settings.get("openai_enabled", False)) and (settings.get("openai_key") or "").strip():
                _add("openai", "gpt-image-1")
        except Exception as e:
            logger.warning("ImageGeneratorTool: Error resolving image LLM candidates: %s", e)

        return candidates

    def _get_image_llm_config(self) -> tuple[Optional[str], Optional[str]]:
        """Get Image LLM provider and model from settings (with configured fallback)."""
        candidates = self._resolve_image_provider_candidates()
        if candidates:
            provider, model = candidates[0]
            logger.info(
                "ImageGeneratorTool: Resolved Image LLM - Provider: %s, Model: %s",
                provider,
                model,
            )
            return (provider, model)
        logger.warning("ImageGeneratorTool: No image generation provider/model configured")
        return (None, None)
    
    def _generate_with_openai(
        self,
        prompt: str,
        model: str,
        reference_images: Optional[List[str]] = None,
        style: Optional[str] = None,
    ) -> Optional[str]:
        """Generate image using the selected OpenAI image model."""
        try:
            from openai import OpenAI
            from distr.core.settings import load_settings_from_db
            
            settings = load_settings_from_db()
            openai_key = settings.get('openai_key', '')
            if not openai_key:
                return None
            
            client = OpenAI(api_key=openai_key)
            
            # Enhance prompt with style if provided
            enhanced_prompt = prompt
            if style:
                enhanced_prompt = f"{prompt}, {style} style"
            
            # For image-to-image, we'd need to use the images API with reference images
            # DALL-E 3 doesn't support image-to-image directly, but we can include reference in prompt
            if reference_images:
                enhanced_prompt = f"{enhanced_prompt}. Use the provided reference images as inspiration for style, composition, and elements."
                # Note: DALL-E 3 doesn't support direct image input, so we describe the reference
                # For true image-to-image, would need DALL-E 2 or other models
            
            model_id = (model or "").strip()
            if not model_id:
                # Never silently substitute a model the user did not choose.
                raise ValueError(
                    "No image model configured. Set the Image provider and model in Settings \u2192 LLMs."
                )
            logger.info(f"Generating image with OpenAI {model_id}: {enhanced_prompt[:100]}...")

            gen_kwargs = {
                "model": model_id,
                "prompt": enhanced_prompt,
                "n": 1,
                "size": "1024x1024",
            }
            if model_id.lower().startswith("gpt-image"):
                gen_kwargs["quality"] = "medium"
            else:
                gen_kwargs["quality"] = "standard"
                gen_kwargs["response_format"] = "b64_json"
            response = client.images.generate(**gen_kwargs)
            
            if response.data and len(response.data) > 0:
                image_b64 = response.data[0].b64_json
                return image_b64
            
            return None
        except Exception as e:
            logger.error(f"Error generating image with OpenAI: {e}")
            status = getattr(e, "status_code", None) or getattr(
                getattr(e, "response", None), "status_code", None
            )
            if status is not None:
                self._last_status_code = status
            self._last_error = str(e)
            self._record_code_error(e)
            return None
    
    def _generate_with_ollama(self, prompt: str, model: str, reference_images: Optional[List[str]] = None, style: Optional[str] = None) -> Optional[str]:
        """Generate image using Ollama image models."""
        try:
            import requests
            from distr.core.settings import load_settings_from_db
            
            settings = load_settings_from_db()
            ollama_url = settings.get('ollama_url', 'http://localhost:11434/')
            if not ollama_url.endswith('/'):
                ollama_url += '/'
            
            # Enhance prompt with style if provided
            enhanced_prompt = prompt
            if style:
                enhanced_prompt = f"{prompt}, {style} style"
            
            # For image-to-image with Ollama, we need to send reference images
            # Check if model supports image input (e.g., flux, stable-diffusion variants)
            if reference_images and len(reference_images) > 0:
                # Convert reference images to base64
                ref_images_b64 = []
                for ref_img in reference_images:
                    b64 = image_to_base64(ref_img)
                    if b64:
                        ref_images_b64.append(b64)
                
                if ref_images_b64:
                    enhanced_prompt = f"{enhanced_prompt}. Use these reference images: {', '.join([os.path.basename(img) for img in reference_images])}"
                    # Note: Ollama's image generation API may vary by model
                    # Some models support image input, others don't
            
            logger.info(f"Generating image with Ollama {model}: {enhanced_prompt[:100]}...")
            
            # Call Ollama generate endpoint
            # Note: Ollama image generation endpoint may be different - check model capabilities
            response = requests.post(
                f"{ollama_url}api/generate",
                json={
                    "model": model,
                    "prompt": enhanced_prompt,
                    "stream": False
                },
                timeout=120
            )
            
            if response.status_code == 200:
                result = response.json()
                # Ollama image models return base64 or URL - adjust based on actual response
                if 'image' in result:
                    return result['image']
                elif 'response' in result:
                    # Some models return base64 in response
                    return result['response']
            
            return None
        except Exception as e:
            logger.error(f"Error generating image with Ollama: {e}")
            self._record_code_error(e)
            return None
    
    def _generate_with_openrouter_images_endpoint(
        self,
        prompt: str,
        model: str,
        openrouter_key: str,
        reference_images: Optional[List[str]] = None,
    ) -> Optional[str]:
        """Generate or edit an image using OpenRouter's native POST /api/v1/images endpoint."""
        try:
            import requests
            import mimetypes

            payload: dict = {"model": model, "prompt": prompt}
            if reference_images:
                refs = []
                for ref_img in reference_images:
                    b64 = image_to_base64(ref_img)
                    if b64:
                        mime_type, _ = mimetypes.guess_type(ref_img)
                        if not mime_type or not mime_type.startswith("image/"):
                            mime_type = "image/jpeg"
                        refs.append(f"data:{mime_type};base64,{b64}")
                if refs:
                    payload["input_references"] = refs

            resp = requests.post(
                "https://openrouter.ai/api/v1/images",
                headers={
                    "Authorization": f"Bearer {openrouter_key}",
                    "Content-Type": "application/json",
                    "HTTP-Referer": "https://decisionsai.app",
                    "X-Title": "DecisionsAI",
                },
                json=payload,
                timeout=120,
            )
            if resp.status_code != 200:
                self._last_status_code = resp.status_code
                if is_terminating_billing_code(resp.status_code):
                    self._last_error = "OpenRouter balance below $1 for image output"
                    logger.warning(
                        "OpenRouter /api/v1/images billing code %s for %s; not retrying",
                        resp.status_code,
                        model,
                    )
                    return None
                detail = ""
                try:
                    body = resp.json()
                    err = body.get("error") if isinstance(body, dict) else None
                    if isinstance(err, dict):
                        detail = str(err.get("message") or "")
                    elif err:
                        detail = str(err)
                except Exception:
                    detail = (getattr(resp, "text", "") or "")[:200]
                self._last_error = f"OpenRouter /api/v1/images HTTP {resp.status_code}"
                if detail:
                    self._last_error += f": {detail}"
                logger.debug(
                    "OpenRouter /api/v1/images returned HTTP %s for %s: %s",
                    resp.status_code,
                    model,
                    detail,
                )
                return None
            data = resp.json()
            usage = data.get("usage") if isinstance(data, dict) else None
            if isinstance(usage, dict) and isinstance(usage.get("cost"), (int, float)):
                self._last_cost_usd = float(usage["cost"])
            items = data.get("data") or data.get("images") or []
            if isinstance(items, list) and items:
                first = items[0]
                if isinstance(first, dict):
                    if first.get("b64_json"):
                        return str(first["b64_json"])
                    url = str(first.get("url") or (first.get("image_url") or {}).get("url") or "")
                    if url.startswith("data:") and ";base64," in url:
                        return url.split(";base64,", 1)[1]
            return None
        except Exception as exc:
            logger.debug("OpenRouter /api/v1/images fallback failed for %s: %s", model, exc)
            self._last_error = f"OpenRouter /api/v1/images request failed: {exc}"
            self._record_code_error(exc)
            return None

    def _generate_with_openrouter(self, prompt: str, model: str, reference_images: Optional[List[str]] = None, style: Optional[str] = None) -> Optional[str]:
        """Generate image using OpenRouter chat/completions with modalities.
        
        Per OpenRouter docs: https://openrouter.ai/docs/guides/overview/multimodal/image-generation
        - Use /api/v1/chat/completions endpoint (NOT /api/v1/images/generations)
        - Include "modalities": ["image", "text"] in request
        - Images returned in message.images[].image_url.url as base64 data URLs
        """
        try:
            import requests
            from distr.core.settings import load_settings_from_db
            
            settings = load_settings_from_db()
            openrouter_key = settings.get('openrouter_key', '')
            if not openrouter_key:
                logger.error("OpenRouter image generation failed: API key not configured in settings")
                return None
            
            # Enhance prompt with style if provided
            enhanced_prompt = prompt
            if style:
                enhanced_prompt = f"{prompt}, {style} style"
            
            # Build message content - can include reference images
            message_content = enhanced_prompt
            if reference_images and len(reference_images) > 0:
                # For image-to-image, include reference images in the message
                content_parts = [{"type": "text", "text": enhanced_prompt}]
                for ref_img in reference_images:
                    b64 = image_to_base64(ref_img)
                    if b64:
                        import mimetypes
                        mime_type, _ = mimetypes.guess_type(ref_img)
                        if not mime_type or not mime_type.startswith('image/'):
                            mime_type = 'image/jpeg'
                        content_parts.append({
                            "type": "image_url",
                            "image_url": {"url": f"data:{mime_type};base64,{b64}"}
                        })
                message_content = content_parts
            
            logger.info(f"Generating image with OpenRouter {model}: {enhanced_prompt[:100]}...")
            
            # Build request payload per OpenRouter docs
            # Only include simple text content - no reference images unless explicitly provided
            payload = {
                "model": model,
                "messages": [
                    {
                        "role": "user",
                        "content": message_content
                    }
                ],
                "modalities": ["image", "text"]  # Required for image generation
            }
            
            # Add image_config for aspect ratio (optional, for Gemini models)
            if 'gemini' in model.lower():
                payload["image_config"] = {
                    "aspect_ratio": "1:1",
                    "image_size": "1K"
                }
            
            # Log payload size and image fingerprints for debugging (never the image bytes)
            payload_json = json.dumps(payload)
            payload_size = len(payload_json)
            has_images = isinstance(message_content, list) and any(p.get('type') == 'image_url' for p in message_content)
            sent_image_sha256 = []
            if isinstance(message_content, list):
                for part in message_content:
                    if not isinstance(part, dict) or part.get('type') != 'image_url':
                        continue
                    url = (part.get('image_url') or {}).get('url') or ''
                    if ';base64,' in url:
                        b64 = url.split(';base64,', 1)[1]
                        sent_image_sha256.append(hashlib.sha256(b64.encode('utf-8')).hexdigest())
            image_hash_log = ','.join(sent_image_sha256) if sent_image_sha256 else 'none'
            
            logger.info(f"IMAGE: Calling OpenRouter chat/completions")
            logger.info(f"IMAGE: Model: {model}")
            logger.info(f"IMAGE: Payload size: {payload_size} bytes, Has reference images: {has_images}")
            logger.info(
                f"OpenRouter request: model={model}, payload_size={payload_size}, "
                f"has_images={has_images}, image_sha256={image_hash_log}"
            )
            
            response = requests.post(
                "https://openrouter.ai/api/v1/chat/completions",  # Correct endpoint
                headers={
                    "Authorization": f"Bearer {openrouter_key}",
                    "Content-Type": "application/json",
                    "HTTP-Referer": "https://decisionsai.app",  # Optional but recommended
                    "X-Title": "DecisionsAI"  # Optional but recommended
                },
                json=payload,
                timeout=120
            )
            
            if response.status_code == 200:
                result = response.json()
                logger.debug(f"OpenRouter response: {json.dumps(result, indent=2)[:1000]}")
                
                # Extract image from response per OpenRouter format
                # Images are in choices[0].message.images[].image_url.url
                if 'choices' in result and len(result['choices']) > 0:
                    message = result['choices'][0].get('message', {})
                    images = message.get('images', [])
                    
                    if images and len(images) > 0:
                        image_url = images[0].get('image_url', {}).get('url', '')
                        if image_url.startswith('data:'):
                            # Extract base64 from data URL (data:image/png;base64,...)
                            if ';base64,' in image_url:
                                base64_data = image_url.split(';base64,')[1]
                                usage = result.get('usage') if isinstance(result, dict) else None
                                cost = usage.get('cost') if isinstance(usage, dict) else None
                                if isinstance(cost, (int, float)):
                                    self._last_cost_usd = float(cost)
                                logger.info(f"OpenRouter image generation successful: model={model}, cost={cost}")
                                return base64_data
                            else:
                                logger.error(f"OpenRouter: Unexpected image URL format: {image_url[:100]}")
                        else:
                            logger.error(f"OpenRouter: Image URL is not a data URL: {image_url[:100]}")
                    else:
                        # Check if there's text content indicating why no image
                        content = message.get('content', '')
                        logger.warning(f"OpenRouter: No images in response. Content: {content[:200]}")
                        self._last_error = f"Model {model} did not generate an image. Response: {content[:200]}"
                else:
                    logger.error(f"OpenRouter: Response missing 'choices' field. Response: {result}")
                    self._last_error = f"Unexpected response format from OpenRouter"
                
                # Fall back to OpenRouter's dedicated POST /api/v1/images endpoint
                # for image-native models that do not return images on chat/completions.
                fallback_b64 = self._generate_with_openrouter_images_endpoint(
                    enhanced_prompt, model, openrouter_key, reference_images=reference_images
                )
                if fallback_b64:
                    return fallback_b64
                return None
            else:
                self._last_status_code = response.status_code
                if is_terminating_billing_code(response.status_code):
                    self._last_error = "OpenRouter balance below $1 for image output"
                    logger.warning(
                        "OpenRouter chat/completions billing code %s for %s; not retrying or falling back to /api/v1/images",
                        response.status_code,
                        model,
                    )
                    return None
                if response.status_code in (400, 404, 422):
                    fallback_b64 = self._generate_with_openrouter_images_endpoint(
                        enhanced_prompt, model, openrouter_key, reference_images=reference_images
                    )
                    if fallback_b64:
                        return fallback_b64
                # Log detailed error information
                error_details = f"Status: {response.status_code}"
                error_message_for_user = None
                try:
                    error_body = response.json()
                    error_details += f", Response: {error_body}"
                    if 'error' in error_body:
                        error_msg = error_body.get('error', {})
                        if isinstance(error_msg, dict):
                            error_details += f", Error message: {error_msg.get('message', 'Unknown error')}"
                            error_message_for_user = error_msg.get('message', 'Unknown error')
                        else:
                            error_details += f", Error: {error_msg}"
                            error_message_for_user = str(error_msg)
                except (json.JSONDecodeError, ValueError, KeyError):
                    error_details += f", Response text: {response.text[:500]}"
                    error_message_for_user = response.text[:200] if response.text else f"HTTP {response.status_code}"
                
                logger.error(f"OpenRouter image generation failed: {error_details}")
                
                # Store error message for user-friendly reporting
                if response.status_code == 400:
                    self._last_error = f"HTTP 400 Bad Request - The model ({model}) may not support image generation. Check that it has 'image' in output_modalities. Error: {error_message_for_user}"
                elif response.status_code == 402:
                    self._last_error = "OpenRouter balance below $1 for image output"
                elif response.status_code == 401:
                    self._last_error = f"HTTP 401 Unauthorized - Invalid OpenRouter API key. Please check your API key in settings."
                elif response.status_code == 413:
                    self._last_error = f"HTTP 413 Payload Too Large - The request was too big. This can happen if reference images are included. Try without reference images."
                elif response.status_code == 429:
                    self._last_error = f"HTTP 429 Rate Limited - Too many requests. Please wait a moment and try again."
                elif response.status_code == 404:
                    self._last_error = f"HTTP 404 Not Found - Model '{model}' not found. Try 'google/gemini-2.5-flash-image-preview' or 'black-forest-labs/flux.2-pro'."
                elif error_message_for_user:
                    self._last_error = f"HTTP {response.status_code}: {error_message_for_user}"
                else:
                    self._last_error = f"HTTP {response.status_code} - {error_details}"
                
                return None
        except requests.exceptions.Timeout:
            logger.error(f"OpenRouter image generation failed: Request timeout after 120 seconds (model: {model})")
            self._last_error = f"Request timeout after 120 seconds. Image generation can be slow - try again."
            return None
        except requests.exceptions.RequestException as e:
            logger.error(f"OpenRouter image generation failed: Network/request error - {type(e).__name__}: {str(e)}", exc_info=True)
            self._last_error = f"Network error: {str(e)}"
            return None
        except Exception as e:
            logger.error(f"OpenRouter image generation failed: Unexpected error - {type(e).__name__}: {str(e)}", exc_info=True)
            self._last_error = f"Unexpected error: {str(e)}"
            self._record_code_error(e)
            return None
    
    def _generate_with_anthropic(self, prompt: str, reference_images: Optional[List[str]] = None, style: Optional[str] = None) -> Optional[str]:
        """Generate image using Anthropic - Note: Anthropic doesn't support image generation."""
        # Anthropic doesn't have an image generation API
        # They only support vision (image analysis), not image generation
        logger.warning("Anthropic doesn't support image generation - only vision (image analysis)")
        return None
    
    def _generate_with_pixazo(self, prompt: str, model: str, style: Optional[str] = None) -> Optional[str]:
        """Generate image via Pixazo gateway (async job + poll)."""
        try:
            from distr.core.third_party_keys import pixazo_api_key
            from distr.core.pixazo_client import download_url_to_bytes, pixazo_generate_media_urls

            api_key = pixazo_api_key()
            if not api_key:
                self._last_error = "Pixazo API key not configured. Add it in Settings → API Keys."
                return None

            enhanced = f"{prompt}, {style} style" if style else prompt
            urls = pixazo_generate_media_urls(api_key, model, enhanced, timeout_sec=180)
            if not urls:
                return None
            data = download_url_to_bytes(urls[0])
            return base64.b64encode(data).decode("utf-8")
        except Exception as e:
            logger.error("Error generating image with Pixazo: %s", e)
            status = getattr(getattr(e, "response", None), "status_code", None)
            if status is not None:
                self._last_status_code = status
            self._last_error = str(e)
            self._record_code_error(e)
            return None

    @staticmethod
    def _kie_model_accepts_reference(model: str) -> bool:
        """True when this Kie.ai model can take an input image."""
        m = (model or "").strip().lower()
        if not m or "text-to-image" in m:
            return False
        if any(token in m for token in ("edit", "image-to-image", "kontext")):
            return True
        return m in {
            "nano-banana-pro",
            "nano-banana-2",
            "nano-banana-2-lite",
            "nano-banana-2-1",
            "nano-banana-3",
        }

    @staticmethod
    def _kie_reference_field(model: str) -> str:
        """Kie.ai edit models name the input-image list differently."""
        m = (model or "").strip().lower()
        if m in {
            "nano-banana-pro",
            "nano-banana-2",
            "nano-banana-2-lite",
            "nano-banana-2-1",
            "nano-banana-3",
        }:
            return "image_input"
        return "image_urls"

    def _generate_with_kie(
        self,
        prompt: str,
        model: str,
        style: Optional[str] = None,
        reference_images: Optional[List[str]] = None,
    ) -> Optional[str]:
        """Generate image using any configured Kie.ai image model.

        When reference_images are given, upload them and call an edit model.
        Never send an edit to a text-to-image Kie model.
        """
        try:
            import requests
            import time
            from distr.core.third_party_keys import kie_api_key
            from distr.gui.utils.get_kie_models import kie_generate_media_url

            api_key = kie_api_key()
            if not api_key:
                self._last_error = "Kie.ai API key not configured. Add it in Settings -> Third Party Vendors."
                return None
            enhanced = f"{prompt}, {style} style" if style else prompt
            if reference_images:
                if not self._kie_model_accepts_reference(model):
                    self._last_error = f"Kie.ai edit failed: {model} does not accept a reference image"
                    return None
                from pathlib import Path as _Path
                from distr.core.planning.gen_models import _kie_upload

                urls = [_kie_upload(api_key, _Path(path)) for path in reference_images]
                field = self._kie_reference_field(model)
                payload = {
                    "model": model,
                    "input": {
                        "prompt": enhanced,
                        field: urls,
                        "output_format": "png",
                        "aspect_ratio": "1:1",
                    },
                }
                headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
                logger.info("ImageGenerator: Kie.ai edit %s with %d reference image(s) in %s", model, len(urls), field)
                create = requests.post(
                    "https://api.kie.ai/api/v1/jobs/createTask",
                    headers=headers,
                    json=payload,
                    timeout=30,
                )
                create.raise_for_status()
                body = create.json()
                if body.get("code") != 200:
                    code = body.get("code")
                    if is_terminating_billing_code(code):
                        self._last_status_code = 402
                        self._last_error = (
                            "Kie.ai edit failed: billing limit (code 402): "
                            f"{body.get('msg') or 'insufficient balance'}"
                        )
                        logger.warning("Kie.ai createTask business code 402 for %s; not retrying", model)
                        return None
                    self._last_error = f"Kie.ai edit failed: {body.get('msg') or code}"
                    return None
                task_id = str((body.get("data") or {}).get("taskId") or "").strip()
                if not task_id:
                    self._last_error = "Kie.ai edit failed: createTask returned no taskId"
                    return None
                deadline = time.monotonic() + 240
                url = ""
                while time.monotonic() < deadline:
                    poll = requests.get(
                        "https://api.kie.ai/api/v1/jobs/recordInfo",
                        params={"taskId": task_id},
                        headers={"Authorization": f"Bearer {api_key}"},
                        timeout=20,
                    )
                    poll.raise_for_status()
                    pdata = poll.json()
                    if pdata.get("code") != 200:
                        code = pdata.get("code")
                        if is_terminating_billing_code(code):
                            self._last_status_code = 402
                            self._last_error = (
                                "Kie.ai edit failed: billing limit (code 402): "
                                f"{pdata.get('msg') or 'insufficient balance'}"
                            )
                            logger.warning("Kie.ai recordInfo business code 402 for %s; not retrying", model)
                            return None
                        self._last_error = f"Kie.ai edit failed: {pdata.get('msg') or code}"
                        return None
                    info = pdata.get("data") or {}
                    state = str(info.get("state") or "").strip().lower()
                    if state == "success":
                        raw_res = info.get("resultJson") or info.get("result") or "{}"
                        parsed = json.loads(raw_res) if isinstance(raw_res, str) else (raw_res or {})
                        found = parsed.get("resultUrls") or parsed.get("urls") or []
                        if isinstance(found, list) and found:
                            url = str(found[0])
                        elif isinstance(parsed.get("url"), str):
                            url = parsed["url"]
                        break
                    if state in {"fail", "failed", "error"}:
                        self._last_error = f"Kie.ai edit failed: {info.get('failMsg') or info.get('failCode') or state}"
                        return None
                    time.sleep(3.0)
                if not url:
                    self._last_error = self._last_error or "Kie.ai edit failed: timed out or returned no image"
                    return None
            else:
                try:
                    url = kie_generate_media_url(api_key, model, enhanced, kind="image", timeout_sec=240)
                except Exception as kie_exc:
                    message = str(kie_exc)
                    lowered = message.lower()
                    if (
                        "402" in message
                        or "insufficient balance" in lowered
                        or "balance below" in lowered
                    ):
                        self._last_status_code = 402
                        self._last_error = f"Kie.ai billing limit: {message}"
                        logger.warning("Kie.ai business code 402 for %s; not retrying", model)
                        return None
                    raise
            resp = requests.get(url, timeout=120)
            resp.raise_for_status()
            return base64.b64encode(resp.content).decode("utf-8")
        except Exception as e:
            logger.error("Error generating image with Kie.ai: %s", e)
            status = getattr(getattr(e, "response", None), "status_code", None)
            if status is not None:
                self._last_status_code = status
            if is_terminating_billing_code(status):
                self._last_error = f"Kie.ai billing limit (HTTP {status}): {e}"
            else:
                self._last_error = f"Kie.ai edit failed: {e}" if reference_images else str(e)
            self._record_code_error(e)
            return None

    @report_image_code_errors("Image generation")
    def _run(self, prompt: str = "", output_path: Optional[str] = None, reference_images: Optional[str] = None, style: Optional[str] = None, **kwargs) -> str:
        """
        Generate an image based on the prompt.
        
        Args:
            prompt: Description of the image to generate
            output_path: Where to save the image (defaults to desktop)
            reference_images: Comma-separated list of image paths, or None to use dropped images
            style: Optional style for the image
            **kwargs: Additional arguments
        """
        # Never expose a previous run's outcome when this run exits before a provider attempt.
        self._last_error = None
        self._last_status_code = None
        self._last_cost_usd = None
        self._last_result = None

        if not prompt:
            return "Error: No prompt provided. Please describe what image you want to generate."

        # During interactive live agent turns (when event_queue is wired and not already
        # executing inside a background worker), enqueue heavy image generation so the
        # agent responds immediately and never stalls in 'thinking'.
        attached_image = get_turn_attached_image(self, kwargs)
        event_queue = getattr(self, "_event_queue", None)
        service = getattr(self, "_llm_service", None) or bound_image_service(self)
        if event_queue is None:
            bound_service = bound_image_service(self)
            if bound_service is not None:
                event_queue = getattr(bound_service, "event_queue", None)
        if event_queue is not None and not kwargs.get("_sync_execution"):
            import threading
            from distr.core.agent.job_queue import get_agent_job_queue

            last_user = str(kwargs.get("last_user_message") or "")
            is_tg = bool(
                getattr(threading.current_thread(), "telegram_request", False)
                or (service and getattr(service, "_is_telegram_request", False))
            )
            deliver_tg = is_tg or ("telegram" in last_user.lower())
            chat_id = None
            if service and getattr(service, "chat_manager", None):
                try:
                    chat_id = service.chat_manager.get_current_chat()
                except Exception:
                    chat_id = None

            short_title = f"Image: {prompt.strip()[:56]}"
            if len(prompt.strip()) > 56:
                short_title += "…"

            def _do_generate() -> dict:
                res_text = self._run(
                    prompt=prompt,
                    output_path=output_path,
                    reference_images=reference_images,
                    style=style,
                    _sync_execution=True,
                    _turn_image_snapshot=(attached_image,),
                )
                if res_text.startswith("Error:"):
                    return {"success": False, "error": res_text}
                saved_path = ImageGeneratorTool._last_generated_image or ""
                if not saved_path and "saved to:" in res_text:
                    saved_path = res_text.split("saved to:", 1)[1].splitlines()[0].strip()
                return {
                    "success": True,
                    "output_path": saved_path,
                    "summary": res_text.splitlines()[0],
                }

            job = get_agent_job_queue().enqueue(
                short_title,
                _do_generate,
                kind="image",
                chat_id=chat_id,
                deliver_to_telegram=deliver_tg,
                event_queue=event_queue,
            )
            dest_note = " and will send it to Telegram automatically" if deliver_tg else ""
            return (
                f"Queued image generation job (#{job.job_id}) in the background{dest_note}. "
                "Let the user know it is queued and keep the conversation open — they will be notified as soon as it finishes."
            )
        
        # Get Image LLM configuration (primary + configured fallbacks)
        candidates = self._resolve_image_provider_candidates()
        if not candidates:
            return "Error: Image LLM not configured. Please set an Image LLM provider/model or add an OpenRouter, Kie.ai, or Pixazo API key in Settings."
        image_provider, image_model = candidates[0]
        
        logger.info(f"ImageGenerator: Using Image LLM - Provider: {image_provider}, Model: {image_model}")
        
        # Get reference images - ONLY if explicitly provided or user asks to use/edit/regenerate reference
        ref_images = []
        self._code_error = None
        prompt_lower = prompt.lower()
        wants_reference = any(
            word in prompt_lower
            for word in (
                'reference',
                'based on',
                'like this',
                'similar to',
                'use the image',
                'use this image',
                'using the image',
                'regenerate',
                're-generate',
                'rerender',
                're-render',
                'redesign',
                're-design',
                'reimagine',
                'edit this',
                'modify this',
                'transform this',
                'keep everything',
                'just make those',
                'make those mod',
                'above here',
                'previous',
                'original',
            )
        )
        
        if attached_image:
            ref_images = [attached_image]
            logger.info("ImageGenerator: Using current turn's attached image: %s", attached_image)
        elif reference_images:
            # Parse comma-separated list - explicitly provided
            ref_images = [img.strip() for img in reference_images.split(',') if img.strip()]
            logger.info(f"Using {len(ref_images)} explicitly provided reference image(s)")
        elif wants_reference or (has_recent_image_context() and "from scratch" not in prompt_lower):
            # Check active uploaded/Telegram image, last generated image, and persisted image context (cap to 2)
            persisted = load_image_context()
            ordered_candidates = []
            for attr in ("_current_uploaded_image_path", "_last_uploaded_image_path"):
                candidate_path = getattr(self._llm_service, attr, None) if self._llm_service else None
                if candidate_path:
                    ordered_candidates.append(candidate_path)
            if ImageGeneratorTool._last_generated_image:
                ordered_candidates.append(ImageGeneratorTool._last_generated_image)
            if persisted.get("last_generated_image"):
                ordered_candidates.append(persisted["last_generated_image"])
            if persisted.get("last_uploaded_image"):
                ordered_candidates.append(persisted["last_uploaded_image"])

            seen_refs = set()
            for candidate_path in ordered_candidates:
                if candidate_path and candidate_path not in seen_refs and os.path.exists(candidate_path) and is_image_file(candidate_path):
                    seen_refs.add(candidate_path)
                    ref_images.append(candidate_path)
                    if len(ref_images) >= 2:
                        break
            if ref_images:
                logger.info("Using %d active/persisted reference image(s): %s", len(ref_images), ref_images)
            else:
                dropped_images = get_dropped_images()
                if dropped_images:
                    ref_images = dropped_images[-2:]
                    logger.info(f"Using {len(ref_images)} dropped image(s) as reference (user requested)")
                else:
                    logger.info("User requested reference but no uploaded, generated, or dropped images found")
        
        # Validate reference images exist
        valid_ref_images = []
        for img_path in ref_images:
            if os.path.exists(img_path) and is_image_file(img_path):
                valid_ref_images.append(img_path)
            else:
                logger.warning(f"Reference image not found or not an image: {img_path}")
        
        # Check if SVG is requested (note: image APIs generate raster PNG images, never write PNG bytes as .svg)
        prompt_lower = prompt.lower()
        is_svg_request = "svg" in prompt_lower or ("icon" in prompt_lower and "svg" in prompt_lower)
        output_format = "png"
        
        # Generate image based on provider
        # Note: OpenRouter models like google/gemini-2.5-flash-image ARE image generation models
        # when used with modalities: ["image", "text"] - don't confuse with vision/analysis models
        from distr.core.chat import provider_slug

        image_b64 = None
        provider_key = provider_slug(image_provider)
        edit_request = bool(valid_ref_images)
        failures: List[str] = []
        attempted_edit = False
        total_attempts = 0
        total_cost = 0.0
        last_retryable = False
        attempted_targets = set()
        billing_blocked_providers = set()
        billing_code = None
        for cand_provider, cand_model in candidates:
            cand_key = provider_slug(cand_provider)
            if cand_key in billing_blocked_providers:
                logger.info(
                    "ImageGenerator: Skipping %s/%s; provider already returned a terminating billing code",
                    cand_provider,
                    cand_model,
                )
                continue
            if edit_request:
                # An edit may only use a provider that actually receives the reference image.
                if cand_key == "kie" and not self._kie_model_accepts_reference(cand_model):
                    logger.info(
                        "ImageGenerator: Routing edit from Kie.ai %s to google/nano-banana-edit",
                        cand_model,
                    )
                    cand_model = "google/nano-banana-edit"
                elif cand_key != "openrouter" and cand_key != "kie":
                    logger.info(
                        "ImageGenerator: Skipping %s/%s for edit; it does not accept a reference image",
                        cand_provider,
                        cand_model,
                    )
                    continue
                attempted_edit = True
            elif cand_key == "pixazo" and valid_ref_images:
                # Pixazo text-to-image does not support reference images; try other candidates first
                continue
            if cand_key == "anthropic":
                continue
            if (cand_key, cand_model) in attempted_targets:
                continue
            attempted_targets.add((cand_key, cand_model))
            image_provider, image_model, provider_key = cand_provider, cand_model, cand_key
            candidate_attempts = 0
            reason = ""
            while (
                candidate_attempts < MAX_PROVIDER_ATTEMPTS
                and total_attempts < MAX_TOTAL_PROVIDER_ATTEMPTS
                and total_cost < MAX_IMAGE_COST_USD
            ):
                candidate_attempts += 1
                total_attempts += 1
                self._last_error = None
                self._last_status_code = None
                self._last_cost_usd = None
                request = ImageEditRequest(
                    prompt=prompt,
                    provider=cand_provider,
                    model=cand_model,
                    reference_images=list(valid_ref_images),
                    output_path=output_path,
                    style=style,
                    mode="edit" if edit_request else "generate",
                    max_attempts=MAX_PROVIDER_ATTEMPTS,
                    max_cost_usd=MAX_IMAGE_COST_USD,
                )
                if cand_key == "openai":
                    image_b64 = self._generate_with_openai(request.prompt, request.model, request.reference_images, request.style)
                elif cand_key == "ollama":
                    image_b64 = self._generate_with_ollama(request.prompt, request.model, request.reference_images, request.style)
                elif cand_key == "openrouter":
                    image_b64 = self._generate_with_openrouter(request.prompt, request.model, request.reference_images, request.style)
                elif cand_key == "pixazo":
                    image_b64 = self._generate_with_pixazo(request.prompt, request.model, request.style)
                elif cand_key == "kie":
                    image_b64 = self._generate_with_kie(
                        request.prompt,
                        request.model,
                        request.style,
                        reference_images=request.reference_images if request.is_edit else None,
                    )
                if image_b64:
                    break
                reason = (getattr(self, "_last_error", None) or "").strip()
                if not reason:
                    reason = f"{cand_provider}/{cand_model} failed"
                cost = getattr(self, "_last_cost_usd", None)
                if isinstance(cost, (int, float)):
                    total_cost += float(cost)
                status_code = getattr(self, "_last_status_code", None)
                retryable = is_retryable_provider_failure(status_code, reason)
                if is_terminating_billing_code(status_code):
                    retryable = False
                    billing_blocked_providers.add(cand_key)
                    if billing_code is None:
                        billing_code = status_code
                last_retryable = retryable
                if (
                    retryable
                    and candidate_attempts < MAX_PROVIDER_ATTEMPTS
                    and total_attempts < MAX_TOTAL_PROVIDER_ATTEMPTS
                    and total_cost < MAX_IMAGE_COST_USD
                ):
                    logger.warning(
                        "ImageGenerator: Retrying %s/%s after transient failure (%d/%d): %s",
                        cand_provider,
                        cand_model,
                        candidate_attempts,
                        MAX_PROVIDER_ATTEMPTS,
                        reason,
                    )
                    continue
                break
            if image_b64:
                self._last_result = ImageEditResult(
                    success=True,
                    provider=cand_provider,
                    model=cand_model,
                    image_base64=image_b64,
                    status_code=200,
                    attempts=total_attempts,
                    cost_usd=getattr(self, "_last_cost_usd", None),
                )
                logger.info("ImageGenerator: Image produced by %s/%s", cand_provider, cand_model)
                break
            failures.append(reason)
            if total_cost >= MAX_IMAGE_COST_USD:
                logger.warning(
                    "ImageGenerator: Cost limit reached (%.4f >= %.4f USD); stopping provider fallback",
                    total_cost,
                    MAX_IMAGE_COST_USD,
                )
                break
            if total_attempts >= MAX_TOTAL_PROVIDER_ATTEMPTS:
                logger.warning(
                    "ImageGenerator: Attempt limit reached (%d); stopping provider fallback",
                    MAX_TOTAL_PROVIDER_ATTEMPTS,
                )
                break
            logger.warning(
                "ImageGenerator: Candidate %s/%s failed; trying next configured provider if available",
                cand_provider,
                cand_model,
            )
        
        if not image_b64:
            last_status = getattr(self, "_last_status_code", None)
            billing_blocked = billing_code is not None or is_terminating_billing_code(last_status)
            self._last_result = ImageEditResult(
                success=False,
                provider=image_provider,
                model=image_model,
                status_code=last_status if last_status is not None else billing_code,
                error="; ".join(failures) if failures else (getattr(self, "_last_error", None) or None),
                error_code="billing_limit" if billing_blocked else None,
                billing_blocked=billing_blocked,
                retryable=last_retryable,
                attempts=total_attempts,
                cost_usd=total_cost if total_attempts else None,
            )
            # Log detailed error for debugging
            logger.error(f"ImageGenerator: Failed to generate image with {image_provider} (model: {image_model}). Check logs above for detailed error information.")

            if edit_request and failures:
                self._code_error = None
                self._last_error = None
                if len(failures) == 1:
                    return f"Error: {failures[0]}"
                return "Error: Could not edit the image. " + "; ".join(failures)
            if edit_request and not attempted_edit:
                return (
                    "Error: Could not edit the image. No edit-capable image provider is available, "
                    "and text-to-image was not used."
                )
            
            # Use stored error message if available
            if getattr(self, "_code_error", None):
                self._last_error = self._code_error
                self._code_error = None
            if hasattr(self, '_last_error') and self._last_error:
                error_msg = f"Error: {self._last_error}"
                # Clear the stored error
                self._last_error = None
                return error_msg
            
            # Fallback to generic error messages
            error_msg = f"Error: Failed to generate image using {image_provider} (model: {image_model}). "
            if provider_key == "openrouter":
                error_msg += "Check that the model has 'image' in output_modalities. "
                error_msg += "Compatible models include: google/gemini-2.5-flash-image-preview, black-forest-labs/flux.2-pro, etc."
            elif provider_key == "openai":
                error_msg += "Please check your OpenAI API key and ensure it has access to DALL-E."
            elif provider_key == "ollama":
                error_msg += "Please ensure Ollama is running and the image model is available."
            elif provider_key == "pixazo":
                error_msg += "Check Pixazo API key in Settings → API Keys and pick a model under LLMs → Image."
            else:
                error_msg += "Please check your API key and model configuration."
            return error_msg
        
        # Resolve output path
        final_output_path = resolve_output_path(output_path, prompt, output_format)
        
        # Note about SVG: Most image generation APIs produce raster images (PNG/JPG)
        # True SVG generation would require specialized tools
        svg_note = ""
        if is_svg_request and output_format == "png":
            svg_note = "\n\nNote: Most image generation APIs produce raster images (PNG), not true vector SVG. The image has been saved as PNG. For true SVG icons, consider using specialized SVG generation tools."
        
        # Save image
        if save_base64_image(image_b64, final_output_path):
            result_message = f"✅ Image generated successfully and saved to: {final_output_path}\n\nPrompt: {prompt}" + (f"\nStyle: {style}" if style else "") + (f"\nReference images: {len(valid_ref_images)} image(s)" if valid_ref_images else "") + svg_note
            
            # ALWAYS copy generated image for potential Telegram sending
            # Thread-local storage might not have telegram_request flag due to thread pool execution
            # So we copy the image regardless and let the Telegram handler decide if it needs it
            import threading
            try:
                import shutil
                import tempfile
                from datetime import datetime as dt
                # Copy to temp directory for Telegram sending
                temp_dir = Path(tempfile.gettempdir()) / "decisions_ai_telegram_analyzed"
                temp_dir.mkdir(parents=True, exist_ok=True)
                timestamp = dt.now().strftime("%Y%m%d_%H%M%S_%f")
                temp_copy = temp_dir / f"generated_image_{timestamp}.png"
                shutil.copy2(final_output_path, temp_copy)
                
                # Store in thread-local for any thread that might need it
                threading.current_thread().telegram_analyzed_image = str(temp_copy)
                
                # Also store in a global location for cross-thread access
                # This is used by the Telegram response handler
                ImageGeneratorTool._last_generated_image = str(temp_copy)
                remember_image_context(generated_path=str(temp_copy))
                
                logger.info(f"📸 Generated image stored for sending: {temp_copy}")
            except Exception as e:
                logger.warning(f"Failed to copy generated image: {e}")
            
            # Check if user wants to move the file
            prompt_lower_check = prompt.lower()
            if "move" in prompt_lower_check or "move the file" in prompt_lower_check:
                # Extract destination from prompt
                move_dest = None
                if "downloads" in prompt_lower_check:
                    move_dest = "my downloads"
                elif "documents" in prompt_lower_check:
                    move_dest = "my documents"
                elif "desktop" in prompt_lower_check:
                    move_dest = "my desktop"
                
                if move_dest:
                    try:
                        from distr.core.settings import resolve_folder_path
                        dest_folder = resolve_folder_path(move_dest)
                        dest_path = os.path.join(dest_folder, os.path.basename(final_output_path))
                        
                        import shutil
                        shutil.move(final_output_path, dest_path)
                        result_message += f"\n\n✅ File moved to: {dest_path}"
                        final_output_path = dest_path
                    except Exception as e:
                        logger.error(f"Error moving file: {e}")
                        result_message += f"\n\n⚠️  Could not move file: {str(e)}"
            
            if self._last_result is not None:
                self._last_result.output_path = final_output_path
            return result_message
        else:
            if self._last_result is not None:
                self._last_result.error = f"Image was generated but failed to save to {final_output_path}"
            return f"Error: Image was generated but failed to save to {final_output_path}. Please check file permissions."
