"""Shared terminal setup for the macOS, Linux, and Windows launchers."""

import argparse
from contextlib import contextmanager
from dataclasses import asdict
import getpass
import hashlib
import importlib.metadata
from importlib.metadata import PackageNotFoundError, version
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from threading import Event
import warnings
import webbrowser


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from distr.core.install_profile import InstallProfile
from distr.core.install_requirements import selected_requirements


MARKER = ROOT / "installer" / ".requirements_installed_profile"
KEY_PAGES = {
    "openai": "https://platform.openai.com/api-keys",
    "openrouter": "https://openrouter.ai/keys",
    "assemblyai": "https://www.assemblyai.com/app",
    "elevenlabs": "https://elevenlabs.io/app/settings/api-keys",
    "anthropic": "https://console.anthropic.com/settings/keys",
    "groq": "https://console.groq.com/keys",
}
CHAT_PROVIDERS = {
    "openai": "OpenAI (ChatGPT API)",
    "openrouter": "OpenRouter",
    "ollama": "Ollama (local)",
    "anthropic": "Anthropic",
    "groq": "Groq",
    "": "Set up chat later",
    "chatgpt": "ChatGPT subscription via signed-in Codex CLI (no API key)",
    "demo": "Offline Demo Mode (no API key, safe practice & dry-run)",
}
STT_PROVIDERS = {
    "assemblyai": "AssemblyAI (cloud)",
    "openai": "OpenAI transcription (cloud)",
    "whisper": "Whisper.cpp base.en (local, 148 MB model)",
    "vosk": "Vosk small English (local, 41 MB model)",
    "": "Set up speech later",
    "parakeet:v3": "Parakeet v3 ONNX (local, 670 MB, 25 languages - recommended)",
    "whisper:small": "Whisper Small ONNX (local, 249 MB, 99 languages)",
    "canary:180m-flash": "Canary 180M Flash ONNX (local, 580 MB, EN/DE/ES/FR)",
    "whisper:turbo": "Whisper Turbo ONNX (local, 1.08 GB, 99 languages)",
}
LOCAL_STT_PROVIDERS = frozenset(
    {"whisper", "vosk", "parakeet:v3", "whisper:small", "canary:180m-flash", "whisper:turbo"}
)
TTS_PROVIDERS = {
    "openai": "OpenAI speech (cloud)",
    "elevenlabs": "ElevenLabs (cloud)",
    "fishaudio": "Fish Audio (cloud)",
    "kokoro": "Kokoro (local, 327 MB voice pack)",
}


@contextmanager
def input_terminal(enabled):
    if not enabled:
        yield None
        return
    if sys.stdin.isatty():
        yield sys.stdin
        return
    try:
        terminal = open("CONIN$" if os.name == "nt" else "/dev/tty", encoding="utf-8")
    except OSError:
        yield None
        return
    with terminal:
        yield terminal


def read_answer(terminal, prompt):
    print(prompt, end="", flush=True)
    value = terminal.readline()
    if not value:
        raise EOFError
    return value.strip()


def pick(terminal, title, choices, default):
    items = list(choices)
    default_key = default if default in items else items[0]
    default_num = items.index(default_key) + 1
    print("\n" + title)
    for position, name in enumerate(items, 1):
        print(f"  {position}. {choices[name]}")
    while True:
        value = read_answer(terminal, f"Choose [{default_num}]: ")
        if not value:
            return default_key
        if value.isascii() and value.isdecimal() and 1 <= int(value) <= len(items):
            return items[int(value) - 1]
        print(f"Enter a number from 1 to {len(items)}.")


def connect(terminal, vendor, keys):
    if vendor not in KEY_PAGES or vendor in keys:
        return True
    while True:
        action = pick(
            terminal,
            f"Connect {vendor}",
            {
                "paste": "Paste an API key",
                "open": "Open the provider's API key page",
                "back": "Choose another provider",
            },
            "paste",
        )
        if action == "back":
            return False
        if action == "open":
            print(KEY_PAGES[vendor])
            webbrowser.open(KEY_PAGES[vendor])
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                value = getpass.getpass(f"{vendor} API key (hidden): ").strip()
            except getpass.GetPassWarning:
                print("Hidden input is unavailable. Reopen setup in a terminal to enter a key.")
                return False
        if value:
            keys[vendor] = value
            return True


