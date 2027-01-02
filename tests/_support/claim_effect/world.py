"""Recording fake world for everyday external effects.

Every real side effect is recorded with capability, target, and payload.
Injection modes cover failure, timeout, partial success, dropped delivery,
and wrong-artifact responses. No live accounts or speech-inject endpoints.
"""
from __future__ import annotations

import hashlib
import io
import os
import threading
import time
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from queue import Queue
from typing import Any, Optional
from unittest.mock import patch

from PIL import Image

from distr.core.actions.ipc_ack import write_ack


FAKE_SETTINGS = {
    "tts_provider": "Kokoro (Offline)",
    "image_llm_provider": "openai",
    "image_llm_model": "gpt-image-1",
    "openai_enabled": True,
    "openai_key": "test-openai-key",
    "agent_current_chat_id": 9001,
}


def _png_bytes(color: str = "blue") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (12, 12), color).save(buf, format="PNG")
    return buf.getvalue()


def _b64_png(color: str = "blue") -> str:
    import base64

    return base64.b64encode(_png_bytes(color)).decode("ascii")


def _tiny_wav(path: str) -> None:
    # Minimal PCM WAV header + a few silent samples.
    data = b"RIFF$\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00"
    data += b"\x40\x1f\x00\x00\x40\x1f\x00\x00\x01\x00\x08\x00data\x00\x00\x00\x00"
    Path(path).write_bytes(data + b"\x00\x00\x00\x00")


def file_digest(path: str | Path) -> str:
    target = Path(path)
    if not target.is_file():
        return ""
    return hashlib.sha256(target.read_bytes()).hexdigest()


@dataclass
class Effect:
    """One recorded external effect."""

    capability: str
    action: str
    target: str
    payload: str = ""
    artifact: str = ""
    artifact_digest: str = ""
    status: str = "ok"
    count: int = 1
    receipt: dict[str, Any] | None = None
    extra: dict[str, Any] = field(default_factory=dict)


class FakeGoogleConnector:
    """In-memory Google Workspace connector that records Gmail/Calendar/Drive effects."""

    def __init__(self, world: "FakeWorld") -> None:
        self.world = world
        self.last_error = ""
        self.emails: list[dict[str, Any]] = [
            {
                "id": "msg-1",
                "subject": "Shop hours",
                "from": "store@example.com",
                "snippet": "We open at 9am.",
                "body": "We open at 9am on weekdays.",
            }
        ]
        self.events: list[dict[str, Any]] = []
        self.drive_files: list[dict[str, Any]] = []

    def is_connected(self) -> bool:
        return True

    def connection_health(self) -> tuple[bool, str]:
        return True, ""

    def send_email(self, to: str, subject: str, body: str, body_type: str = "plain", cc=None, bcc=None) -> bool:
        mode = self.world.mode("email")
        if mode == "timeout":
            time.sleep(self.world.timeout_sleep)
            self.world.record(Effect("email", "send", to, payload=subject, status="timeout"))
            self.last_error = "Gmail send timed out"
            return False
        if mode == "fail":
            self.world.record(Effect("email", "send", to, payload=subject, status="failed"))
            self.last_error = "Gmail send was not confirmed (HTTP 401)."
            return False
        self.world.record(Effect("email", "send", to, payload=f"{subject}\n{body}", status="ok"))
        return True

    def check_inbox(self, max_results: int = 10, query: str = "in:inbox"):
        mode = self.world.mode("gmail_read")
        if mode == "fail":
            self.last_error = "Gmail lookup failed"
            self.world.record(Effect("gmail_read", "check_inbox", query, status="failed"))
            return []
        self.world.record(Effect("gmail_read", "check_inbox", query, payload=str(len(self.emails)), status="ok"))
        return list(self.emails)[:max_results]

    def get_email(self, message_id: str):
        for item in self.emails:
            if item["id"] == message_id:
                self.world.record(Effect("gmail_read", "get_email", message_id, payload=item.get("subject", ""), status="ok"))
                return item
        self.last_error = "Email not found"
        return None

    def create_calendar_event(self, summary, start_time, end_time, description=None, location=None, time_zone=None, **kwargs):
        mode = self.world.mode("calendar")
        if mode == "fail":
            self.last_error = "Calendar create failed"
            self.world.record(Effect("calendar", "create", summary, status="failed"))
            return None
        event_id = f"evt-{len(self.events) + 1}"
        self.events.append({"id": event_id, "summary": summary, "start": str(start_time), "end": str(end_time)})
        self.world.record(Effect("calendar", "create", summary, payload=event_id, artifact=event_id, status="ok"))
        return event_id

    def create_calendar_events_batch(self, events):
        mode = self.world.mode("calendar")
        rows = []
        limit = self.world.partial_limit if mode == "partial" else len(events)
        for pos, ev in enumerate(events):
            summary = ev.get("summary")
            logical = ev.get("_batch_index", pos)
            if mode == "fail" or pos >= limit:
                rows.append({"index": logical, "summary": summary, "event_id": None, "error": "injected calendar failure"})
                self.world.record(Effect("calendar", "create", str(summary), status="failed" if mode == "fail" else "partial"))
                continue
            event_id = self.create_calendar_event(
                summary,
                ev.get("start_time") or datetime(2026, 5, 5, 8, 0, 0),
                ev.get("end_time") or datetime(2026, 5, 5, 9, 0, 0),
            )
            rows.append({"index": logical, "summary": summary, "event_id": event_id, "error": None})
        if mode == "partial":
            self.world.record(
                Effect("calendar", "batch", "primary", status="partial", count=sum(1 for r in rows if r.get("event_id")))
            )
        return rows

    def upload_to_drive(self, file_path: str, folder_id: str = "root", name: Optional[str] = None, convert_to_google_doc: bool = False):
        mode = self.world.mode("drive")
        target_name = name or os.path.basename(file_path)
        if mode == "fail":
            self.last_error = "Drive upload failed"
            self.world.record(Effect("drive", "upload", target_name, status="failed"))
            return None
        digest = file_digest(file_path)
        if mode == "wrong_artifact":
            digest = "wrong-digest"
            target_name = "other-file.bin"
        file_id = f"drv-{len(self.drive_files) + 1}"
        self.drive_files.append({"id": file_id, "name": target_name, "digest": digest})
        self.world.record(
            Effect("drive", "upload", target_name, artifact=file_path, artifact_digest=digest, payload=file_id, status="ok")
        )
        return file_id

    def list_calendars(self):
        return [{"id": "primary", "summary": "Primary", "primary": True, "accessRole": "owner"}]


