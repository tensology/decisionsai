https://github.com/user-attachments/assets/cba7775e-f61e-4625-aefd-76417e72ca33

<h1 align="center">DecisionsAI</h1>

<p align="center"><strong>A local-first AI workspace, real-time screen co-pilot, development studio, and kick-ass mobile remote control for your computer.</strong></p>

<p align="center">
  <img src="https://img.shields.io/badge/macOS-14.0%2B-black?style=flat-square&logo=apple" alt="macOS" />
  <img src="https://img.shields.io/badge/Windows-10%2B-black?style=flat-square&logo=windows" alt="Windows" />
  <img src="https://img.shields.io/badge/Linux-black?style=flat-square&logo=linux" alt="Linux" />
  <img src="https://img.shields.io/badge/Python-3.12-blue?style=flat-square&logo=python" alt="Python 3.12" />
  <a href="LICENSE.md"><img src="https://img.shields.io/badge/license-MIT-blue?style=flat-square" alt="MIT License" /></a>
</p>

<p align="center">
  <a href="https://decisions.tensology.com/"><strong>Website</strong></a> ·
  <a href="#basejump-live"><strong>Basejump Live</strong></a> ·
  <a href="#the-mobile-remote-control"><strong>Remote App</strong></a> ·
  <a href="#connect-your-tools"><strong>Integrations</strong></a> ·
  <a href="#install"><strong>Install</strong></a> ·
  <a href="CHANGELOG.md"><strong>Changelog</strong></a>
</p>

**Current version: 2.10.5.** Now featuring **Basejump Live** (real-time voice + screen co-pilot with local Apple Neural Engine OCR and green-ring cursor), **Cutroom** AI video studio, live **LLM Leaderboard**, unified **MCP Servers**, and the **Telegram Remote** app. See the [changelog](CHANGELOG.md) for full release notes.

## What DecisionsAI is

DecisionsAI is a free, open-source AI workspace, development environment, and personal voice assistant that lives on your computer and brings the best AI tooling in the industry under one roof.

Most people using AI today end up juggling half a dozen windows at once: Antigravity or Cursor in one place, Codex or Claude Code in a terminal, ChatGPT or local Ollama models in another tab, plus email, WhatsApp, and Telegram pulling them in every direction. Meanwhile, half the AI builders on the internet are spending their weekends trying to roll their own AI operating system like Omarchy or duct-taping together a homemade web Jarvis, without realizing they did not need to build a spaceship in their garage when they really just needed DecisionsAI.

DecisionsAI was built so there is **zero vendor lock-in** and so **the tooling belongs to the engineer**. You do not have to replace Antigravity, Cursor, Codex, or Claude Code; instead, you take what you like from every AI utility, pair it with **ECC harnesses and reusable skills**, and craft your own workflow around the whole stack. We pulled the best parts of Agile and Kanban boards, Jira and Trello, Planning, Lepton, and Cutroom into one toolkit so you do not need a million separate apps. Because it is open source, this codebase gives you an end-to-end pipeline that keeps you ahead of the curve as new frontier models and tools drop every week, while keeping costs down by pairing fast local models with frontier power only when the job actually calls for it.