def provider(terminal, title, choices, default, keys):
    while True:
        selected = pick(terminal, title, choices, default)
        if connect(terminal, selected, keys):
            return selected


def model(terminal, title, default):
    while True:
        answer = read_answer(terminal, f"{title}{f' [{default}]' if default else ''}: ") or default
        if answer and not answer.startswith("-"):
            return answer
        print("Enter a model ID from your provider.")


def _detect_system_language() -> str:
    """Return lowercase ISO 639-1 language code for the host OS (defaults to 'en')."""
    import locale

    for env_key in ("LC_ALL", "LC_MESSAGES", "LANG"):
        raw = (os.environ.get(env_key) or "").strip()
        if raw and raw.upper() not in ("C", "POSIX", "C.UTF-8"):
            return raw.split(".", 1)[0].split("_", 1)[0].split("-", 1)[0].lower()
    try:
        loc = locale.getlocale()[0] or ""
        if loc and loc.upper() not in ("C", "POSIX"):
            return loc.split("_", 1)[0].split("-", 1)[0].lower()
    except Exception:
        pass
    if sys.platform == "darwin":
        try:
            out = subprocess.check_output(
                ["defaults", "read", "-g", "AppleLocale"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=2,
            ).strip()
            if out:
                return out.split("_", 1)[0].split("-", 1)[0].lower()
        except Exception:
            pass
    return "en"


def _recommended_local_stt(lang: str | None = None) -> str:
    """Pick the smallest high-quality local STT for the user's OS language."""
    code = (lang if lang is not None else _detect_system_language()).strip().lower()
    if not code or code == "en" or code.startswith(("en_", "en-")):
        return "whisper"
    return "whisper:small"


def _choose_zero_key_auto_profile(terminal):
    from distr.core.accounts_discovery import detect_local_accounts

    print("\nScanning signed-in tools and local models on this computer...")
    accounts = detect_local_accounts()
    for line in accounts.summary_lines():
        print(f"  - {line}")
    chat_prov, chat_mod, note = accounts.recommend_zero_key_route()
    print(f"Recommended route: {note}")

    default_stt = _recommended_local_stt()
    stt_choice = pick(
        terminal,
        "Local on-device speech recognition (no API key)",
        {
            "whisper": STT_PROVIDERS["whisper"],
            "whisper:small": STT_PROVIDERS["whisper:small"],
            "parakeet:v3": STT_PROVIDERS["parakeet:v3"],
            "": "Skip speech download for now",
        },
        default_stt,
    )
    tts_choice = ""
    voice = ""
    if stt_choice:
        use_kokoro = pick(
            terminal,
            "Local spoken replies",
            {
                "off": "Off by default (written replies only)",
                "kokoro": TTS_PROVIDERS["kokoro"],
            },
            "off",
        )
        if use_kokoro == "kokoro":
            tts_choice = "kokoro"
            voice = "af_heart"
    detected_lang = _detect_system_language()
    return InstallProfile(chat_prov, chat_mod, stt_choice, "", tts_choice, "", voice, ui_language=detected_lang)


def build_instant_trial_profile(*, base_url: str | None = None, state_path: Path | None = None):
    """Build a zero-key, zero-download 5-minute trial profile backed by Tensology."""
    from distr.core.trial_proxy import start_or_resume_trial

    detected_lang = _detect_system_language()
    session = start_or_resume_trial(base_url=base_url, state_path=state_path, language=detected_lang)
    profile = InstallProfile(
        chat_provider="openrouter",
        chat_model=session.llm_model,
        stt_provider="openai" if session.stt_enabled else "",
        stt_model="whisper-1" if session.stt_enabled else "",
        tts_provider=session.tts_provider,
        tts_model=session.tts_model,
        voice=session.tts_voice,
        trial_mode=True,
        ui_language=detected_lang,
    )
    return profile, {"trial": session.token}


def choose_profile(terminal):
    if terminal is None:
        print("Installing core only. Run setup again with --setup-providers to connect providers.")
        return InstallProfile("", ""), {}

    from distr.core.agent.constants import DEFAULT_MODELS, DEFAULT_OPENAI_WHISPER_MODEL
    DEFAULT_OPENAI_TTS_MODEL = "gpt-4o-mini-tts"

    print("\nDecisionsAI first-run setup")
    keys = {}
    mode = pick(
        terminal,
        "How would you like to set up DecisionsAI?",
        {
            "quick": "Quick Setup: one OpenAI API key for chat, transcription, and voice",
            "manual": "Manual Setup: choose each provider and model",
            "later": "Install core and connect providers later",
            "auto": "Zero-Key Setup: auto-detect signed-in ChatGPT (Codex), local Ollama, or offline Demo",
            "trial": "Instant Free Trial (5 min): DeepSeek + Fish Audio voice, no API key or model download",
        },
        "quick",
    )
    if mode == "quick" and connect(terminal, "openai", keys):
        profile = InstallProfile(
            "openai",
            DEFAULT_MODELS["openai"],
            "openai",
            DEFAULT_OPENAI_WHISPER_MODEL,
            "openai",
            DEFAULT_OPENAI_TTS_MODEL,
            "alloy",
        )
    elif mode == "later":
        profile = InstallProfile("", "")
    elif mode == "auto":
        profile = _choose_zero_key_auto_profile(terminal)
    elif mode == "trial":
        profile, keys = build_instant_trial_profile()
    else:
        profile = choose_manual_profile(terminal, keys)
    print(f"\nChat: {CHAT_PROVIDERS[profile.chat_provider]}{f' / {profile.chat_model}' if profile.chat_model else ''}")
    print("Transcription: " + " / ".join(filter(None, (STT_PROVIDERS[profile.stt_provider], profile.stt_model))))
    print(
        "Speech: "
        + " / ".join(
            filter(
                None,
                (
                    TTS_PROVIDERS.get(profile.tts_provider, "Set up later"),
                    profile.tts_model,
                    profile.voice,
                ),
            )
        )
    )
    print(f"Audio: {profile.input_device} / {profile.output_device}")
    if profile.download_ollama:
        print(f"Ollama: download {profile.chat_model} (can be several GB)")
    if (
        pick(
            terminal,
            "Apply these settings and install the selected dependencies?",
            {"install": "Install and save settings", "cancel": "Cancel setup"},
            "install",
        )
        == "cancel"
    ):
        raise InterruptedError
    return profile, keys


def choose_manual_profile(terminal, keys):
    from distr.core.agent.constants import (
        DEFAULT_ASSEMBLYAI_MODEL,
        DEFAULT_MODELS,
        DEFAULT_OPENAI_WHISPER_MODEL,
        KOKORO_VOICES,
        VALID_ASSEMBLYAI_MODELS,
        VALID_OPENAI_TRANSCRIPTION_MODELS,
    )
    DEFAULT_OPENAI_TTS_MODEL = "gpt-4o-mini-tts"
    VALID_OPENAI_TTS_MODELS = ("gpt-4o-mini-tts", "tts-1", "tts-1-hd")

    def voices_for_openai_tts_model(_model_name):
        return ("alloy", "ash", "coral", "echo", "fable", "nova", "onyx", "sage", "shimmer")

    chat_defaults = {
        **DEFAULT_MODELS,
        "chatgpt": "codex-default",
        "demo": "offline-practice",
    }
    chat = provider(terminal, "1. Chat provider", CHAT_PROVIDERS, "", keys)
    chat_model = model(terminal, "Chat model ID", chat_defaults.get(chat, "")) if chat else ""
    download_ollama = False
    if chat == "ollama" and shutil.which("ollama"):
        download_ollama = (
            pick(
                terminal,
                "Local Ollama model",
                {
                    "later": "Use an installed model or download it later",
                    "download": f"Download {chat_model} now (can be several GB)",
                },
                "later",
            )
            == "download"
        )
    stt = provider(terminal, "2. Speech to text", STT_PROVIDERS, "", keys)
    stt_model = ""
    if stt == "assemblyai":
        stt_model = pick(
            terminal,
            "Transcription model",
            {item: item for item in VALID_ASSEMBLYAI_MODELS},
            DEFAULT_ASSEMBLYAI_MODEL,
        )
    if stt == "openai":
        stt_model = pick(
            terminal,
            "Transcription model",
            {item: item for item in VALID_OPENAI_TRANSCRIPTION_MODELS},
            DEFAULT_OPENAI_WHISPER_MODEL,
        )

    tts = tts_model = voice = ""
    if stt:
        tts = provider(terminal, "3. Text to speech", TTS_PROVIDERS, "openai", keys)
        if tts == "openai":
            tts_model = pick(
                terminal,
                "Voice model",
                {item: item for item in VALID_OPENAI_TTS_MODELS},
                DEFAULT_OPENAI_TTS_MODEL,
            )
            voice = pick(
                terminal,
                "Voice",
                {item: item for item in sorted(voices_for_openai_tts_model(tts_model))},
                "alloy",
            )
        elif tts == "elevenlabs":
            tts_model = model(terminal, "Voice model ID", "eleven_flash_v2_5")
            voice = model(terminal, "Voice ID from your ElevenLabs account", "")
        else:
            voice = pick(terminal, "Kokoro voice", KOKORO_VOICES, "af_heart")

    print("\n4. Audio devices")
    print("System Default follows your operating system when headphones or microphones change.")
    input_device = read_answer(terminal, "Microphone name [System Default]: ") or "System Default"
    output_device = read_answer(terminal, "Speaker name [System Default]: ") or "System Default"
    return InstallProfile(
        chat,
        chat_model,
        stt,
        stt_model,
        tts,
        tts_model,
        voice,
        input_device,
        output_device,
        download_ollama,
    )


def _find_uv_binary() -> str | None:
    managed = Path.home() / ".decisions" / "runtime" / "bin" / "uv"
    if managed.is_file() and os.access(managed, os.X_OK):
        return str(managed)
    return shutil.which("uv")


def install_packages(requirements):
    with tempfile.TemporaryDirectory(prefix="decisions-install-") as directory:
        requirements_file = Path(directory) / "requirements.txt"
        requirements_file.write_text("\n".join(requirements) + "\n", encoding="utf-8")
        env = {**os.environ, "DEBUG": "0"}
        uv_bin = _find_uv_binary()
        if uv_bin and os.environ.get("DECISIONS_DISABLE_UV_PIP") != "1":
            res = subprocess.run(
                [uv_bin, "pip", "install", "--python", sys.executable, "-r", str(requirements_file)],
                check=False,
                env=env,
            )
            if res.returncode == 0:
                return
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "-r", str(requirements_file)],
            check=True,
            env=env,
        )


