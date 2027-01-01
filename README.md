https://github.com/user-attachments/assets/cba7775e-f61e-4625-aefd-76417e72ca33

<h1 align="center">DecisionsAI</h1>

<p align="center"><strong>Own your AI stack. One local-first command center for every model, coding agent, and screen.</strong></p>

<p align="center">
  <img src="https://img.shields.io/badge/macOS-14.0%2B-black?style=flat-square&logo=apple" alt="macOS" />
  <img src="https://img.shields.io/badge/Windows-10%2B-black?style=flat-square&logo=windows" alt="Windows" />
  <img src="https://img.shields.io/badge/Linux-black?style=flat-square&logo=linux" alt="Linux" />
  <img src="https://img.shields.io/badge/Python-3.12-blue?style=flat-square&logo=python" alt="Python 3.12" />
  <a href="LICENSE.md"><img src="https://img.shields.io/badge/license-MIT-blue?style=flat-square" alt="MIT License" /></a>
</p>

<p align="center">
  <a href="https://decisions.tensology.com/"><strong>Website</strong></a> ·
  <a href="https://decisions.tensology.com/docs"><strong>Docs</strong></a> ·
  <a href="https://decisions.tensology.com/skills"><strong>Skills Hub (270+)</strong></a> ·
  <a href="https://decisions.tensology.com/security"><strong>Security</strong></a> ·
  <a href="https://decisions.tensology.com/vs/openclaw"><strong>vs OpenClaw</strong></a> ·
  <a href="https://decisions.tensology.com/blog"><strong>Blog</strong></a> ·
  <a href="#install"><strong>Install</strong></a> ·
  <a href="CHANGELOG.md"><strong>Changelog</strong></a>
</p>

**Current version: 2.12.1.** DecisionsAI is a free, open-source, local-first command center for your AI tools, coding agents, and desktop work. Drive it by voice at your desk or live from your phone. See the [changelog](CHANGELOG.md) for full release notes.

## Why DecisionsAI exists

Most people using AI today juggle half a dozen windows, subscriptions, and chat apps with no shared memory. Others burn their weekends trying to duct-tape a homemade Jarvis or custom AI OS in their garage.

DecisionsAI puts your whole stack under one roof with **zero vendor lock-in**. Keep the coding tools and models you already like. Route fast everyday work to free local models, and call frontier models only when a task earns it.

Everything is local-first and swappable. Speech recognition, voices, project memory, and local models can stay privately on your machine. Cloud models and external accounts are strictly opt-in.

![DecisionsAI Agents showing a sample conversation that sends a checkout fix to Development](assets/readme/chat.webp)

## Three pillars, one workspace

### 1. Talk & See: A desktop co-pilot that hears you, sees your screen, and clicks with local speed.
Hold Option + Command to run tasks by voice, or Control + Command to dictate into any app. Turn on Basejump Live for a real-time screen co-pilot that reads text locally in under 5ms, points with its own green-ring cursor, draws high-contrast overlays, and yields the instant you touch your mouse.

### 2. Build & Ship: Every coding agent, board, and creative tool in one durable studio.
Turn rough ideas into plans, tickets, and parallel coding runs across Cursor, Claude Code, Codex, Antigravity, and local Ollama. Review live diffs, triage incoming Gmail, MailShot, and WhatsApp requests, compare models on the live LLM Leaderboard, or edit AI video at 60fps in Cutroom.

### 3. Control Anywhere: Your entire workstation, live in your pocket.
Link Telegram to launch the built-in WebRTC Remote app. Watch your monitors in real time, tap to click or type, approve sensitive agent actions inline, and keep long coding runs moving while you are away from your desk.

## Start with the Oracle

The Oracle is a small floating desktop avatar that stays above your windows. It is the fastest way to drive DecisionsAI:

- Hold **Option + Command** on macOS to speak to the agent or start a task.
- Hold **Control + Command** to dictate cleanly into any app in front of you.
- Right-click the Oracle to toggle **Basejump Live**, switch listening modes, or open **Agents**, **Development**, **Settings**, **Mermaid History**, and **About DecisionsAI**.
- Customize 12 commercially viable avatars and Oracle skins, voices, shortcuts, and audio devices in **Settings**, or create your own custom avatars using **OpenAI's Astra**, **Kie.ai**, and **Kling**.

![The DecisionsAI Skins picker showing Oracle, Mist, Hayley, Zuck, Frankie, and the 6-column commercial avatar lineup](assets/readme/avatar.webp)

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

![The Development workspace showing the 2x2 sidebar, live threads, humanized date badges, and the sticky Overview card](assets/readme/development.webp)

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
- **Multiple Languages**: Switch between **English**, **Spanish (Español)**, **French (Français)**, **Arabic (العربية)**, **German (Deutsch)**, **Portuguese (Português)**, **Simplified Chinese (简体中文)**, and **Japanese (日本語)** in **Settings**. Arabic enables full right-to-left (RTL) layout, and language preferences carry through to the interface, assistant replies, and voice pipeline.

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
curl -fsSL https://decisions.tensology.com/install.sh | bash
```

On Windows (PowerShell):

```powershell
Invoke-RestMethod https://decisions.tensology.com/install.ps1 | Invoke-Expression
```

First run launches a guided 4-step setup wizard. It discovers local tools automatically and recommends zero-key local Ollama plus on-demand local speech out of the box. To revisit setup anytime, run `./decisions --setup-providers` (or `decisions.bat --setup-providers` on Windows), or run `python -m distr.core.doctor` for a full health check.

### From source

```bash
git clone --depth 1 --no-tags https://github.com/tensology/decisionsai.git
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

For the focused property/pipeline/ratchet suite and pre-push hook, see [`tests/properties/README.md`](tests/properties/README.md) (`scripts/run_properties.py`, or `scripts/run_properties.py --mutate`).

## Privacy and safety

- No desktop telemetry is enabled by default.
- Local models, speech recognition, voices, OCR, and MemPalace memory stay on your machine.
- Cloud providers receive only the requests you explicitly send through them.
- Four-tier safety guardrails ask for confirmation before irreversible actions (sending emails, deleting files, spending money, or running destructive commands).
- Pressing **Escape twice** immediately halts any active desktop run.

Read the current [Privacy Policy](https://decisions.tensology.com/privacy) and [Terms and Conditions](https://decisions.tensology.com/terms) before connecting external accounts or sensitive data.

## About DecisionsAI

![About DecisionsAI on macOS, showing version 2.12.1 and the Local is Lekker llama artwork](assets/readme/about.webp)

## Contributing

Issues and pull requests are welcome. Check existing issues before opening a duplicate and keep changes focused enough to review and verify.

## License

DecisionsAI is licensed under the [MIT License](LICENSE.md). Third-party components and assets remain subject to their own notices and licences.

> DecisionsAI has no cryptocurrency or token. Any coin using the name is unaffiliated with this project.