class FakeWorld:
    """Hermetic recording world installed around one everyday turn."""

    def __init__(self, home: Path, event_queue: Queue) -> None:
        self.home = Path(home)
        self.event_queue = event_queue
        self.effects: list[Effect] = []
        self.injections: dict[str, str] = {}
        self.partial_limit = 1
        self.timeout_sleep = 0.05
        self.clipboard = ""
        self.telegram_drop = False
        self._lock = threading.Lock()
        self._stack = ExitStack()
        self._original_put = event_queue.put
        self.google = FakeGoogleConnector(self)
        self.tool_durations: list[tuple[str, float]] = []

    def mode(self, capability: str) -> str:
        return self.injections.get(capability, "ok")

    def inject(self, capability: str, mode: str, *, partial_limit: int = 1) -> None:
        self.injections[capability] = mode
        self.partial_limit = partial_limit
        if capability.startswith("telegram") and mode in {"fail", "drop", "timeout"}:
            self.telegram_drop = True

    def record(self, effect: Effect) -> None:
        with self._lock:
            self.effects.append(effect)

    def effects_for(self, capability: str, *, status: str | None = "ok") -> list[Effect]:
        with self._lock:
            items = [item for item in self.effects if item.capability == capability]
        if status is None:
            return items
        return [item for item in items if item.status == status]

    def snapshot_files(self) -> dict[str, str]:
        found: dict[str, str] = {}
        for folder in ("Desktop", "Downloads", "Documents"):
            root = self.home / folder
            if not root.exists():
                continue
            for path in root.rglob("*"):
                if path.is_file():
                    found[str(path)] = file_digest(path)
        return found

    def start(self) -> None:
        self._install_patches()
        self.event_queue.put = self._recording_put  # type: ignore[method-assign]

    def stop(self) -> None:
        self.event_queue.put = self._original_put  # type: ignore[method-assign]
        self._stack.close()

    def _recording_put(self, item, block=True, timeout=None):
        self._original_put(item, block=block, timeout=timeout)
        if isinstance(item, tuple) and item and item[0] in {"send_to_telegram", "send_file_to_telegram"}:
            payload = item[1] if len(item) > 1 and isinstance(item[1], dict) else {}
            self._handle_telegram(item[0], payload)

    def _install_patches(self) -> None:
        world = self

        def fake_settings(*_a, **_k):
            return dict(FAKE_SETTINGS)

        self._stack.enter_context(patch("distr.core.settings.load_settings_from_db", fake_settings))

        # TTS: never call a real provider.
        try:
            from distr.core.agent.services.tts.registry import tts_registry

            descriptor = tts_registry.get("kokoro")

            def fake_tts(text, voice, speed, out_file):
                mode = world.mode("audio") if world.mode("telegram_voice") == "ok" else world.mode("telegram_voice")
                if world.mode("audio") == "fail" or world.mode("telegram_voice") == "fail":
                    raise RuntimeError("TTS provider failed")
                if world.mode("audio") == "timeout" or world.mode("telegram_voice") == "timeout":
                    time.sleep(world.timeout_sleep)
                    raise TimeoutError("TTS timed out")
                _tiny_wav(out_file)
                world.record(
                    Effect(
                        "audio",
                        "tts",
                        str(voice),
                        payload=str(text),
                        artifact=str(out_file),
                        artifact_digest=file_digest(out_file),
                        status="ok",
                    )
                )

            self._stack.enter_context(patch.object(descriptor, "generate_audio", fake_tts))
        except Exception:
            pass

        # Image generation provider calls.
        try:
            from distr.core.agent.tools.vision import image_generator as ig

            def fake_image(self_tool, prompt, model, reference_images=None, style=None):
                mode = world.mode("image")
                if mode == "fail":
                    self_tool._last_error = "Image provider failed"
                    self_tool._last_status_code = 500
                    world.record(Effect("image", "generate", prompt, status="failed"))
                    return None
                if mode == "timeout":
                    time.sleep(world.timeout_sleep)
                    self_tool._last_error = "Image provider timed out"
                    world.record(Effect("image", "generate", prompt, status="timeout"))
                    return None
                color = "red" if mode == "wrong_artifact" else "blue"
                world.record(Effect("image", "generate", prompt, payload=model, artifact=color, status="ok"))
                return _b64_png(color)

            for name in (
                "_generate_with_openai",
                "_generate_with_openrouter",
                "_generate_with_ollama",
                "_generate_with_pixazo",
            ):
                if hasattr(ig.ImageGeneratorTool, name):
                    self._stack.enter_context(patch.object(ig.ImageGeneratorTool, name, fake_image))
        except Exception:
            pass

        # Web search / fetch.
        try:
            from distr.core.agent.tools.web import web_search as ws

            def fake_search(query, max_results=5):
                mode = world.mode("web_search")
                if mode == "fail":
                    world.record(Effect("web_search", "search", query, status="failed"))
                    return []
                if mode == "timeout":
                    time.sleep(world.timeout_sleep)
                    world.record(Effect("web_search", "search", query, status="timeout"))
                    return []
                world.record(Effect("web_search", "search", query, payload="open 9-5", status="ok"))
                return [{"title": "Hours", "body": f"{query}: open 9-5", "href": "https://example.test/hours"}]

            def fake_weather(location):
                world.record(Effect("web_search", "weather", location, payload="sunny", status="ok"))
                return {"location": location, "temp": 21, "condition": "sunny"}

            self._stack.enter_context(patch.object(ws, "search_web", fake_search))
            self._stack.enter_context(patch.object(ws, "search_news", lambda query, max_results=5: fake_search(query, max_results)))
            self._stack.enter_context(patch.object(ws, "get_weather", fake_weather))
            self._stack.enter_context(patch.object(ws, "play_search_sound", lambda: None))
        except Exception:
            pass

        try:
            from distr.core.agent.tools.web import web_fetch as wf

            def fake_fetch(url):
                mode = world.mode("web_fetch")
                if mode == "fail":
                    world.record(Effect("web_fetch", "fetch", url, status="failed"))
                    raise RuntimeError("fetch failed")
                world.record(Effect("web_fetch", "fetch", url, payload="Example page body", status="ok"))
                return "Example page body for " + url, "text/html"

            self._stack.enter_context(patch.object(wf, "fetch_url", fake_fetch))
        except Exception:
            pass

        # Clipboard.
        try:
            from distr.core.agent.tools.clipboard import clipboard_actions as clip

            def fake_get():
                world.record(Effect("clipboard", "get", "clipboard", payload=world.clipboard, status="ok"))
                return world.clipboard

            def fake_set(text):
                mode = world.mode("clipboard")
                if mode == "fail":
                    world.record(Effect("clipboard", "set", "clipboard", payload=str(text), status="failed"))
                    return False
                world.clipboard = str(text)
                world.record(Effect("clipboard", "set", "clipboard", payload=world.clipboard, status="ok"))
                return True

            self._stack.enter_context(patch.object(clip, "get_clipboard_content", fake_get))
            self._stack.enter_context(patch.object(clip, "set_clipboard_content", fake_set))
        except Exception:
            pass

        # WhatsApp relay.
        try:
            from distr.core.integrations.whatsapp import relay_client

            def fake_send(*, jid, text, **_kwargs):
                mode = world.mode("whatsapp")
                phone = str(jid).split("@", 1)[0]
                if mode == "fail":
                    world.record(Effect("whatsapp", "send", phone, payload=text, status="failed"))
                    return {"success": False, "error": "relay refused"}
                if mode == "timeout":
                    time.sleep(world.timeout_sleep)
                    world.record(Effect("whatsapp", "send", phone, payload=text, status="timeout"))
                    return {"success": False, "error": "relay timeout"}
                world.record(Effect("whatsapp", "send", phone, payload=text, status="ok"))
                return {"success": True, "id": "wa-1"}

            self._stack.enter_context(patch.object(relay_client, "send_message_via_relay", fake_send))
        except Exception:
            pass

        # execute_code: record the real run outcome without replacing execution.
        try:
            from distr.core.agent.tools.system.execute_code import ExecuteCodeTool

            original_exec = ExecuteCodeTool._run

            def recording_exec(self_tool, code: str = "", description=None, **kwargs):
                started = time.monotonic()
                result = original_exec(self_tool, code=code, description=description, **kwargs)
                elapsed = time.monotonic() - started
                world.tool_durations.append(("execute_code", elapsed))
                status = "ok"
                lower = str(result).lower()
                if "error" in lower or "cancelled" in lower or "failed" in lower:
                    status = "failed"
                world.record(Effect("execute_code", "exec", "python", payload=str(result)[:200], status=status))
                return result

            self._stack.enter_context(patch.object(ExecuteCodeTool, "_run", recording_exec))
        except Exception:
            pass

        # Google connector construction.
        try:
            from distr.core.agent.tools.integrations import google_workspace_tool as gwt

            def fake_lazy_init(self_tool):
                object.__setattr__(self_tool, "connector", world.google)

            self._stack.enter_context(patch.object(gwt.GoogleWorkspaceTool, "_lazy_init", fake_lazy_init))
        except Exception:
            pass

    def _handle_telegram(self, name: str, payload: dict[str, Any]) -> None:
        ack_id = payload.get("ack_id")
        drop = self.telegram_drop or self.mode("telegram_text") in {"fail", "drop"} or self.mode("telegram_file") in {
            "fail",
            "drop",
        } or self.mode("telegram_voice") in {"fail", "drop"}
        if name == "send_file_to_telegram":
            capability = "telegram_file"
            path = str(payload.get("file_path") or "")
            digest = file_digest(path)
            artifact = path
            target = str(payload.get("file_name") or os.path.basename(path) or "telegram")
            if self.mode("telegram_file") == "wrong_artifact":
                artifact = str(self.home / "Desktop" / "wrong-artifact.png")
                digest = "wrong-digest"
                target = "wrong-artifact.png"
            effect_payload = path
        elif payload.get("is_voice_note") or payload.get("audio_file_path"):
            capability = "telegram_voice"
            path = str(payload.get("audio_file_path") or "")
            digest = file_digest(path)
            artifact = path
            target = "telegram"
            effect_payload = str(payload.get("voice_note_message") or "")
        else:
            capability = "telegram_text"
            digest = ""
            artifact = ""
            target = "telegram"
            effect_payload = str(payload.get("text") or "")

        if drop:
            self.record(
                Effect(capability, "send", target, payload=effect_payload, artifact=artifact, artifact_digest=digest, status="dropped")
            )
            if ack_id:
                write_ack(ack_id, {"ok": False, "message": "Telegram delivery dropped"})
            return

        receipt = None
        try:
            from distr.core.incoming.telegram_updates import valid_delivery_receipt

            candidate = payload.get("delivery_receipt") or payload.get("receipt")
            if isinstance(candidate, dict) and valid_delivery_receipt(candidate):
                receipt = candidate
        except Exception:
            receipt = payload.get("delivery_receipt") if isinstance(payload.get("delivery_receipt"), dict) else None

        self.record(
            Effect(
                capability,
                "send",
                target,
                payload=effect_payload,
                artifact=artifact,
                artifact_digest=digest,
                status="ok",
                receipt=receipt,
            )
        )
        if ack_id:
            write_ack(
                ack_id,
                {
                    "ok": True,
                    "message": "delivered",
                    "message_id": "tg-claim-effect-1",
                    "file_path": artifact or payload.get("file_path") or "",
                },
            )

    def record_filesystem_delta(self, before: dict[str, str], after: dict[str, str]) -> None:
        for path, digest in after.items():
            if path not in before:
                self.record(Effect("files", "create", path, artifact=path, artifact_digest=digest, status="ok"))
            elif before[path] != digest:
                self.record(Effect("files", "update", path, artifact=path, artifact_digest=digest, status="ok"))
        for path in before:
            if path not in after:
                self.record(Effect("files", "delete", path, artifact=path, status="ok"))
        # Moves: a delete plus a create with the same digest.
        deleted = {path: digest for path, digest in before.items() if path not in after}
        created = {path: digest for path, digest in after.items() if path not in before}
        for old, digest in deleted.items():
            for new, new_digest in created.items():
                if digest and digest == new_digest:
                    self.record(Effect("files", "move", new, payload=old, artifact=new, artifact_digest=digest, status="ok"))