def requirements_missing(requirements):
    for requirement in requirements:
        if requirement.startswith("--"):
            continue
        name = requirement.partition("[")[0]
        for separator in (" ", ">", "<", "=", "!", "~", ";"):
            name = name.partition(separator)[0]
        try:
            version(name)
            dist = importlib.metadata.distribution(name)
            installer_marker = dist.read_text("INSTALLER")
            if installer_marker is not None and not installer_marker.strip():
                return True
        except PackageNotFoundError:
            return True
    return False


def install_speech_models(profile):
    local_stt = profile.stt_provider in LOCAL_STT_PROVIDERS
    local_tts = profile.tts_provider == "kokoro"
    if not (local_stt or local_tts):
        return

    from distr.core.packaged_stt import cached_model_path, download_model
    from distr.core.paths import user_data_root

    def fetch(engine):
        previous = -1
        show_bar = sys.stdout.isatty()

        def progress(received, total):
            nonlocal previous
            percent = received * 100 // max(1, total)
            if show_bar and percent != previous:
                width = 24
                filled = percent * width // 100
                bar = "#" * filled + "-" * (width - filled)
                print(
                    f"\r[{bar}] {percent:3d}%  {received / 1e6:6.1f} / {total / 1e6:.1f} MB",
                    end="",
                    flush=True,
                )
                previous = percent

        try:
            download_model(engine, progress, Event())
        finally:
            if previous >= 0:
                print()
        print("Model verified and installed.", flush=True)

    if local_stt and not cached_model_path(profile.stt_provider):
        print(f"Downloading {STT_PROVIDERS[profile.stt_provider]}...", flush=True)
        fetch(profile.stt_provider)
    if local_tts and not all(
        (user_data_root() / "models" / filename).is_file()
        for filename in ("kokoro-v1.0.onnx", "voices-v1.0.bin")
    ):
        print("Downloading the Kokoro voice pack...", flush=True)
        fetch("kokoro")


