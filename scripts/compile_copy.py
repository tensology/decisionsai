#!/usr/bin/env python3
"""Compile DecisionsAI copy surfaces from the single canonical content/narrative.json.

Targets synced:
  1. VERSION
  2. distr/gui/dialogs/about.py (about_paragraphs_text only)
  3. README.md
  4. CHANGELOG.md (intro section above the first version heading)
  5. content/website_copy.json (turnkey payload for decisions.tensology.com)

Zero external dependencies (Python stdlib only).
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NARRATIVE_PATH = ROOT / "content" / "narrative.json"


def load_narrative() -> dict:
    return json.loads(NARRATIVE_PATH.read_text(encoding="utf-8"))


def sync_version(data: dict) -> None:
    version = data["product"]["version"].strip()
    (ROOT / "VERSION").write_text(f"{version}\n", encoding="utf-8")


def sync_about_py(data: dict) -> None:
    about_path = ROOT / "distr" / "gui" / "dialogs" / "about.py"
    source = about_path.read_text(encoding="utf-8")
    paragraphs: list[str] = data["about_spoken_draft"]

    lines = ["        about_paragraphs_text = ["]
    for p in paragraphs:
        escaped = p.replace("\\", "\\\\").replace('"', '\\"')
        lines.append(f'            "{escaped}",')
    lines.append("        ]")
    replacement = "\n".join(lines)

    pattern = re.compile(
        r"        about_paragraphs_text = \[\n[\s\S]*?\n        \]",
        flags=re.M,
    )
    if not pattern.search(source):
        raise RuntimeError("Could not locate about_paragraphs_text block in distr/gui/dialogs/about.py")

    updated = pattern.sub(replacement, source, count=1)
    about_path.write_text(updated, encoding="utf-8")


def render_readme(data: dict) -> str:
    p = data["product"]
    pos = data["positioning"]
    pillars = {item["id"]: item for item in data["three_pillars"]}
    ver = p["version"]

    return f"""https://github.com/user-attachments/assets/cba7775e-f61e-4625-aefd-76417e72ca33

<h1 align="center">{p["name"]}</h1>

<p align="center"><strong>{pos["short_tagline"]}</strong></p>

<p align="center">
  <img src="https://img.shields.io/badge/macOS-14.0%2B-black?style=flat-square&logo=apple" alt="macOS" />
  <img src="https://img.shields.io/badge/Windows-10%2B-black?style=flat-square&logo=windows" alt="Windows" />
  <img src="https://img.shields.io/badge/Linux-black?style=flat-square&logo=linux" alt="Linux" />
  <img src="https://img.shields.io/badge/Python-3.12-blue?style=flat-square&logo=python" alt="Python 3.12" />
  <a href="LICENSE.md"><img src="https://img.shields.io/badge/license-MIT-blue?style=flat-square" alt="MIT License" /></a>
</p>

<p align="center">
  <a href="{p["website"]}"><strong>Website</strong></a> ·
  <a href="#basejump-live"><strong>Basejump Live</strong></a> ·
  <a href="#development-and-video-studio"><strong>Development</strong></a> ·
  <a href="#the-mobile-remote-control"><strong>Remote App</strong></a> ·
  <a href="#install"><strong>Install</strong></a> ·
  <a href="CHANGELOG.md"><strong>Changelog</strong></a>
</p>

**Current version: {ver}.** {pos["canonical_definition"]} See the [changelog](CHANGELOG.md) for full release notes.

## Why DecisionsAI exists

Most people using AI today juggle half a dozen windows, subscriptions, and chat apps with no shared memory. Others burn their weekends trying to duct-tape a homemade Jarvis or custom AI OS in their garage.

DecisionsAI puts your whole stack under one roof with **zero vendor lock-in**. Keep the coding tools and models you already like. Route fast everyday work to free local models, and call frontier models only when a task earns it.

Everything is local-first and swappable. Speech recognition, voices, project memory, and local models can stay privately on your machine. Cloud models and external accounts are strictly opt-in.

![DecisionsAI Agents showing a sample conversation that sends a checkout fix to Development](assets/readme/chat.webp)

## Three pillars, one workspace

### 1. {pillars["talk_and_see"]["label"]}: {pillars["talk_and_see"]["headline"]}
{pillars["talk_and_see"]["summary"]}

### 2. {pillars["build_and_ship"]["label"]}: {pillars["build_and_ship"]["headline"]}
{pillars["build_and_ship"]["summary"]}

