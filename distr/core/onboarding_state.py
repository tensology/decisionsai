"""Resumable onboarding state machine and explicit data-recipient disclosure gate.

Adapted from Freefall's `OnboardingFlow` and `ShareView` (MIT):
- Persists `onboarding_resume_step` across macOS's mandatory Screen Recording
  quit-and-reopen cycle so users land right back on the step they were completing.
- Enforces a plain-language data-recipient disclosure gate: no cloud provider
  receives screen frames, accessibility text, or voice audio until that exact
  vendor has been disclosed and accepted (and re-prompts if a new cloud vendor
  is configured later). Local-only routes (`ollama`, `demo`, `parakeet:v3`,
  `kokoro`) require zero external disclosure.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path
from typing import Iterable

ONBOARDING_STEPS: tuple[str, ...] = ("agent", "disclosure", "permissions", "voice", "practice", "done")
LOCAL_ONLY_VENDORS: frozenset[str] = frozenset(
    {
        "",
        "local",
        "demo",
        "ollama",
        "kokoro",
        "vosk",
        "whisper",
        "parakeet",
        "parakeet:v3",
        "canary",
        "canary:180m-flash",
        "whisper_onnx_small",
        "whisper:small",
        "whisper_onnx_turbo",
        "whisper:turbo",
    }
)
VENDOR_LABELS: dict[str, str] = {
    "openai": "OpenAI",
    "chatgpt": "OpenAI (via your signed-in ChatGPT Codex CLI)",
    "openrouter": "OpenRouter (and the selected upstream model host)",
    "anthropic": "Anthropic",
    "gemini": "Google Gemini",
    "groq": "Groq",
    "assemblyai": "AssemblyAI",
    "elevenlabs": "ElevenLabs",
}


def default_state_path() -> Path:
    raw = (os.environ.get("DECISIONS_DB_DIR") or "").strip()
    base = Path(raw).expanduser() if raw else (Path.home() / ".decisions")
    return base / "onboarding_state.json"


def normalize_cloud_vendors(vendors: Iterable[str]) -> list[str]:
    out: set[str] = set()
    for v in vendors:
        clean = (v or "").strip().lower()
        if clean and clean not in LOCAL_ONLY_VENDORS:
            out.add(clean)
    return sorted(out)


@dataclass
class OnboardingState:
    resume_step: str = "agent"
    completed: bool = False
    accepted_vendors: list[str] = field(default_factory=list)
    capture_scope: str = "app"  # "app" (Private target-app window mask) | "screen" (whole display)
    private_app: str = ""
    execution_mode: str = "background"  # "dry-run" | "background" | "drive" | "guide"
    practice_completed: bool = False
    practice_steps: dict[str, bool] = field(default_factory=dict)

    def needs_disclosure_for(self, active_vendors: Iterable[str]) -> list[str]:
        accepted = {v.lower() for v in self.accepted_vendors}
        return [v for v in normalize_cloud_vendors(active_vendors) if v not in accepted]

    def accept_disclosure_for(self, active_vendors: Iterable[str]) -> None:
        merged = {v.lower() for v in self.accepted_vendors} | set(normalize_cloud_vendors(active_vendors))
        self.accepted_vendors = sorted(merged)

    def advance_to(self, step: str) -> None:
        if step not in ONBOARDING_STEPS:
            raise ValueError(f"Unknown onboarding step: {step!r}")
        self.resume_step = step
        if step == "done":
            self.completed = True


def load_onboarding_state(path: Path | None = None) -> OnboardingState:
    target = path or default_state_path()
    if not target.is_file():
        return OnboardingState()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return OnboardingState()
        step = str(raw.get("resume_step") or "agent")
        if step not in ONBOARDING_STEPS:
            step = "agent"
        return OnboardingState(
            resume_step=step,
            completed=bool(raw.get("completed", False)),
            accepted_vendors=[str(x).lower() for x in (raw.get("accepted_vendors") or []) if x],
            capture_scope="screen" if raw.get("capture_scope") == "screen" else "app",
            private_app=str(raw.get("private_app") or ""),
            execution_mode=str(raw.get("execution_mode") or "background"),
            practice_completed=bool(raw.get("practice_completed", False)),
            practice_steps={
                str(k): bool(v)
                for k, v in (raw.get("practice_steps") or {}).items()
                if isinstance(raw.get("practice_steps"), dict)
            },
        )
    except Exception:
        return OnboardingState()


def save_onboarding_state(state: OnboardingState, path: Path | None = None) -> Path:
    target = path or default_state_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(asdict(state), indent=2), encoding="utf-8")
    os.replace(tmp, target)
    return target


def format_disclosure_summary(
    *,
    chat_vendor: str,
    stt_vendor: str,
    tts_vendor: str,
    capture_scope: str = "app",
    private_app: str = "",
) -> dict[str, str]:
    """Build plain-language 'What leaves this Mac' disclosure copy before connecting any provider."""
    cloud = normalize_cloud_vendors((chat_vendor, stt_vendor, tts_vendor))
    scope_line = (
        f"Only {private_app or 'the selected target app'}'s windows (everything outside masked black); password fields never read."
        if capture_scope == "app"
        else "Active display frames and frontmost accessibility labels; password fields never read."
    )
    voice_line = (
        "Stays on this Mac (local ONNX / offline model)."
        if stt_vendor.strip().lower() in LOCAL_ONLY_VENDORS
        else f"Sent to {VENDOR_LABELS.get(stt_vendor.strip().lower(), stt_vendor)} only while you speak."
    )
    if not cloud:
        headline = "Everything stays on this Mac. No cloud providers are configured."
    else:
        names = ", ".join(VENDOR_LABELS.get(v, v) for v in cloud)
        headline = f"DecisionsAI sends only requested turns to: {names}."
    return {
        "headline": headline,
        "screen_and_ax": scope_line,
        "voice_input": voice_line,
        "cloud_recipients": ", ".join(VENDOR_LABELS.get(v, v) for v in cloud) or "None (100% local)",
    }


MAGIC_MOMENT_STEPS: tuple[dict[str, str], ...] = (
    {
        "id": "mic_check",
        "title": "Hold Option+Command and say hello",
        "detail": "Verifies your microphone and Push-to-Talk shortcut.",
    },
    {
        "id": "first_turn",
        "title": "Ask one quick question",
        "detail": "Try asking what is on your screen or today's date.",
    },
    {
        "id": "voice_reply",
        "title": "Hear the live voice reply",
        "detail": "Confirms your speaker and active TTS voice work end to end.",
    },
)


def magic_moment_status(state: OnboardingState) -> dict:
    """Return compact progress for the 60-second First Magic Moment practice bar."""
    done_map = state.practice_steps or {}
    steps = [
        {**step, "done": bool(state.practice_completed or done_map.get(step["id"], False))}
        for step in MAGIC_MOMENT_STEPS
    ]
    completed_count = sum(1 for s in steps if s["done"])
    return {
        "show": (not state.practice_completed) and (state.resume_step == "practice" or not state.completed),
        "practice_completed": bool(state.practice_completed),
        "resume_step": state.resume_step,
        "completed_count": completed_count,
        "total_count": len(steps),
        "steps": steps,
    }