def install_models(profile):
    install_speech_models(profile)
    if profile.download_ollama:
        subprocess.run(["ollama", "pull", profile.chat_model], check=True)


def install_step(operation, argument, terminal, label):
    while True:
        try:
            operation(argument)
            return
        except InterruptedError:
            raise
        except (OSError, ValueError, subprocess.CalledProcessError) as exc:
            if terminal is None:
                raise
            print(f"\n{label} failed. {exc}", file=sys.stderr)
        if pick(terminal, label, {"retry": "Retry", "cancel": "Cancel setup"}, "cancel") == "cancel":
            raise InterruptedError("Setup cancelled.")


def apply_profile(profile, keys, existing, configure, terminal):
    requirements = selected_requirements(
        ROOT / "requirements.txt", stt=profile.stt_provider, tts=profile.tts_provider
    )
    if sys.platform == "darwin":
        requirements.append("pyobjc-framework-Cocoa")
    fingerprint = hashlib.sha256("\n".join(requirements).encode()).hexdigest()
    if not existing or fingerprint != existing["requirements"] or requirements_missing(requirements):
        print("\nInstalling DecisionsAI and selected provider libraries...", flush=True)
        install_step(install_packages, requirements, terminal, "Installing provider libraries")
    if configure or existing is None:
        install_step(install_models, profile, terminal, "Preparing local models")
        from distr.core.utils import save_settings_to_db

        save_settings_to_db(profile.settings(keys))
        print("\nSetup complete. You can update your choices in Settings.")
        if profile.chat_provider == "ollama" and not profile.download_ollama:
            if not shutil.which("ollama"):
                print("Install Ollama from https://ollama.com/download.")
            print(f"Local chat uses your Ollama server. If needed, run: ollama pull {profile.chat_model}")
        try:
            from distr.core.antigravity_cli_setup import ensure_antigravity_cli

            ensure_antigravity_cli()
        except Exception as exc:
            print(f"  Warning: Antigravity CLI (agy) setup skipped: {exc}")
    MARKER.parent.mkdir(parents=True, exist_ok=True)
    pending = MARKER.with_suffix(".pending")
    pending.write_text(
        json.dumps({"choices": asdict(profile), "requirements": fingerprint}),
        encoding="utf-8",
    )
    pending.replace(MARKER)