### 3. {pillars["control_anywhere"]["label"]}: {pillars["control_anywhere"]["headline"]}
{pillars["control_anywhere"]["summary"]}

## Start with the Oracle

The Oracle is a small floating desktop avatar that stays above your windows. It is the fastest way to drive DecisionsAI:

- Hold **Option + Command** on macOS to speak to the agent or start a task.
- Hold **Control + Command** to dictate cleanly into any app in front of you.
- Right-click the Oracle to toggle **Basejump Live**, switch listening modes, or open **Agents**, **Development**, **Settings**, **Mermaid History**, and **About DecisionsAI**.
- Customize avatars, Winamp-style skins, voices, shortcuts, and audio devices in **Settings**.

![The DecisionsAI Skins picker showing Oracle, Hayley, Llama, and other avatars](assets/readme/avatar.webp)

## Basejump Live

**Basejump Live** is DecisionsAI's real-time voice and screen co-pilot. It is built for speed, accuracy, and daily cost control:

- **Sub-5ms local OCR + Accessibility targeting**: Pairs on-device Apple Neural Engine OCR with live macOS Accessibility checks. It verifies what is under the pointer before clicking instead of guessing from slow screenshots.
- **Non-hijacking green-ring cursor**: Works alongside you in the background and yields immediately when you move your mouse.
- **High-contrast visual overlays & Mermaid diagrams**: Draws arrows, boxes, circles, numbered steps, and readable cards that auto-switch contrast for dark or light screens. Both Basejump Live and the Oracle can pop open live Mermaid diagrams on demand.
- **Cost and speed controls**: Drops idle video frames and handles local voice reflexes (scrolling, next/previous, window switching) with zero cloud round-trip. Hot-swap live voices anytime and hear a session time-and-cost summary when you stop.

### How to enable Basejump Live

1. Open **Settings -> Basejump Live** in the local web UI.
2. Add your **Google Gemini** API key under **Settings -> LLMs**, or pick your preferred live provider.
3. Grant macOS **Screen Recording** and **Accessibility** permissions when prompted. You can run the built-in local speed test right inside **Settings -> Basejump Live**.
4. Right-click the floating **Oracle** and check **Basejump Live** to start. Uncheck it anytime to stop and hear your session summary.

## Development and video studio

Quick questions stay in **Agents**. Larger software and media projects belong in **Development**, where your coding harnesses, reusable skills, boards, and video studio share one workspace across Codex, Claude Code, Cursor, Antigravity, Pi, Hermes, OpenCode, Cline, Warp, and local Ollama.

| Surface | What it does |
|---|---|
| **Planning** | Turn ideas into sitemaps, layered visual plans, wireframes, and deduplicated tickets |
| **Incoming** | Review requests from Gmail, MailShot, WhatsApp, and proactive checks before they become work |
| **Boards** | Agile and Kanban ticket flow from Backlog through QA and Complete, with Jira and Trello sync |
| **Threads & Harnesses** | Durable threads with ECC harnesses, reusable skills, live step checklists, sticky Overview card, and slide-over Diff Viewer |
| **Terminals** | Watch live coding CLI and harness sessions side by side |
| **Cutroom & Lepton** | Built-in 60fps AI video studio with NLE timeline, waveforms, voiceovers, auto-transcription, Lepton routing, Blender 3D layers, and WYSIWYG export |
| **Reports** | Review time entries, calendar blocks, file changes, and verification results |

![The Development workspace showing live threads, humanized date badges, and the sticky Overview card](assets/readme/development.webp)

## The Mobile Remote Control

DecisionsAI ships with a full mobile remote control over **Telegram** and the built-in **Remote** web app:

- **Live desktop viewing and control**: Watch your monitors in real time over WebRTC. Tap to click, scroll, type with the expandable keyboard, switch monitors, and transfer files.
- **Voice and chat from anywhere**: Send text, voice notes, screenshots, or documents over Telegram and get spoken or written updates back.
- **Steer active development**: Approve or deny tool actions inline in Telegram, inspect active Boards and Threads, and keep long coding runs moving while away from your desk.

<p>
  <a href="assets/readme/mobile.webp"><img src="assets/readme/mobile.webp" alt="Computer view with the keyboard collapsed and monitor controls visible" width="240" /></a>
  <a href="assets/readme/remote-keyboard.webp"><img src="assets/readme/remote-keyboard.webp" alt="Computer view with the on-screen keyboard expanded" width="240" /></a>
  <a href="assets/readme/remote-app-view.webp"><img src="assets/readme/remote-app-view.webp" alt="App view showing a sample ticket in motion on Boards" width="240" /></a>
