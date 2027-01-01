"""
Playwright Tool — Generate and execute Playwright (headless Chrome) code from natural language instructions.

Pattern: Plan → Execute → Validate → Repeat
The agent writes Playwright Python code, runs it, checks the result, and the
tool automatically captures a final screenshot and sends it to the vision LLM
for analysis — so the agent can *see* what the browser looks like after execution.

Console logs (errors, warnings, info, failed network requests) are captured
automatically and included in the output alongside the vision analysis.
"""
import json
import logging
import subprocess
import sys
import os
import tempfile
import base64
from typing import Optional, Any

from langchain.tools import BaseTool
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

# Backward-compatible default directory; each actual run now gets an isolated
# directory from distr.core.browser_bridge.
_PW_SCREENSHOT_DIR = os.path.join(tempfile.gettempdir(), "pw_screenshots")
_PW_CONSOLE_LOG = os.path.join(_PW_SCREENSHOT_DIR, "console.json")


class PlaywrightInput(BaseModel):
    """Input schema for the Playwright tool."""
    code: str = Field(
        description=(
            "Complete, runnable Python code that uses the Playwright library. "
            "Must include all imports (from playwright.sync_api import sync_playwright). "
            "Use headless=True by default. Print results or assertions to stdout. "
            "IMPORTANT: Always save a full-page screenshot at the end with "
            "page.screenshot(path=os.path.join(tempfile.gettempdir(), 'pw_screenshots', 'result.png'), full_page=True) "
            "so the vision LLM can verify the entire page visually.\n"
            "NOTE: Browser console logs (errors, warnings, failed requests) are "
            "captured automatically — no extra code needed.\n"
            "NOTE: The viewport defaults to 1920x1080. Use full_page=True to capture "
            "content below the fold."
        )
    )
    description: Optional[str] = Field(
        default=None,
        description="What this Playwright script is intended to do (for logging).",
    )
    analyze_screenshot: Optional[bool] = Field(
        default=True,
        description=(
            "If True (default), automatically send the final screenshot to the "
            "vision LLM for analysis after execution. Set to False for scripts "
            "that don't produce visual output (e.g. pure data scraping)."
        ),
    )