Everything is local-first and swappable. Speech recognition (Parakeet, Canary, Whisper, Vosk), voices (Kokoro), project context, memory, and models can all stay privately on your own machine. Cloud models and services like Gmail, Google Drive, Google Calendar, [MailShot](https://github.com/tensology/mailshot), WhatsApp, and Telegram are completely optional and only receive data when you configure and use them.

![DecisionsAI Agents showing a sample conversation that sends a checkout fix to Development](assets/readme/chat.webp)

## Start with the Oracle

The Oracle is the small floating desktop avatar that stays above your windows. It is the fastest way to talk to DecisionsAI:

- Hold **Option + Command** on macOS to speak to the agent or kick off a task.
- Hold **Control + Command** to dictate cleanly into any app in front of you.
- Right-click the Oracle to toggle **Basejump Live**, switch listening modes, open **Agents**, **Development**, **Settings**, **Mermaid History**, or **About DecisionsAI**.
- Customize Oracle avatars, Winamp-style skins, voices, shortcuts, and audio devices in **Settings**.

![The DecisionsAI Skins picker showing Oracle, Hayley, Llama, and other avatars](assets/readme/avatar.webp)

## Basejump Live

**Basejump Live** is DecisionsAI's real-time voice and screen co-pilot. Built in the spirit of tools like OpenAI Skydive, Desk Dive, and Freefall, it is engineered to go much further in speed, accuracy, and everyday cost control:

- **Sub-5ms local OCR + Accessibility targeting**: Instead of guessing pixel coordinates from slow cloud screenshots, Basejump Live pairs on-device Apple Neural Engine OCR with live macOS Accessibility targeting and pre-click text verification so it checks what is actually under the pointer before clicking.
- **Background green-ring cursor**: Works alongside you without stealing your physical mouse, and yields immediately the moment you move your hand.
- **Visual co-pilot overlays & Mermaid diagrams**: Draws curved arrows, boxes, circles, numbered steps, and large high-contrast explanation cards that automatically switch between solid white (black text) on dark screens and solid dark (white text) on light screens. Both Basejump Live and the main Oracle Agent can also pop open live **Mermaid** diagrams whenever a flowchart or architecture chart explains something better than text alone.
- **Smart cost & speed controls**: Drops idle video frames, handles instant local voice reflexes (scrolling, gallery next/previous, window focus) with zero cloud round-trip, lets you hot-swap between Gemini's native live voice and your own Agent voice provider, and speaks out a session time-and-cost breakdown when you turn it off.

### How to enable Basejump Live

1. Open **Settings -> Basejump Live** in the local web UI.
2. Add your **Google Gemini** API key under **Settings -> LLMs** (or pick your preferred live provider/model in **Settings -> Basejump Live**).
3. Grant macOS **Screen Recording** and **Accessibility** permissions when prompted (you can check status and run the built-in local hardware speed test right inside **Settings -> Basejump Live**).
4. Right-click the floating **Oracle** and check **Basejump Live** to start a live session. Uncheck it anytime to stop and hear your session summary.

## Development, ECC Harnesses, Skills & Cutroom Video Studio

Quick questions stay in **Agents**. Substantial projects belong in **Development**, where **ECC harnesses**, reusable **skills**, Agile/Kanban boards, Jira/Trello sync, Lepton routing, and Cutroom all work together inside one durable workspace across Codex, Claude Code, Cursor, Antigravity, Pi, Hermes, OpenCode, Cline, Warp, and local Ollama.

| Surface | What it does |
|---|---|
| **Planning** | Turn ideas into sitemaps, layered visual plans, wireframes, and deduplicated tickets |
| **Incoming** | Review requests from Gmail, MailShot, WhatsApp, and proactive hygiene checks before they become work |
| **Boards** | Agile/Kanban ticket flow from Backlog through In Progress, QA, and Complete (with Jira & Trello support and project watchdogs) |
| **Threads & ECC Harnesses** | Durable threads with reusable skills, live chunked step checklists, sticky Overview card, slide-over Unified/Split Diff Viewer, and approvals |
| **Terminals** | Follow live coding CLI and harness sessions side by side |
| **Cutroom & Lepton** | Built-in 60fps AI video studio with NLE timeline, waveforms, voiceovers, auto-transcription, Lepton media routing, Blender 3D layers, and WYSIWYG export |
| **Reports** | Review time entries, calendar blocks, what changed, and what passed |

![The Development workspace showing live threads, humanized date badges, and the sticky Overview card](assets/readme/development.webp)

## The Mobile Remote Control

DecisionsAI ships with a full mobile remote control over **Telegram** and the built-in **Remote** web app, turning your phone into a command center for your workstation:

- **Live desktop viewing & control**: Watch your monitors in real time over WebRTC, tap to click, scroll, type with the expandable on-screen keyboard, switch monitors, and transfer files.
- **Voice & chat from anywhere**: Send text, voice notes, screenshots, or documents to your agent over Telegram and get spoken or written updates back.
- **Steer active development**: Approve or deny tool actions inline in Telegram, inspect active Boards and Threads in App view, and keep long coding runs moving while away from your desk.

<p>
  <a href="assets/readme/mobile.webp"><img src="assets/readme/mobile.webp" alt="Computer view with the keyboard collapsed and monitor controls visible" width="240" /></a>
  <a href="assets/readme/remote-keyboard.webp"><img src="assets/readme/remote-keyboard.webp" alt="Computer view with the on-screen keyboard expanded" width="240" /></a>
  <a href="assets/readme/remote-app-view.webp"><img src="assets/readme/remote-app-view.webp" alt="App view showing a sample ticket in motion on Boards" width="240" /></a>
</p>

### How to enable Telegram & the Remote App

1. Open Telegram and message `@BotFather` to create a bot (`/newbot`) and copy the bot token.
2. In DecisionsAI, open **Settings -> Advanced** (Telegram section), paste your bot token, and enable Telegram.
3. Message your new bot on Telegram to pair your account.
4. Send `remote` to your DecisionsAI bot anytime to get your secure link to the **Remote** app (Computer view + App view).

## Connect your tools

Everything is configured in one place through the local Settings UI:

- **Google Workspace (Gmail, Google Drive, Google Calendar)**: Open **Settings -> Third Party Vendors** and connect your Google Workspace account via OAuth. Once linked, DecisionsAI can triage and draft Gmail replies, search and export files/diagrams to Google Drive, and create or manage Google Calendar events.
- **MailShot & WhatsApp**: Open **Settings -> Third Party Vendors** to link MailShot or scan the WhatsApp Web QR code. Selected contacts or groups can feed directly into **Development -> Incoming** as draft proposals, and outbound replies always stay drafts until you approve them.
- **LLMs, Voice & Live Leaderboard**: Open **Settings -> LLMs** to connect local Ollama models or cloud providers (OpenAI, Anthropic, Google Gemini, OpenRouter, Groq, NVIDIA, DeepSeek, KiloCode, Kie.ai for image/video, ElevenLabs, Fish Audio, AssemblyAI). Use the built-in **LLM Leaderboard** (with Cost-vs-Quality charts and Best-by-Use-Case guides) to pick the best model per role without overspending.
- **MCP Servers & Development Agent Tools**: Open **Settings -> MCP Servers** to connect external MCP servers or enable DecisionsAI's own loopback MCP server (`/mcp/`). Configure shared Development Agent Tools under **Settings -> Advanced**.
- **Initiative & Automations**: Open **Settings -> Initiative** to configure monitored site URLs, quiet hours, and proactive checks, or schedule recurring automations directly from **Development**.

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
- `distr/gui`: Oracle, Basejump overlays, About/Splash dialogs, tray menu, and local FastAPI web UI
- `native`: native macOS Swift/Apple Neural Engine OCR (`ane_ocr`), Metal Oracle shell, and Rust native helpers
- `sidecar`: Go desktop sidecar for fast keyboard, mouse, screen, and Accessibility operations
- `plugins` & `skills`: IDE adapters, capability packs, and agent instructions
- `tests`: unit, integration, and browser-facing regression suites

## Shared memory (MemPalace)

DecisionsAI ships with a local **MemPalace** shared memory hub (on by default on macOS, loopback-only on `127.0.0.1:8766`) so DecisionsAI, Claude Code, Codex, Cursor, and Kilo can share project context and durable decisions without leaving your machine.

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

On first run, the guided 4-step onboarding wizard discovers local tools and accounts automatically (recommending zero-key local Ollama + on-demand local Parakeet/Whisper speech out of the box), or lets you plug in cloud API keys. To revisit setup anytime, run `./decisions --setup-providers` (or `decisions.bat --setup-providers` on Windows), or run `python -m distr.core.doctor` for a full health check.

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

## Privacy and safety

- No desktop telemetry is enabled by default.
- Local models, speech recognition, voices, OCR, and MemPalace memory stay on your machine.
- Cloud providers receive only the requests you send through them.
- Guardrails and 4-tier safety checks ask for confirmation before irreversible actions (sending emails, deleting files, spending money, or running destructive commands), and pressing **Escape twice** immediately halts any active desktop run.

Read the current [Privacy Policy](https://decisions.tensology.com/privacy) and [Terms and Conditions](https://decisions.tensology.com/terms) before connecting external accounts or sensitive data.

## About DecisionsAI

![About DecisionsAI on macOS, showing version 2.10.5 and the Local is Lekker llama artwork](assets/readme/about.webp)

## Contributing

Issues and pull requests are welcome. Please check existing issues before opening a duplicate and keep changes focused enough to review and verify.

## License

DecisionsAI is licensed under the [MIT License](LICENSE.md). Third-party components and assets remain subject to their own notices and licences.

> DecisionsAI has no cryptocurrency or token. Any coin using the name is unaffiliated with this project.