</p>

### How to enable Telegram and the Remote App

1. Message `@BotFather` on Telegram to create a bot (`/newbot`) and copy the bot token.
2. In DecisionsAI, open **Settings -> Advanced** (Telegram section), paste the token, and enable Telegram.
3. Message your new bot on Telegram to pair your account.
4. Send `remote` to your bot anytime to get your secure link to the **Remote** app.

## Connect your tools

Configure everything in one place through the local Settings UI:

- **Google Workspace (Gmail, Drive, Calendar)**: Connect via OAuth in **Settings -> Third Party Vendors** to triage mail, draft replies, search Drive, and manage calendar events.
- **MailShot and WhatsApp**: Link [MailShot](https://github.com/tensology/mailshot) or scan the WhatsApp Web QR code under **Settings -> Third Party Vendors**. Selected chats can feed into **Development -> Incoming**, and outbound replies stay drafts until you approve them.
- **LLMs, Voice, and Live Leaderboard**: Connect local Ollama models or cloud providers (OpenAI, Anthropic, Google Gemini, OpenRouter, Groq, NVIDIA, DeepSeek, KiloCode, Kie.ai, ElevenLabs, Fish Audio, AssemblyAI) in **Settings -> LLMs**. Use the built-in **LLM Leaderboard** to balance cost and quality per role.
- **MCP Servers**: Connect external MCP servers or enable DecisionsAI's loopback MCP server (`/mcp/`) under **Settings -> MCP Servers**.
- **Initiative and Automations**: Set monitored site URLs and quiet hours in **Settings -> Initiative**, or schedule recurring automations in **Development**.

## How it fits together

```text
Oracle, Basejump Live, Agents, Telegram, WhatsApp, Remote App
                             |
                      DecisionsAI Agent
                             |
           project + ticket + Development thread
                             |
    local reflexes, native OCR/AX, coding harnesses, or MCP tools
                             |
         files, apps, models, Cutroom, and external services
                             |
               verification, report, and MemPalace
```

Key repository directories:

- `distr/core`: agent pipeline, Basejump Live engine, models, voice, safety gates, MemPalace, and planning/Cutroom services
- `distr/gui`: Oracle, Basejump overlays, About and Splash dialogs, tray menu, and local FastAPI web UI
- `native`: native macOS Swift/Apple Neural Engine OCR (`ane_ocr`), Metal Oracle shell, and Rust helpers
- `sidecar`: Go desktop sidecar for fast keyboard, mouse, screen, and Accessibility actions
- `plugins` and `skills`: IDE adapters, capability packs, and agent instructions
- `tests`: unit, integration, and browser-facing regression suites

## Shared memory (MemPalace)

DecisionsAI ships with a local **MemPalace** memory hub (enabled by default on macOS, loopback-only on `127.0.0.1:8766`). DecisionsAI, Claude Code, Codex, Cursor, and Kilo can share project context and durable decisions without leaving your machine.

```bash
python -m distr.core.mempalace.installer status
python -m distr.core.mempalace.installer install
python -m distr.core.mempalace.installer uninstall
```

Set `DECISIONS_MEMPALACE_HUB=0` to run in-process or `DECISIONS_MEMPALACE_HARNESS_WIRING=0` to skip external harness config wiring.

## Install

### One line (macOS / Linux)

```bash
{p["install"]["unix"]}
```

On Windows (PowerShell):

```powershell
{p["install"]["windows"]}
```

First run launches a guided 4-step setup wizard. It discovers local tools automatically and recommends zero-key local Ollama plus on-demand local speech out of the box. To revisit setup anytime, run `./decisions --setup-providers` (or `decisions.bat --setup-providers` on Windows), or run `python -m distr.core.doctor` for a full health check.

### From source

```bash
git clone --depth 1 --no-tags {p["repo"]}.git
cd decisionsai
```

| Platform | Start command |
|---|---|
| macOS | Double-click `decisions.app`, or run `./bin/decisions.sh` |
| Windows | Run `bin/decisions.bat` or `bin/decisions.ps1` |
| Linux | Run `./decisions` |

Python 3.12, FFmpeg, and PortAudio are the main system requirements. Local models generally need at least 8 GB RAM.

To prepare a source checkout manually inside an existing Python 3.12 virtual environment:

```bash
python -m pip install -r requirements.txt
python bin/setup.py
python bin/start.py
```

### Update an existing installation

Open **Settings -> General & Audio -> On Startup**. For Git installations, **Update and restart** appears whenever a new commit is available on `origin/main`.

## Running tests

```bash
python -m pytest
```

## Privacy and safety

- No desktop telemetry is enabled by default.
- Local models, speech recognition, voices, OCR, and MemPalace memory stay on your machine.
- Cloud providers receive only the requests you explicitly send through them.
- Four-tier safety guardrails ask for confirmation before irreversible actions (sending emails, deleting files, spending money, or running destructive commands).
- Pressing **Escape twice** immediately halts any active desktop run.

Read the current [Privacy Policy](https://decisions.tensology.com/privacy) and [Terms and Conditions](https://decisions.tensology.com/terms) before connecting external accounts or sensitive data.

## About DecisionsAI

![About DecisionsAI on macOS, showing version {ver} and the Local is Lekker llama artwork](assets/readme/about.webp)

## Contributing

Issues and pull requests are welcome. Check existing issues before opening a duplicate and keep changes focused enough to review and verify.

## License

DecisionsAI is licensed under the [MIT License](LICENSE.md). Third-party components and assets remain subject to their own notices and licences.

> {p["no_token_notice"]}
"""


def sync_readme(data: dict) -> None:
    (ROOT / "README.md").write_text(render_readme(data), encoding="utf-8")


def sync_changelog_intro(data: dict) -> None:
    changelog_path = ROOT / "CHANGELOG.md"
    existing = changelog_path.read_text(encoding="utf-8")

    # Preserve everything starting from the first release heading `## [`
    match = re.search(r"^## \[", existing, flags=re.M)
    if not match:
        raise RuntimeError("Could not find first release heading in CHANGELOG.md")
    releases_body = existing[match.start():]

    pos = data["positioning"]
    pillars = {item["id"]: item for item in data["three_pillars"]}

    intro = f"""# DecisionsAI Changelog

## What is DecisionsAI?

{pos["canonical_definition"]}

**{pillars["talk_and_see"]["label"]}**: Speak to your floating desktop assistant, dictate into any app, or turn on Basejump Live for a real-time screen co-pilot with local OCR and high-contrast overlays.

**{pillars["build_and_ship"]["label"]}**: Plan projects, manage tickets and boards, run your coding agents side by side with shared local memory and diff reviews, or edit AI video at 60fps in Cutroom.

**{pillars["control_anywhere"]["label"]}**: Pair Telegram to view and control your desktop live over WebRTC, approve sensitive actions inline, and steer active coding runs from your phone.

### Get started

- [Install DecisionsAI](https://github.com/tensology/decisionsai#install) and open the floating Oracle, Agents, or Development.
- Connect local models, cloud providers, or coding harnesses in **Settings**.
- Hold `Option + Command` on macOS to talk to DecisionsAI, or `Control + Command` to dictate into any app.
- Link Telegram under **Settings -> Advanced**, then send `remote` to your bot for live mobile control.

"""
    new_content = intro + releases_body
    if new_content != existing:
        changelog_path.write_text(new_content, encoding="utf-8")


def generate_website_bundle(data: dict) -> None:
    bundle = {
        "generated_from": "content/narrative.json",
        "product": data["product"],
        "hero": {
            "tagline": data["positioning"]["short_tagline"],
            "definition": data["positioning"]["canonical_definition"],
            "anti_lock_in": data["positioning"]["anti_lock_in_thesis"],
            "install": data["product"]["install"],
        },
        "role_lenses": data["role_lenses"],
        "three_pillars": data["three_pillars"],
        "proof_ledger": data["proof_ledger"],
        "site_fixes_required": [
            "Replace stale `~/.decisionsai/` path references with `~/.decisions/`.",
            "Remove retired `14+ step workflows` marketing copy.",
            f"Deploy updated CHANGELOG.md (v{data['product']['version']}) via `./scripts/deploy_changelog_to_site.sh`.",
            "Add Basejump Live, Cutroom, MemPalace, and WebRTC Remote to homepage features.",
        ],
    }
    out_path = ROOT / "content" / "website_copy.json"
    out_path.write_text(json.dumps(bundle, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    data = load_narrative()
    sync_version(data)
    sync_about_py(data)
    sync_readme(data)
    sync_changelog_intro(data)
    generate_website_bundle(data)
    print("Compiled copy surfaces from content/narrative.json:")
    print("  - VERSION")
    print("  - distr/gui/dialogs/about.py")
    print("  - README.md")
    print("  - CHANGELOG.md (intro)")
    print("  - content/website_copy.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