def run(configure=False, interactive=True, instant_trial=False):
    existing = json.loads(MARKER.read_text(encoding="utf-8")) if MARKER.is_file() else None
    if existing is not None and not configure and not instant_trial:
        apply_profile(InstallProfile(**existing["choices"]), {}, existing, False, None)
        return
    if instant_trial:
        profile, keys = build_instant_trial_profile()
        apply_profile(profile, keys, existing, True, None)
        return
    with input_terminal(interactive) as terminal:
        if configure and terminal is None:
            raise InterruptedError("Provider setup requires an interactive terminal.")
        profile, keys = choose_profile(terminal)
        apply_profile(profile, keys, existing, configure, terminal)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--configure", action="store_true")
    parser.add_argument("--non-interactive", action="store_true")
    parser.add_argument(
        "--instant",
        action="store_true",
        help="Start with the 5-minute hosted Tensology trial (DeepSeek + Fish Audio, zero keys, zero model downloads).",
    )
    args = parser.parse_args()
    instant_trial = args.instant or os.environ.get("DECISIONS_INSTANT_TRIAL") == "1"
    try:
        run(args.configure, not args.non_interactive, instant_trial=instant_trial)
    except (KeyboardInterrupt, EOFError, InterruptedError) as exc:
        print(f"\n{exc or 'Setup cancelled.'} Run the installer again to continue.", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError:
        print(
            "\nA dependency or model could not be installed. Review the error above and rerun setup.",
            file=sys.stderr,
        )
        return 1
    except (OSError, ValueError) as exc:
        print(f"\nSetup could not finish. {exc}. Run the installer again to retry.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