class PlaywrightTool(BaseTool):
    """Execute Playwright Python scripts for browser automation and testing.

    After execution, automatically captures a screenshot and sends it to the
    configured vision LLM for analysis, returning both the script output and
    the visual analysis in one response.
    """

    name: str = "playwright_browser"
    description: str = (
        "Run Playwright (headless Chrome) Python code for browser automation and testing. "
        "Use this tool to navigate websites, fill forms, click buttons, take screenshots, "
        "scrape content, and run end-to-end tests — all through generated Python code. "
        "\n\n"
        "WORKFLOW — Plan, Execute, Validate, Repeat:\n"
        "1. PLAN: Decide what browser actions are needed\n"
        "2. EXECUTE: Write and run Playwright Python code\n"
        "3. VALIDATE: The tool auto-captures a screenshot + browser console logs and sends "
        "them to the vision LLM for cross-referenced analysis\n"
        "4. REPEAT: If the visual analysis or console logs show issues, fix and re-run\n"
        "\n"
        "AUTO-CAPTURED DATA:\n"
        "- Screenshot: Always end with page.screenshot(path=os.path.join(tempfile.gettempdir(), 'pw_screenshots', 'result.png'), full_page=True)\n"
        "- Console logs: Automatically captured (errors, warnings, info, failed network requests)\n"
        "- Both are sent to the vision LLM for combined analysis\n"
        "- Viewport is 1920x1080 by default; use full_page=True to capture the entire scrollable page\n"
        "- Set analyze_screenshot=False to skip vision analysis (e.g. for pure data scraping)\n"
        "\n"
        "CODE GUIDELINES:\n"
        "- Always use sync_playwright (not async) unless you have a reason\n"
        "- Use headless=True (default) — set headless=False only if user asks to watch\n"
        "- Use browser.chromium.launch() for Chrome/Chromium\n"
        "- Print results to stdout so the agent can read them\n"
        "- Handle timeouts gracefully with try/except\n"
        "- Console log capture is injected automatically — no extra code needed\n"
        "\n"
        "EXAMPLE:\n"
        "import os, tempfile\n"
        "from playwright.sync_api import sync_playwright\n"
        "pw_dir = os.path.join(tempfile.gettempdir(), 'pw_screenshots')\n"
        "os.makedirs(pw_dir, exist_ok=True)\n"
        "with sync_playwright() as p:\n"
        "    browser = p.chromium.launch(headless=True)\n"
        "    page = browser.new_page(viewport={'width': 1920, 'height': 1080})\n"
        "    page.goto('https://example.com')\n"
        "    print(page.title())\n"
        "    page.screenshot(path=os.path.join(pw_dir, 'result.png'), full_page=True)\n"
        "    browser.close()\n"
    )
    args_schema: type[BaseModel] = PlaywrightInput

    def __init__(self, event_queue=None, command_queue=None, confirmation_results_dict=None, **kwargs):
        # Legacy queue kwargs are accepted for loader compatibility; approval uses request_in_chat only.
        super().__init__(**kwargs)

    # ------------------------------------------------------------------
    # Console log capture
    # ------------------------------------------------------------------

    @staticmethod
    def _build_console_wrapper(
        user_code: str,
        *,
        screenshot_dir: Optional[str] = None,
        console_log: Optional[str] = None,
    ) -> str:
        """Wrap user code with automatic browser console log capture.

        Injects page.on() listeners for console messages, page errors, and
        failed network requests. Writes captured logs to a JSON file after
        the user's script finishes.
        """
        # We inject a harness that:
        # 1. Monkey-patches browser.new_page() to auto-attach console listeners
        # 2. Runs the user's original code unchanged
        # 3. Writes captured logs to _PW_CONSOLE_LOG
        screenshot_dir = screenshot_dir or _PW_SCREENSHOT_DIR
        console_log = console_log or _PW_CONSOLE_LOG
        wrapper = f'''
import json as _json, os as _os, atexit as _atexit

_pw_console_logs = {{"errors": [], "warnings": [], "info": [], "failed_requests": []}}
_PW_CONSOLE_LOG = {repr(console_log)}
_PW_SCREENSHOT_DIR = {repr(screenshot_dir)}
_os.makedirs(_PW_SCREENSHOT_DIR, exist_ok=True)

# Clear previous console log
if _os.path.exists(_PW_CONSOLE_LOG):
    _os.remove(_PW_CONSOLE_LOG)

def _pw_flush_console():
    """Write captured console logs to disk."""
    try:
        with open(_PW_CONSOLE_LOG, "w") as _f:
            _json.dump(_pw_console_logs, _f, indent=2, default=str)
    except Exception:
        pass

_atexit.register(_pw_flush_console)

def _pw_attach_listeners(page):
    """Attach console/error/request-failed listeners to a page."""
    def _on_console(msg):
        entry = {{"type": msg.type, "text": msg.text, "url": msg.location.get("url", "") if hasattr(msg, "location") and msg.location else ""}}
        if msg.type in ("error",):
            _pw_console_logs["errors"].append(entry)
        elif msg.type in ("warning",):
            _pw_console_logs["warnings"].append(entry)
        else:
            _pw_console_logs["info"].append(entry)

    def _on_page_error(exc):
        _pw_console_logs["errors"].append({{"type": "page_error", "text": str(exc)}})

    def _on_request_failed(request):
        failure = request.failure
        _pw_console_logs["failed_requests"].append({{
            "url": request.url,
            "method": request.method,
            "failure": failure if failure else "unknown",
        }})

    page.on("console", _on_console)
    page.on("pageerror", _on_page_error)
    page.on("requestfailed", _on_request_failed)

    # Default page.screenshot() to full_page=True and route legacy pw_screenshots paths into the isolated session dir
    _orig_screenshot = page.screenshot
    def _patched_screenshot(**ss_kwargs):
        if "full_page" not in ss_kwargs:
            ss_kwargs["full_page"] = True
        raw_path = ss_kwargs.get("path")
        if not raw_path:
            ss_kwargs["path"] = _os.path.join(_PW_SCREENSHOT_DIR, "result.png")
        else:
            norm_path = _os.path.normpath(str(raw_path))
            if "pw_screenshots" in norm_path.split(_os.sep) and not norm_path.startswith(_os.path.normpath(_PW_SCREENSHOT_DIR)):
                ss_kwargs["path"] = _os.path.join(_PW_SCREENSHOT_DIR, _os.path.basename(norm_path) or "result.png")
        return _orig_screenshot(**ss_kwargs)
    page.screenshot = _patched_screenshot

    return page

# Monkey-patch new_page on BrowserContext and Browser to auto-attach listeners
import playwright.sync_api as _pw_sync
_orig_browser_new_page = _pw_sync.Browser.new_page
_orig_context_new_page = _pw_sync.BrowserContext.new_page

def _patched_browser_new_page(self, **kwargs):
    if "viewport" not in kwargs:
        kwargs["viewport"] = {{"width": 1920, "height": 1080}}
    page = _orig_browser_new_page(self, **kwargs)
    return _pw_attach_listeners(page)

def _patched_context_new_page(self, **kwargs):
    page = _orig_context_new_page(self, **kwargs)
    return _pw_attach_listeners(page)

_pw_sync.Browser.new_page = _patched_browser_new_page
_pw_sync.BrowserContext.new_page = _patched_context_new_page

# ---- User code below ----
'''
        return wrapper + user_code + '\n\n_pw_flush_console()\n'

    @staticmethod
    def _read_console_logs(console_log: Optional[str] = None) -> Optional[dict]:
        """Read captured console logs from the JSON file."""
        path = console_log or _PW_CONSOLE_LOG
        if not os.path.isfile(path):
            return None
        try:
            with open(path, "r") as f:
                return json.load(f)
        except Exception as exc:
            logger.warning("Failed to read console logs: %s", exc)
            return None

    @staticmethod
    def _format_console_logs(logs: dict) -> str:
        """Format console logs into a readable summary string."""
        parts = []
        if logs.get("errors"):
            parts.append(f"ERRORS ({len(logs['errors'])}):")
            for e in logs["errors"][:15]:
                text = e.get("text", "")[:200]
                parts.append(f"  • {e.get('type', 'error')}: {text}")
        if logs.get("warnings"):
            parts.append(f"WARNINGS ({len(logs['warnings'])}):")
            for w in logs["warnings"][:10]:
                parts.append(f"  • {w.get('text', '')[:200]}")
        if logs.get("failed_requests"):
            parts.append(f"FAILED REQUESTS ({len(logs['failed_requests'])}):")
            for r in logs["failed_requests"][:10]:
                parts.append(f"  • {r.get('method', '?')} {r.get('url', '?')[:150]} — {r.get('failure', '?')}")
        if logs.get("info"):
            # Only show first few info logs to avoid noise
            count = len(logs["info"])
            parts.append(f"INFO ({count} messages):")
            for i in logs["info"][:5]:
                parts.append(f"  • {i.get('text', '')[:200]}")
            if count > 5:
                parts.append(f"  ... and {count - 5} more")
        if not parts:
            parts.append("(no console output captured)")
        return "\n".join(parts)

    # ------------------------------------------------------------------
    # Vision analysis helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _find_screenshot(screenshot_dir: Optional[str] = None) -> Optional[str]:
        """Find the most recent screenshot in the Playwright screenshot dir."""
        root = screenshot_dir or _PW_SCREENSHOT_DIR
        if not os.path.isdir(root):
            return None
        candidates = []
        for fname in os.listdir(root):
            fpath = os.path.join(root, fname)
            if os.path.isfile(fpath) and fname.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
                candidates.append((os.path.getmtime(fpath), fpath))
        if not candidates:
            return None
        candidates.sort(reverse=True)
        return candidates[0][1]

    @staticmethod
    def _image_to_base64(image_path: str) -> Optional[str]:
        """Convert an image file to a base64 string, compressing to WebP."""
        try:
            from PIL import Image
            import io
            with Image.open(image_path) as img:
                if img.mode == "RGBA":
                    img = img.convert("RGB")
                buf = io.BytesIO()
                img.save(buf, format="WEBP", quality=80)
                return base64.b64encode(buf.getvalue()).decode("ascii")
        except ImportError:
            # Pillow not available — fall back to raw base64
            try:
                with open(image_path, "rb") as f:
                    return base64.b64encode(f.read()).decode("ascii")
            except Exception:
                return None
        except Exception as exc:
            logger.warning("Failed to encode screenshot: %s", exc)
            return None

    def _analyze_with_vision(self, screenshot_path: str, description: Optional[str] = None,
                             console_logs: Optional[dict] = None) -> Optional[str]:
        """Send a screenshot + console logs to the configured vision LLM and return the analysis."""
        b64 = self._image_to_base64(screenshot_path)
        if not b64:
            return None

        try:
            from distr.core.settings import load_settings_from_db
            settings = load_settings_from_db()
        except Exception:
            logger.warning("Could not load settings for vision analysis")
            return None

        provider = (settings.get("vision_llm_provider") or "ollama").strip().lower()
        model = settings.get("vision_llm_model") or ""
        from distr.core.agent.tools.vision.vision_api import split_provider_model

        provider, model = split_provider_model(provider, model)
        if not model:
            # Never silently substitute a model the user did not choose.
            logger.error(
                "Playwright vision analysis skipped: no vision model configured "
                "(set Vision provider/model in Settings \u2192 LLMs)"
            )
            return None

        # Build console log context for the prompt
        console_section = ""
        if console_logs:
            console_summary = self._format_console_logs(console_logs)
            console_section = (
                "\n\nBROWSER CONSOLE LOGS captured during execution:\n"
                f"{console_summary}\n"
            )

        prompt = (
            "You are analyzing a browser screenshot captured by Playwright after executing an automated script.\n"
            f"{'Script goal: ' + description + chr(10) if description else ''}"
            f"{console_section}"
            "\nAnalyze the screenshot AND the console logs together:\n"
            "1. What page/URL is loaded?\n"
            "2. Is the page fully loaded or are there errors (404, timeouts, blank page)?\n"
            "3. What is the main visible content?\n"
            "4. Are there any error messages, popups, or unexpected states?\n"
            "5. Does the visual state look correct for the intended action?\n"
            "6. Do the console logs reveal any issues not visible on screen "
            "(JS errors, failed API calls, missing resources)?\n"
            "7. Cross-check: Does what you SEE match what the console logs REPORT? "
            "Flag any contradictions (e.g. page looks blank + console shows 500 error).\n"
            "Be concise — focus on what matters for validating the script worked."
        )

        try:
            return self._call_vision(provider, model, b64, prompt, settings)
        except Exception as exc:
            logger.warning("Vision analysis failed: %s", exc)
            return None

    @staticmethod
    def _call_vision(provider: str, model: str, b64_image: str, prompt: str, settings: dict) -> Optional[str]:
        """Call the vision LLM. Supports Ollama, OpenAI, Anthropic, OpenRouter, Groq."""
        import requests as _requests

        content_items = [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": f"data:image/webp;base64,{b64_image}"}},
        ]
        messages = [{"role": "user", "content": content_items}]

        # --- Ollama ---
        if provider == "ollama":
            ollama_url = (settings.get("ollama_url") or "http://localhost:11434/").rstrip("/") + "/"
            resp = _requests.post(
                f"{ollama_url}api/chat",
                json={
                    "model": model,
                    "messages": [{"role": "user", "content": prompt, "images": [b64_image]}],
                    "stream": False,
                },
                timeout=120,
            )
            if resp.status_code == 200:
                return (resp.json().get("message") or {}).get("content", "")
            return None

        # --- OpenAI ---
        if provider == "openai":
            api_key = settings.get("openai_key", "")
            if not api_key:
                return None
            from distr.core.agent.tools.vision.vision_api import (
                openai_token_limit_param,
                swap_token_limit_param,
            )

            if not model:
                # Never silently substitute a model the user did not choose.
                logger.error(
                    "Playwright vision analysis skipped: no vision model configured "
                    "(set Vision provider/model in Settings \u2192 LLMs)"
                )
                return None
            model_id = model
            req_payload = {
                "model": model_id,
                "messages": messages,
                openai_token_limit_param(model_id): 1000,
            }
            resp = _requests.post(
                "https://api.openai.com/v1/chat/completions",
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json=req_payload,
                timeout=120,
            )
            if resp.status_code == 400 and swap_token_limit_param(req_payload, resp.text):
                resp = _requests.post(
                    "https://api.openai.com/v1/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json=req_payload,
                    timeout=120,
                )
            if resp.status_code == 200:
                choices = resp.json().get("choices", [])
                if choices:
                    return choices[0].get("message", {}).get("content", "")
            return None

        # --- Anthropic ---
        if provider == "anthropic":
            api_key = settings.get("anthropic_key", "")
            if not api_key:
                return None
            try:
                from anthropic import Anthropic
                client = Anthropic(api_key=api_key)
                resp = client.messages.create(
                    model=model,
                    max_tokens=1000,
                    messages=[{
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image", "source": {"type": "base64", "media_type": "image/webp", "data": b64_image}},
                        ],
                    }],
                )
                if resp and resp.content:
                    return resp.content[0].text
            except Exception:
                return None

        # --- OpenRouter / Groq / KiloCode (OpenAI-compatible) ---
        if provider in ("openrouter", "groq", "kilocode", "gemini", "nvidia"):
            key_map = {
                "openrouter": "openrouter_key", "groq": "groq_key",
                "kilocode": "kilo_key", "gemini": "gemini_key", "nvidia": "nvidia_key",
            }
            url_map = {
                "openrouter": "https://openrouter.ai/api/v1/chat/completions",
                "groq": "https://api.groq.com/openai/v1/chat/completions",
                "kilocode": (settings.get("kilocode_url") or "https://ai-gateway.kilo.ai/api/v1").rstrip("/") + "/chat/completions",
                "gemini": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
                "nvidia": "https://integrate.api.nvidia.com/v1/chat/completions",
            }
            api_key = settings.get(key_map[provider], "")
            if not api_key:
                return None
            from distr.core.agent.tools.vision.vision_api import (
                openai_token_limit_param,
                swap_token_limit_param,
            )
            compat_model = model
            compat_payload = {
                "model": compat_model,
                "messages": messages,
                openai_token_limit_param(compat_model): 1000,
            }
            resp = _requests.post(
                url_map[provider],
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json=compat_payload,
                timeout=120,
            )
            if resp.status_code == 400 and swap_token_limit_param(compat_payload, resp.text):
                resp = _requests.post(
                    url_map[provider],
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json=compat_payload,
                    timeout=120,
                )
            if resp.status_code == 200:
                choices = resp.json().get("choices", [])
                if choices:
                    return choices[0].get("message", {}).get("content", "")
            return None

        logger.warning("Vision provider '%s' not supported for Playwright analysis", provider)
        return None

    # ------------------------------------------------------------------
    # Main execution
    # ------------------------------------------------------------------

    @staticmethod
    def _requires_confirmation(code: str) -> bool:
        """Return True only for browser scripts that can transmit or mutate data."""
        lowered = (code or "").lower()
        mutation_markers = (
            ".click(", ".dblclick(", ".fill(", ".type(", ".press(",
            ".check(", ".uncheck(", ".set_input_files(", ".select_option(",
            ".drag_to(", "expect_download", "page.on(\"dialog\"",
        )
        return any(marker in lowered for marker in mutation_markers)

    @staticmethod
    def _is_sensitive_action(code: str) -> bool:
        """True for scripts that submit forms, upload files, handle dialogs, or trigger purchase/delete/send actions."""
        lowered = (code or "").lower()
        sensitive_markers = (
            ".set_input_files(", "expect_download", 'page.on("dialog"', "page.on('dialog'",
            "submit", "checkout", "purchase", "buy now", "pay now", "place order",
            "delete", "remove", "publish", "send", "confirm",
            '.press(', 'keyboard.press("enter")', "keyboard.press('enter')",
        )
        return any(marker in lowered for marker in sensitive_markers)

    @staticmethod
    def _types_into_password(code: str) -> bool:
        """Never type into password fields from a script."""
        lowered = (code or "").lower()
        if "password" not in lowered and "passwd" not in lowered:
            return False
        return any(m in lowered for m in (".fill(", ".type(", ".press_sequentially(", "keyboard.type(", "keyboard.insert_text("))

    @staticmethod
    def _plain_steps(code: str) -> str:
        """Describe what a script will do in plain language for the approval card."""
        import re

        steps = []
        pattern = re.compile(
            r"\.(goto|click|dblclick|fill|type|press|check|uncheck|select_option|set_input_files)\(\s*"
            r"(['\"])(.*?)\2(?:\s*,\s*(['\"])(.*?)\4)?", re.S)
        verbs = {"goto": "open", "click": "click", "dblclick": "double-click", "fill": "type", "type": "type",
                 "press": "press", "check": "tick", "uncheck": "untick", "select_option": "choose",
                 "set_input_files": "upload a file to"}
        for m in pattern.finditer(code or ""):
            verb, target, value = m.group(1), m.group(3)[:120], (m.group(5) or "")[:120]
            if verb == "goto":
                steps.append(f"open {target}")
            elif verb in ("fill", "type") and value:
                steps.append(f"type “{value}” into {target}")
            elif verb == "press" and value:
                steps.append(f"press {value} in {target}")
            else:
                steps.append(f"{verbs[verb]} {target}")
            if len(steps) >= 8:
                steps.append("…")
                break
        return "; ".join(steps) or "run a browser script that clicks or types on a page"

    def _safety_refusal(self, code: str, label: str) -> str:
        """Return a refusal message, or "" when the script may run. Fails CLOSED."""
        from distr.core.agent_capabilities import UNKNOWN_AGENT, browser_policy
        from distr.core.chat_approvals import request_in_chat, sensitive_ask_enabled

        if self._types_into_password(code):
            from distr.core.agent.owner_identity import owner_label

            return f"Not run: scripts may not type into password fields. Ask {owner_label()} to sign in themselves."
        mutating = self._requires_confirmation(code)
        try:
            from distr.core.agent_groups import current_agent_id

            agent_id = current_agent_id(strict=True)
        except Exception:
            agent_id = UNKNOWN_AGENT
        policy = browser_policy(agent_id, mutating=mutating)
        if policy == "deny":
            return "Not run: this agent is not permitted to use the browser."
        if not mutating:
            return ""
        # Primary/loaded agents (policy == "allow") may navigate and inspect pages freely;
        # only sensitive actions (submits, uploads, purchases, deletes, sends) prompt when sensitive_ask_enabled() is on.
        if policy == "allow" and (not sensitive_ask_enabled() or not self._is_sensitive_action(code)):
            return ""
        name = "The agent"
        try:
            from distr.core.db import ChatAgent, get_session

            with get_session() as session:
                agent = session.get(ChatAgent, int(agent_id)) if agent_id and agent_id > 0 else None
                name = agent.name if agent else name
        except Exception:
            pass
        summary = f"{name} wants to {self._plain_steps(code)}."
        try:
            decision = request_in_chat("playwright_browser", "run", {"code": code}, summary,
                                       {"agent": name, "description": label, "script": code[:2000]})
        except Exception:
            logger.warning("PlaywrightTool: approval failed; refusing", exc_info=True)
            return "Playwright execution not approved (the approval could not be completed). Not run; do not retry."
        if decision.approved:
            return ""
        return f"Playwright execution not approved: {decision.message} Not run; do not retry."

    def _run(self, code: str = "", description: Optional[str] = None, analyze_screenshot: Optional[bool] = True, **kwargs) -> str:
        if not code.strip():
            return "Error: No code provided. Write Playwright Python code to execute."

        label = description or "Playwright script"
        logger.info("PlaywrightTool: executing — %s", label)

        # Safety gate. Fails CLOSED: a missing confirmation channel, an error,
        # or no answer means the script does not run.
        refusal = self._safety_refusal(code, label)
        if refusal:
            return refusal


        try:
            from distr.core.browser_bridge import (
                create_browser_artifact_session,
                record_browser_snapshot,
                write_browser_session_manifest,
            )

            browser_session = create_browser_artifact_session(surface="playwright")
            write_browser_session_manifest(browser_session, {"description": description or ""})
            screenshot_dir = browser_session.artifact_dir
            console_log = browser_session.console_log_path
        except Exception:
            browser_session = None
            record_browser_snapshot = None
            screenshot_dir = _PW_SCREENSHOT_DIR
            console_log = _PW_CONSOLE_LOG

        # Ensure screenshot directory exists
        os.makedirs(screenshot_dir, exist_ok=True)

        # Clear previous console log
        if os.path.exists(console_log):
            try:
                os.remove(console_log)
            except OSError:
                pass

        # Wrap user code with console log capture harness
        wrapped_code = self._build_console_wrapper(code, screenshot_dir=screenshot_dir, console_log=console_log)

        # Write code to a temp file and execute
        tmp = None
        try:
            tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".py", prefix="pw_", delete=False)
            tmp.write(wrapped_code)
            tmp.close()

            result = subprocess.run(
                [sys.executable, tmp.name],
                capture_output=True,
                text=True,
                timeout=30,
                cwd=os.path.expanduser("~"),
                # Always use the ONE shared browser cache, never a per-venv copy.
                env={
                    **os.environ,
                    "PLAYWRIGHT_BROWSERS_PATH": os.environ.get(
                        "PLAYWRIGHT_BROWSERS_PATH",
                        os.path.expanduser("~/Library/Caches/ms-playwright"),
                    ),
                },
            )

            stdout = (result.stdout or "").strip()
            stderr = (result.stderr or "").strip()

            if result.returncode == 0:
                output = stdout if stdout else "(no output)"
                if stderr:
                    output += f"\n\nWarnings:\n{stderr[-500:]}"
                response = f"✓ Playwright script completed successfully.\n\nOutput:\n{output}"
            else:
                error = stderr if stderr else "(no error output)"
                hint = ""
                if "ModuleNotFoundError" in error and "playwright" in error:
                    hint = "\n\nHint: Playwright is not installed. Run: pip install -r requirements.txt (pins playwright==1.63.0)"
                elif "Executable doesn't exist" in error or "browserType.launch" in error:
                    hint = "\n\nHint: Browser not installed. Run once into the shared cache: python -m playwright install chromium"
                return f"✗ Playwright script failed (exit code {result.returncode}).\n\nError:\n{error[-1000:]}{hint}"

        except subprocess.TimeoutExpired:
            return "✗ Playwright script timed out after 30 seconds. The browser was stopped so the conversation can continue."
        except Exception as e:
            return f"✗ Failed to run Playwright script: {e}"
        finally:
            if tmp and os.path.exists(tmp.name):
                try:
                    os.unlink(tmp.name)
                except OSError:
                    pass

        # --- Read captured console logs ---
        console_logs = self._read_console_logs(console_log)
        if console_logs:
            console_summary = self._format_console_logs(console_logs)
            response += f"\n\n--- Browser Console Logs ---\n{console_summary}"

        # --- Vision analysis of the screenshot (with console logs for cross-check) ---
        screenshot_path = self._find_screenshot(screenshot_dir)
        if screenshot_path and browser_session and record_browser_snapshot:
            try:
                record_browser_snapshot(
                    browser_session, status="completed", summary=f"Playwright browser snapshot captured: {label}",
                    screenshot_path=screenshot_path, console_logs=console_logs or {},
                )
            except Exception:
                logger.debug("Could not record browser snapshot", exc_info=True)
        if analyze_screenshot:
            if screenshot_path:
                logger.info("PlaywrightTool: found screenshot at %s, sending to vision LLM", screenshot_path)
                analysis = self._analyze_with_vision(screenshot_path, description, console_logs)
                if analysis:
                    response += f"\n\n--- Browser Screenshot Analysis (Vision LLM) ---\n{analysis}"
                else:
                    response += "\n\n(Screenshot found but vision analysis was unavailable)"
            else:
                response += (
                    "\n\n(No screenshot found. Add "
                    "page.screenshot(path=os.path.join(tempfile.gettempdir(), 'pw_screenshots', 'result.png')) "
                    "to your script for visual validation.)"
                )

        return response

    async def _arun(self, code: str = "", description: Optional[str] = None, analyze_screenshot: Optional[bool] = True, **kwargs) -> str:
        return self._run(code=code, description=description, analyze_screenshot=analyze_screenshot, **kwargs)
