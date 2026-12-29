# DecisionsAI Changelog

## What is DecisionsAI?

DecisionsAI is a free, open-source, local-first command center for your AI tools, coding agents, and desktop work. Drive it by voice at your desk or live from your phone.

**Talk & See**: Speak to your floating desktop assistant, dictate into any app, or turn on Basejump Live for a real-time screen co-pilot with local OCR and high-contrast overlays.

**Build & Ship**: Plan projects, manage tickets and boards, run your coding agents side by side with shared local memory and diff reviews, or edit AI video at 60fps in Cutroom.

**Control Anywhere**: Pair Telegram to view and control your desktop live over WebRTC, approve sensitive actions inline, and steer active coding runs from your phone.

### Get started

- [Install DecisionsAI](https://github.com/tensology/decisionsai#install) and open the floating Oracle, Agents, or Development.
- Connect local models, cloud providers, or coding harnesses in **Settings**.
- Hold `Option + Command` on macOS to talk to DecisionsAI, or `Control + Command` to dictate into any app.
- Link Telegram under **Settings -> Advanced**, then send `remote` to your bot for live mobile control.

## [2.12.1] - 2026-12-28

### New Feature
- **Dynamic Mist Visualizer Skin**: Added a programmable **Mist** visualizer skin right next to Oracle in **Settings -> Skins**. It drifts as soft mist while idle and reacts to live speech with customizable color bursts and effects, with environmental and Winamp-inspired presets (Mist, Rain, Storm, Snow, Embers & Fire, Ocean waves, Aurora, Nebula, MilkDrop, Plasma, Vortex, and Spectrum ring), custom window shapes, transparent or fixed backgrounds, color themes, hue/saturation/border controls, direct JSON editing, and a **Prompt Mist** bar to change it with plain language.
- **Shared Request Queue & Auto-Archive**: Added a live Request Queue in the desktop hot-corner panel with Play/Pause, Stop, Archive, and Delete controls, plus an **Auto-archive request queue** option under **Settings -> General & Audio** (defaults to every 5 completed requests, or `0` to archive manually).
- **Desktop Hot-Corner Mission Control HUD**: Rebuilt the floating top-left desktop sidebar into a live cockpit with an active timer strip and one-click pause, inline workflow approval checkpoints, live badge counts, a filter and quick-capture bar (`> prompt`), `All / Active / Pinned` scope tabs, non-blocking background sync, and direct native terminal start/stop without bouncing to the browser.
- **Live Time Perspective & Complete Spoken Transcripts**: The conversational agent now gets fresh local clock, daypart, weekday/weekend, and elapsed-gap context on every turn while keeping prompt caching intact. Startup greetings are now logged into the orchestrator's chat history, and pre-tool spoken replies stay stacked above the Activity block instead of vanishing.
- **Adaptive Relay, Swarm Runtime & Planning Engine**: Added the durable board scheduler and adaptive/distributed relay engine with budget and learning tracking, multi-agent Development swarm orchestration, Live Page Studio inspector with Open Pencil sync, expanded Telegram mobile control, and streaming incremental push-to-talk transcription.
- **Music, Sound Effects & Voiceover Generation**: You can now generate music tracks, sound effects, and voiceovers directly in Cutroom and while building projects in Development. Pick your defaults under Settings -> LLMs -> Sound & Music using Kie.ai (including Suno music and ElevenLabs sound effects), Pixazo, fal.ai, Google Lyria, ElevenLabs, AssemblyAI TTS-1.1, direct Suno, or free offline local fallbacks.
- **Expanded Video & Media Providers**: Added support for direct Kling, fal.ai, Suno, and Higgsfield under Settings -> Third Party Vendors, with clear cost labels so you can tell lower-cost aggregators apart from expensive direct providers before running a job.
- **Avatar Lip-Sync & On-Demand Skin Packs**: Avatars now support lip-sync while speaking, and extra avatar packs download on demand so fresh installs stay light.
- **Basejump Flight Plans & Instant Stop**: Start multi-step desktop watch routines that run quietly in the background and react as your coding threads update. Say "stop doing what you're doing", press Escape twice, or pause at any time to halt everything on the spot.

### Changed
- **Compact 6-Column Skins Grid & Cleaner Sidebar Layout**: Sized skin cards to fit 6 per row on desktop, centered the skin title beside the Back button, separated the editor toolbar, Prompt Mist bar, and settings into clean blocks, and arranged Development's `Incoming`, `Automations`, `Terminals`, and `Reports` links into a 2x2 grid with `New Thread` styled as a plain action button.
- **Refreshed Commercial Avatar Skins**: Updated the built-in lineup to 12 commercially viable skins (Oracle, Hayley, Zuck, Frankie, Zee, Eric, Ben, Layla, Asghard, Potato, Sam, and Tarzan) to stay clean of third-party legal or licensing red tape. You can also build and animate your own custom avatars using OpenAI's Astra, Kie.ai, and Kling, or import a skin ZIP straight into Settings -> Skins.
- **Cleaner Menus, Delete Buttons & Snippets**: Unified delete buttons and right-click menus across the app, trimmed Snippets down to a single Save button, and swapped the Discord and Docs icons in the top bar.
- **Faster Startup & Lower Idle Resource Use**: Repeat launches now skip redundant setup checks and keep compiled code warm so the app opens much faster. Background syncing now waits for real updates instead of polling every second, background browser tabs pause their timers, idle local voice and embedding models unload automatically to free memory, long threads scroll more smoothly, old run history compacts over time so the local database stays lean, and workspace scanning runs natively for quicker project indexing.
- **Native Branded Notifications & Dock Label**: macOS notifications now come directly from DecisionsAI with the app logo instead of Script Editor, open the matching thread when you click them, alert you when work completes as well as when input is needed, and forward to Telegram when enabled. Fixed the macOS Dock label so it reads **DecisionsAI** instead of lowercase `decisions`.
- **More Reliable Actions**: Desktop Actions now recover more reliably when buttons or windows move.
- **More Natural Voice Pacing**: Spoken replies across local and cloud voice providers now stream clause by clause with smoother rhythm and quicker first-word playback.
- **Deep Codebase Cleanup & Refactoring**: Split oversized internal modules into smaller, cleaner parts, removed dead code, tightened memory and storage maintenance, and hardened automatic database backups so the app stays fast and steady over long sessions.

### Fixed
- **Dynamic Tray & Context Menu Skin List**: Fixed the system tray and right-click Skin submenu so newly added, edited, imported, or removed skins update live without restarting.
- **Clean Transparent Mist on macOS**: Disabled macOS native window drop shadows and hard window masks on visualizer skins so transparent mist blends smoothly into the desktop without a dark border.
- **Push-to-Talk & Dictation Hardening**: Fixed Agent push-to-talk dropping opening words while holding the hotkey, added a 250ms post-release tail drain so final syllables are no longer cut off in Agent PTT or Dictation, fixed pre-roll audio ordering, and extended the warm mic window between turns.
- **Avatar Lip-Sync for Laughter & Prosody**: Fixed avatar mouths freezing neutral during chuckles, laughter, sighs, and other non-verbal prosody by blending live audio energy smoothly whenever phoneme recognition sees a pause gap.
- **Proactive Incoming Actions**: Reworked the Proactive card menu into a clean borderless `Actions` dropdown (`Open in Development`, `Ask Agent`, `Copy note`), fixed `Ask Agent` dispatch to the active agent, added clipboard fallback with confirmation, and surfaced errors via toast.
- **Remote App & Voice Stability**: Tightened security and reliability for the mobile Remote connection and smoothed out live voice playback and avatar switching.
- **Chat Checklist Reset, Avatar Contrast & Route Stability**: Cleared old step checklists automatically when starting a new turn in chat, softened the chat background avatar opacity so messages are easier to read, and fixed Development routes and resource leaks after the cleanup pass.

## [2.12.0] - 2026-12-26

### New Feature
- **Safer, More Reliable Project Runs**: Every incoming task now runs inside its own isolated workspace with automatic checkpoints, built-in rollback if something goes wrong, and independent verification before work is marked finished. Emails and external project inputs are screened against prompt injection, and runs no longer stop abruptly at a fixed step limit. Instead, they keep working until done and only pause if they repeat the same failure three times.
- **Desktop Safety Guards & Lighter Web Browsing**: Automated desktop actions now step back immediately when you take over the mouse or keyboard, ask for confirmation before risky clicks, and install optional packs only after verifying their signatures. Web research also uses a lighter page-reading path to cut down on token use, and shared memory across coding tools now strips out secrets automatically.

### Changed
- **Cleaner Header, Settings & Status Layout**: Refreshed the top navigation bar with cleaner typography and the updated DecisionsAI logo, simplified the Settings -> LLMs tabs, and moved run status right into existing ticket and thread rows so there is less visual clutter.

### Fixed
- **Smooth Avatar Playback & Skin Switching**: Fixed avatar video playback crashes on macOS (including Hayley) and made rapid skin switching reliable without background errors.
- **LLM Leaderboard Modal**: Fixed the Charts, Leaderboard, Best by Use Case, and Compare & Pricing tabs inside the model picker so they all switch cleanly with no blank gap below the charts.
- **Thread Display & Agent Switching**: Fixed a brief blank flash when an assistant reply finished streaming in Development, and made switching between agents update the avatar on the first click.
- **Cleaner Telegram Notices**: Removed internal metadata clutter from Telegram updates and stopped repetitive Jira count pings.

## [2.11.0] - 2026-12-25

### New Feature
- **Planning Page Quality Audit & Reference Capture**: Added a one-click **Audit Page** button in Planning preview that checks any generated or edited page against your `DESIGN.md` color tokens, accessibility rules (missing labels, alt text, skipped headings, landmarks, non-interactive click targets), and placeholder copy, returning a 0-100 score on the spot. Also added a one-call reference capture route that turns a URL or local HTML file into a checked `DESIGN.md` with CSS, Tailwind, and DTCG token exports.
- **Cutroom Social Broadcast Export & Automated QA**: Added a one-click **Export Social (16:9 / 9:16 / 1:1)** button inside Cutroom's Final Render drawer. One master clip now exports YouTube/web (`16:9`), Reels/Shorts/TikTok (`9:16`), and LinkedIn/square (`1:1`) variants locally via FFmpeg with `-14 LUFS` loudness balancing, web-ready faststart, and automatic black-frame, codec, resolution, and audio checks.
- **Local Code Graph & Faster Agent Context**: Built a local SQLite + FTS5 code graph that maps symbols, call paths, and blast radius across your workspace so coding agents find the right code in one call instead of burning turns grepping. Added sub-second single-file refresh after edits and structural lossless output compression that trims oversized test logs, diffs, and JSON payloads by 70-80% while keeping a handle to fetch the untouched original.
- **Native Harness Panel, Trust Kernel & Proof-Carrying Closeout**: Added the built-in `/harness/` control panel inside the app with live scorecards, benchmark leaderboards, nightly ops status, shared experience library, and confirmation-gated actions. Layered in TOML policy tiers, single-use propose-and-confirm tokens for sensitive mutations, Keychain-backed Ed25519 pack signing, a ticket closeout gate that blocks unproven completion claims, and a desktop action guard that yields control immediately whenever you move the mouse or type and blocks unattended input into password managers.
- **Self-Contained Design-File Inspection**: Bundled the pinned `.fig` and `.pen` design-file CLI directly inside the repository so fresh installs work out of the box with no external sibling folders required.
- **Autonomous Trust & Autopilot Guards (T1-T5)**: Hardened unattended execution across all boards and projects without adding approval popups on normal work. Read-only and audit runs now strip write tools and automatically quarantine and revert any unauthorized file edits; Kanban transitions refuse to move cancelled, failed, or unverified runs into QA or Complete; provider credit limits automatically fail over to a backup or local model (or pause cleanly in `waiting_on_billing` with an actionable alert); transient verification timeouts retry automatically while hard failures attach exact receipts; and the executive board summary rolls everything into three honest states (`running_live`, `done_verified`, `needs_you`) with exception-only alerts.

### Changed
- **Commercial-Friendly Desktop & Utility Dependencies**: Switched desktop UI bindings across 163 files from PyQt6 (GPL-3.0) to official PySide6 (Qt for Python, LGPL-3.0) with identical Qt 6 windowing and WebEngine behavior, dropped unused QScintilla, replaced GPL `fuzzywuzzy` and `python-Levenshtein` with MIT `rapidfuzz`, updated the About Credits tab, and added `THIRD_PARTY_LICENSES.md`.
- **Unified Planning & Cutroom Naming**: Cleaned up user-facing routes, settings copy, and error messages so website and software design surfaces live cleanly under **Planning** and video production surfaces live cleanly under **Cutroom**, with no third-party vendor names leaking into the UI.
- **Leaner Core Skills Catalog & Repo Hygiene**: Pruned 390 non-core cloud and mobile skills out of the core repository (shrinking `skills/` from 48 MB to 20 MB while keeping all evals and doctor checks clean), trimmed 46 MB of temporary evidence folders, removed 17 one-off evidence scripts, and kept pack signing keys outside the repository.

### Fixed
- **Fresh-Install & Test Isolation**: Fixed pack tests so they never write to the live macOS Keychain or overwrite published keys, updated stale ticket queue wording checks, and verified real end-to-end Code, Planning, and Cutroom pillars.

## [2.10.2] - 2026-12-24

### New Feature
- **Basejump Live Clicks Land on Target**: Basejump Live now locks onto the exact button, tab, or row you ask for instead of guessing a spot on screen. It checks what is actually under the cursor before clicking, nudges the click onto the element when it is a few pixels off, and still finds targets in canvas and game windows that do not expose their controls. All of this runs locally, so it costs nothing extra.
- **Numbered Badges on Screen**: The co-pilot now sees small numbered badges on clickable elements and can simply pick the number to click, so asking for "badge 7" lands on the right element the first time.
- **Startup Screen Check**: An optional check at start-up verifies the screen is being read at the right scale and position and catches a pointer that does not match where it is drawn, so clicking keeps working after resolution changes and on multi-monitor setups.

### Fixed
- **Basejump Live "Live video is off"**: Fixed the co-pilot saying your camera was switched off whenever the screen was sitting still. Asking it a question now sends the current screen straight away.

### Changed
- **About Dialog**: Renamed an internal label so the repository's pre-push check no longer flags it as a possible secret.

## [2.10.1] - 2026-12-23

### New Feature
- **Basejump Live (Real-Time Screen & Voice Co-Pilot)**: Turn on Basejump Live from the Oracle menu for a co-pilot that sees your screen and talks with you live. On-device Apple Neural Engine OCR reads screen text in under 5ms, paired with macOS Accessibility targeting and pre-click verification.
- **Background Green-Ring Cursor, Overlays & Live Voice Routing**: Basejump Live uses its own green-ring cursor without hijacking your mouse, draws high-contrast overlays and live Mermaid diagrams, drops idle frames to save money, handles local voice reflexes, lets you hot-swap live voices, and speaks a time-and-cost summary when you stop.
- **Multi-Language Support (English, Spanish, French & Arabic with RTL)**: Added internationalization across DecisionsAI (web UI, agent prompts, and speech recognition), the Remote app, and the website, including right-to-left Arabic layout and configurable Remote control-side flipping (`left`/`right`).
- **Live LLM Leaderboard, Cost-vs-Quality Charts & Kie.ai Catalog**: Upgraded the Leaderboard with Cost-vs-Quality Pareto charts, 4 live comparison charts, Best-by-Use-Case guides, and smarter defaults (Parakeet v3 for speech, vision-capable models for computer use). Dynamically fetches all 272 Kie.ai models wired into image and video tools.
- **Smarter Initiative & Silent Background Research**: Added silent background research and arrival updates in Settings -> Initiative, moved the assistant feed below Safety checks, and added work scanner ticket holds so incoming items wait cleanly for review.
- **Unified MCP Servers Tab & Standardized Settings**: Moved MCP Servers into its own tab, cleaned up Third Party Vendors and Agent Tools, and standardized Settings, MCP, and Ollama download modals on the shared `DecisionsUI` component library.
- **Combined Startup Intro with Skip Preference**: Stitched the Tensology and DecisionsAI intros into one startup clip with a hover-reveal close button that asks whether to keep playing the intro next time and saves your choice.

### Fixed
- **Provider & Model Isolation in Settings -> LLMs**: Fixed model lists leaking across providers, added accurate modality and pricing metadata across OpenAI, Anthropic, Groq, NVIDIA, Kilo, and Gemini, gated Kie.ai media tools behind an active key, and stopped tool setting refreshes from hijacking the active agent.
- **Telegram Voice Completeness & Remote Reload**: Fixed Telegram voice reply completeness and added reliable live reload for the Remote app.
- **Multi-Monitor Screen Capture Crash**: Fixed a non-main-thread Qt initialization crash during multi-screen capture (`capture_all_screens`).
- **Calendar & Non-Chat Route Render Flash**: Eliminated the first-paint thread composer flash when opening Calendar and other non-chat Development views.
- **Third Party Vendors & Provider Logos**: Fixed Kilo API key handling and corrected Groq and Grok Build logos in Settings.

## [2.10.0] - 2026-12-16

### New Feature
- **Lighter Install & Built-In Local Speech Recognition**: Cut the default install to core packages, with optional add-on packs downloaded on demand. Added zero-API-key local speech recognition (Parakeet, Canary, and Whisper) that runs privately on your machine.
- **Guided First-Run Setup & Health Diagnostics**: Added a 4-step onboarding flow that detects local tools automatically and recommends free local Ollama models out of the box. Added `python -m distr.core.doctor` to verify speech, models, permissions, and memory without exposing keys.
- **Faster Voice Response & Noise Handling**: Common voice commands now react instantly without waiting on the cloud. Background noise filtering handles steady room noise, early transcription starts during pauses, and push-to-talk warms up your model ahead of time.
- **Desktop Safety, Privacy Masking & Instant Stop**: Added layered safety checks before sensitive actions, automatic masking of private windows during screen capture, and a double-Escape kill-switch to halt any desktop run immediately.
- **Cutroom Video Studio Upgrade**: Rebuilt Cutroom for 60fps timeline editing with `J`/`K`/`L` shortcuts, waveforms, voiceovers, auto-transcription, WYSIWYG export with captions and loudness balancing, Blender 3D overlays, and agent-assisted video edits.

### Fixed
- **Coding Agent & CLI Integrations**: Improved compatibility across Pi, Codex, Hermes, OpenCode, Cline, Antigravity, and Warp so sessions launch cleanly without broken flags or missing paths.
- **Updated Models, Vision, Voice & Cost Tracking**: Updated retired defaults across OpenAI, Anthropic, Gemini, Groq, and OpenRouter. Fixed vision and voice streaming edge cases (AssemblyAI, Fish Audio, KiloCode) and refreshed provider cost rates.

## [2.9.8] - 2026-12-05

### Added
- **Sticky Overview Card, Live Steps Checklist & Task Chunking**: Replaced the top thread pill banner with a floating right-hand Overview card (`Review +N -N`, Files, Terminal, Plugins, Subagents, Tasks, Artifacts). Added an inline live Steps checklist wired to `update_steps` and CLI plan sync.
- **Thread Diff Viewer Drawer**: Click any changed file in a thread's work table or Overview card to open a slide-over diff viewer with Unified and Split views, file navigation, and copy support.
- **Photoshop-Style Visual Plan Editor**: Upgraded the Visual Plan modal into a layered editor with floating tools, canvas resize, colors, undo/redo, a layers panel, and PNG/PSD export.
- **Native macOS Music & Machine Controls**: Added AppleScript Spotify and Apple Music playback, exact percentage volume control, and `machine_control` (brightness, dark mode, battery, Wi-Fi, Bluetooth, app controls, lock/sleep, and read-only disk scans).
- **Proactive Value & Hygiene Monitor**: Added read-only background checks for site outages, stale Downloads cleanup (always gated behind confirmation), and failing automations, with quiet hours and an interactive **Development -> Incoming -> Proactive** tab.
- **Battlefield Evaluation Framework & Pre-Ship Trust Gate**: Added sandboxed deterministic and live-LLM eval suites (`scripts/battlefield_eval.py`) covering 134 active tools with zero retired or empty schemas, plus a recent-history failure harvester.
- **Owner Name Override & Seasonal Themes**: Added a configurable owner display name override in Settings and upgraded seasonal composer themes.
- **File-Backed Planning (`<project>/planning/`)**: Added on-disk storage for `sitemap.json`, `pages/*.wire`, and `tickets/*.md`, with Fetch Sitemap, Clear, and deduplicated Markdown Ticket Import buttons.
- **Sitemap Diffing, Design Gate & Project Watchdog**: Added yellow/green sitemap diff borders, deterministic design conformance rules, scoped ticket building, and a 3-at-a-time Kanban watchdog (`Backlog -> In Progress -> QA`).
- **Kanban "Archive all" & Reports Upgrades**: Added an Archive all button to Complete columns. Upgraded Reports with SWR caching, Claude Code and Antigravity session collectors, drag-to-move/resize calendar blocks, zoom controls, and Tensology time-entry reconciliation.
- **Remote WebRTC & Virtual Mic Routing**: Tuned default WebRTC resolution (1920x1200 @ 15 FPS) for lower CPU and uplink usage, added an **Enable sound streaming** toggle, and wired macOS virtual mic auto-switch for remote push-to-talk.

### Fixed
- **Whisper Silence Filter & Dash Normalization**: Filtered Whisper silence hallucinations (`"Thanks for watching."`, `"Subtitles by..."`) without dropping real short commands. Normalized Unicode em/en dashes across live streams, persisted chat, TTS, and Telegram outbound messages.
- **Run Reliability, Anti-Wedge Recovery & Bounds Clamping**: Classified voice barge-ins cleanly as `turn_cancelled` instead of failed runs. Refreshed progress timers after long tools, clamped out-of-range Pydantic numeric args, and expired stale 30-minute write leases.
- **Eliminated 12 False-Positive Tool Blockers & Added Inline Approvals**: Fixed false freezes on scoped constraints, multi-item requests, casual `"no"` idioms, and new email composes. Added 90s Telegram inline Approve/Deny buttons and full 134-tool isolated execution test coverage.
- **Stopped Reflective Speech Hijacking & Fixed Gmail Threading**: Prevented personal reflections, hypotheticals, and negations from auto-triggering tools. Fixed `draft_email` reply threading on first attempt and removed a post-restart deadlock on email lookups.
- **Eliminated Silent Empty Turns & Action Hallucinations**: Added bounded retries with honest fallback on empty LLM replies, added a zero-tool action claim guard across providers, and stripped raw internal error banners before Telegram delivery.
- **Pruned Retired Legacy Tools & Repaired Tool Schemas**: Removed 13 retired legacy workflow tools, repaired all 23 parameter-taking tools that emitted empty schemas, and cleaned `/docs/` API endpoints to `/api/agents` and `/api/development`.
- **Voice, Remote & Reports Polish**: Hardened push-to-talk warmup, extended continuous-mode pause tolerance to 1.5s, filtered the Automations sidebar bucket, and cleaned up Reports Time Entry modals (enforcing an 18-minute minimum block floor).

## [2.9.7] - 2026-12-03

### Added

- **Live visualizations in the Player.** The visualizer reacts to the audio as DecisionsAI speaks. Click it to cycle through styles. To turn it on or off for a skin, open that skin in **Preferences → Skins** and use the **Voice player** switch.
- Added an **Echo Cancellation (AEC)** switch below **Hands-Free Mode** in the Oracle and tray menus. The switch overrides the current listening mode.
- **[MailShot](https://github.com/tensology/mailshot)** is a Gmail-style webmail app you can run on your own server. It syncs incoming mail from an IMAP mailbox, sends through SMTP, and gives you a browser interface for reading, composing, searching, and organising email. With the DecisionsAI connector, you can search for email, read messages or entire threads, download attachments, create and list drafts, send with your approval, and delete messages.
- Development can prepare fresh validation for a legacy ticket when its original evidence is missing and link reviewers to the execution thread.

### Changed

- New installations start with the Oracle at 100 px and the voice player's width set to 2.4 times the Oracle size. The ratio starts locked so the player scales with the Oracle.
- On macOS, switching to push-to-talk selects standard audio. Switching to continuous mode selects Apple voice processing. Both microphone capture and speaker playback switch live, including during a spoken reply.
- Ticket dispatch checks the selected backend and model against saved execution qualification before launching work. Workflow validation and closeout preserve evidence for the ticket under review.

### Fixed

- Starting text-to-speech keeps the current audio path selected. The desktop also streams Fish Audio replies with improved sentence handling.
- Email deletion requests now use the mail connector, and MailShot errors are shown to the user.
- Incoming follow-ups stay attached to the owning ticket thread, and finished workflows update their linked automation history.
- Automation schedules are easier to edit on narrow screens.

## [2.9.6] - 2026-11-24

### New Features

- **WebRTC Remote desktop.** The Computer view streams over WebRTC by default. The redesigned layout gives the desktop feed more room, with keyboard controls hidden until needed. Monitor buttons switch between displays, and **All screens** combines them into one desktop.
- **Streaming voice replies in Remote.** Fish Audio, OpenAI, and ElevenLabs stream audio during synthesis. Kokoro streams one sentence at a time. Remote plays PCM as it arrives and retains an Ogg fallback. ([Audio streaming change](https://github.com/tensology/decisionsai/commit/b5493b4c166c84221865b49887da13fda554437e))
- **Visual page designer.** Planning can scan an existing project into a page map, generate editable stencils from rendered pages, and preview changes at desktop and mobile sizes. The designer includes undo, redo, and page deletion.
- **Ticket-driven Development.** Approved coding work runs in the ticket’s linked thread. Moving a ticket to **In Progress** starts its timer, and moving it to **QA** pauses it. Reviewers can return work to **In Progress** or mark it **Complete**.

### Added

- Added shared skills for refreshing generic interfaces, extracting design tokens from reference sites, and testing rendered flows with Playwright CLI. The UI/UX skill guides agents to the specialist that fits the request.
- Added trackpad-style touch input to the Remote Computer view. Double-tap double-clicks, a two-finger tap right-clicks, a two-finger swipe scrolls, and pinching zooms. Press and hold to drag.
- Added a Planning library for reusable widgets, layouts, and templates. Plans are saved in the project’s planning folder.
- Added trial renders that write outside the project and build-ticket previews for agents. Stencils preserve columns, spacing, inherited components, and links between controls and application logic.
- Added support for creating multiple tickets from one conversation while preserving their board and Development thread links.
- Added workflow resume in Development review. Tool activity, changed files, and notices stay in the original thread.
- Added ticket-specific approvals for code changes requested in chat. Approval cards are available on desktop, in Telegram, and in Remote. Investigations distinguish between local edits and read-only production access.
- Added inbox triage that retains source messages and attachments and drafts a fix plan and reply for review. Supported fixes can be tested on a copy and verified after approval. Reply drafts accept typed or spoken feedback.
- Added per-chat agent, model, voice, and Oracle skin settings, with agent selection for chat groups.
- Added echo cancellation and support for interrupting spoken replies during continuous voice conversations on supported setups.
- Added Hayley animations and a Llama skin with headphones.
- Shared local memory hub: MemPalace pinned to 3.11.0, with one loopback-only `mempalace serve` LaunchAgent (port 8766, token 0600). Decisions' memory adapter now goes through the hub over MCP/HTTP, with a local journal fallback, and never opens Chroma while the hub is up.
- `distr.core.mempalace.installer` (install/uninstall/status) and the first-run bootstrap (`firstrun.maybe_bootstrap`). `installer/install.sh` runs it by default.
- Harness wiring for Claude Code, Codex, Cursor, Kilo (stdio forwarder) and Pi (skill). It applies only to installed harnesses, backs up configs, is idempotent and removable.
- Frustration capture (Laya with regex fallback, redaction on by default) and a nightly review every second night that queues proposals for approval and never applies them automatically. Reviewer order: codex, then claude, then Decisions LLM (OpenRouter `minimax/minimax-m3.1-flash`, then free `thinkingmachines/inkling-small:free`).
- Off switches: the `frustration_capture` setting, `DECISIONS_FRUSTRATION_CAPTURE`, `DECISIONS_MEMPALACE_HUB` and `DECISIONS_MEMPALACE_HARNESS_WIRING`.
- In developer debug mode, a daily self-review can flag recurring issues from recent activity and suggest improvements for review. It does not edit project files.
- The orchestrator can watch Mailshot for client issues (for example a wrong invoice rate), raise a Telegram and Incoming proposal with a fix plan and a drafted reply, and wait for approval before any write. It does not send mail to the client, and it will not apply Tensology's own rate when that is not the client's agreed rate.
- Planning can turn a project's blueprint and page stencils into Backlog tickets in a fixed order: the base template first, then pages in dependency order, each with the page stencil, acceptance, and planning notes.

### Changed

- Raised the WebRTC capture limit to 2560 × 1600 and widened the bitrate range to preserve detail on high-resolution displays. ([WebRTC changes](https://github.com/tensology/decisionsai/commit/a97503d439ff531c91dfff47a74ef545d2adc90c))
- Expanded Planning scans to recognise server-rendered pages and React routes declared in application code. Scans skip generated bundles and reuse the last result when project files are unchanged.
- Added page thumbnails and saved node positions to the Planning map. The Data tab now combines project files and the database diagram.
- Expanded the Development sidebar to show projects, boards, workflows, and active work with read controls. Planning links to the relevant ticket, and Development flags overdue tickets.
- Updated blocked workflow runs to look up missing context, such as a repository path, and retry once before requesting input.
- Moved job progress to a single updating Telegram message and added a status line in Remote.
- Aligned Remote’s slide-to-cancel strip with the held voice button, added counts for Boards and Incoming, and tied the voice button to the active thread’s agent.
- Updated the read-aloud player to stay open between replies, handle longer sentences, and read clipboard contents or selected text on request.
- Updated vision requests to use the selected model and report when image input is unsupported. Web search results include titles and source links.
- The MemPalace bootstrap prefers the installed package over the reference clone. Seed mining is skipped while the hub owns the palace.
- Planning can reuse a saved local test session to capture pages behind sign-in and attach a captured page to a route with a variable path.
- Work started from Gmail or a ticket run reports its steps as it goes: one updating Telegram message, or a status line in the Remote app when a live Remote session is open. Development thread timers still start with the run and pause when it ends.
- PMC verification also refuses database dump tools (`pg_dump`, `pg_dumpall`, `mysqldump`, and `sqlite3`), not only the earlier commit, push, deploy, and migrate commands.

### Fixed

- Fixed Jira links that showed the wrong project or board and board refreshes that missed edits within the same column.
- Fixed approval races between Telegram and Incoming. Both channels update the same decision, and a shared dispatch key prevents the ticket from starting twice. Declined and resolved Initiative suggestions stay dismissed.
- Fixed the desktop expiry check that prevented regular Incoming proposals from being launched or combined. Expired Initiative actions require fresh approval.
- Fixed Telegram messages and button presses being lost during brief desktop disconnects. The relay queues them for up to 15 minutes and replays them on reconnect. Callback IDs are retained across restarts to prevent repeat execution.
- Fixed the Remote keyboard and display controls disappearing when the WebRTC feed reconnects.
- Fixed Remote replies being dropped during relay reconnects. Delivery retries preserve the original request so a spoken follow-up resumes the same run.
- Fixed duplicate audio when several Remote pages were open. Only the page that made the request plays the reply.
- Fixed chat appearing stalled while `message_agent` waited for another agent to respond. The chat shows which agent is responding and clears the status when the call finishes. ([Agent progress fix](https://github.com/tensology/decisionsai/commit/7ec850a849c19b4a8feaf6dbd6fe60a0845cb59b))
- Fixed workflow runs being marked failed while the configured fallback model was still working.
- Fixed superseded replies replaying in the read-aloud player.
- Fixed Hayley animations failing to play in Safari by encoding them as VP9 profile 0. ([Safari animation fix](https://github.com/tensology/decisionsai/commit/8867ffcdb946066a18c4c46b80cee0196bb783d1))
- Fixed background LiteLLM calls ignoring the provider key saved in Settings. The startup check prompts for setup when no usable provider is configured.

### Security

- Blocked project tools from reading credential files and redacted recognised credential values from tool and chat output.
- Replaced the live updates URL token with a single-use stream ticket.
- Restricted Planning preview captures to `GET` requests so rendering a page cannot submit a form.

## [2.9.5] - 2026-11-07

### Added

- Packaged the portable Apple Silicon app as a DMG.
- Added local speech engine and voice selection during setup, alongside cloud provider setup.
- Added update checks and installation from Settings for Git installations.
- Added standalone Pi CLI access in Development and made the sidebar easier to collapse.
- The Apple Silicon DMG bundles Python and native dependencies, so the app can run without a separate Python installation. Settings and downloads are stored in macOS Application Support.
- Added optional Vosk and Whisper speech downloads and a separate avatar media pack. Model downloads report progress and are checked before activation.
- Added a background update check to the bundled macOS app. When a newer stable release is available, the app offers a link to the download page for manual installation.
- Added a notification sound picker and shared workflow threads.
- Added an Incoming proposal view with separate Details, Tasks, Files, and Source tabs.
- Added drag-to-merge for Incoming proposals that belong to the same project.
- Added cron time windows, notification rules, and read-only execution for scheduled Automations.
- Added email Quick Reply in Incoming and read-only Gmail search for scheduled workflows.
- Added scheduled publishing of a single media item to WhatsApp Status and distinct reporting for dry runs.
- Added managed workflow classes and a ticket router that records why it picked a workflow.

### Changed

- Made push-to-talk interruptions more reliable and kept queued speech from building up behind newer work.
- Updated workflow reports to distinguish completed from stopped runs and display token counts reported by the coding tool.
- Cached profile pictures for linked WhatsApp conversations locally for 24 hours.
- Cached the Incoming proposals list so refreshes can update it without clearing the visible view.
- Adjusted Actions, Snippets, and Settings layouts for smaller screens.
- Refreshed managed workflow contracts in place at startup so existing workflows pick up phase changes.

### Fixed

- Fixed custom voice personality lookup and kept the configured voice when opening chat settings.
- Fixed new workflow runs using retired links and marking steps complete when the result was inconclusive.
- Fixed macOS tray crashes triggered by starting or stopping push-to-talk and dictation. Tray updates now run on the next event-loop tick.
- Fixed the Whisper startup crash loop caused by an incorrect native library path in `pywhispercpp`.
- Fixed live chat losing early tokens, including dictated replies. The first token can create the reply bubble, and events use the conversation ID the browser subscribes to.
- Fixed live chat updates stopping after a WebSocket reconnect. The browser resubscribes without a page refresh.
- Fixed chat tokens appearing only after the browser tab became active. Incoming tokens no longer depend on an animation frame to render.
- Fixed Fish Audio replies playing too fast when synthesis and playback both applied the selected speed.
- Fixed read-aloud losing sentences or queuing several reads of the About page. Stop also works without an active chat.
- Fixed stale WhatsApp conversations after restart. Reconnecting fetches missed messages, and Incoming matches linked WhatsApp conversation IDs more reliably.
- Fixed slow device detection blocking the voice agent. Probes now cache results, back off after failures, and refresh the default device when it changes.
- Fixed email replies using a thread ID as the recipient address.
- Fixed nested tool schemas rejected by strict providers such as Gemini.
- Bound the memory lookup timeout so a slow local memory service cannot stall every chat turn.
- Fixed Initiative repeatedly proposing work that could not progress.
- Preserved the routed workflow when updating its Development thread failed.

## [2.9.4] - 2026-10-22

### Added

- Added live Development pipelines for taking project work from intake through planning, coding, checks, and review.
- Added an Automations calendar and scheduling controls.
- Added tools for finding, selecting, and opening existing Development threads.
- Added full message and thread views for connected inboxes.
- Added a Development hot-corner drawer for opening project work from the desktop.
- Added a completion protocol that records required checks and evidence for Development work.
- Added support for tool requests from GPT-5.6 Luna.
- Added UI template packs and qualification checks to the Development harness.

### Changed

- Brought Incoming, Planning, Workflows, and Terminals into one Development workspace and improved how they hand work off.
- Improved routing to Pi, Claude Code, Codex, and Cursor with manual and automatic tool selection.
- Expanded workflow run and learning record review.
- Expanded workflow coordination, execution contracts, model policy, and planning workspace controls.
- Consolidated UI guidance around the UI/UX System skill and updated the frontend skill router.
- Added per-project model catalogue probing and included completion evidence in Development reporting.

### Fixed

- Fixed macOS dictation insertion losing focus. The transcript is inserted into the app that had focus when dictation started.
- Fixed multi-step requests that read Gmail and then create or update Calendar events.
- Fixed Google connection checks and voice fallback when the selected route was unavailable.
- Fixed project startup corrections being routed without enough project context.
- Fixed confirmation prompts blocking ordinary document creation. Overwriting an existing file still requires confirmation.
- Fixed focus regressions in the desktop overlay and animation updates for relay-connected avatars.

## [2.9.3] - 2026-10-07

### Added

- Added editing and saving existing Jira and Trello tickets from Development.

### Changed

- Improved dictation into the active app, media commands, and Oracle visibility during voice and desktop actions.
- Expanded design, accessibility, frontend, animation, and product-quality skills. Kept them available to Codex and Cursor through setup and recorded the skills and model used in Development.
- Licensed DecisionsAI under MIT. The hosted site and relay use separate service and privacy terms.
- Grouped the Planning sitemap by page access.
- Hardened runtime cleanup and moved unused bundled material out of the main repository tree.
- Expanded project scanning to resolve Django URL patterns, views, and templates, and refresh cached sitemaps when source changes.

### Fixed

- Fixed project, ticket, and thread links being lost between intake and coding-tool handoff.
- Fixed duplicate changes when an interrupted or retried turn invoked a connected tool again.
- Fixed Google Calendar edits losing the original event or time zone. Calendar changes retain an audit record.
- Added recovery for transient failures during provider streaming.
- Fixed Telegram chat turns using a different provider route than the associated chat.
- Fixed Fish Audio fallback and voice identity handling when the requested voice was unavailable.
- Aligned runtime schema handling and relay endpoints after the service migration.
- Fixed large or multiline dictation inserts being sent as individual keystrokes. They are pasted as a block without sending an extra Enter.

## [2.9.2] - 2026-10-02

### Added

- Enabled local project memory by default. The app can start while optional memory tools still need setup.
- Added Telegram review for WhatsApp requests before ticket creation and approval for replies drafted after QA.
- Included a local seed library for page layouts, planning conventions, and domain examples. First launch loads it in the background.
- Added an execution cost ledger that can link provider usage and local resource estimates to a deliverable and roll totals up in Reports.

### Changed

- Improved echo cancellation and start, stop, and interruption handling in continuous voice mode.
- Expanded Hayley animations for listening, dictation, recording, actions, thinking, file drops, snippets, and speech. Added transparent previews in the Skins editor.
- Recorded feedback on individual skills and let DecisionsAI propose a change for review.
- Improved intake, relay reliability, workflow dispatch, and connected-service settings.
- Moved continuous conversation echo handling to an acoustic echo canceller while keeping push-to-talk independent.
- Preloaded shortcut-triggered Hayley animations. Speaking follows audible text-to-speech and does not reopen a hidden avatar.
- Enabled human checkpoints by default for workflow runs and preserved explicit checkpoint settings on save.

### Fixed

- Fixed Development reporting no changes when a coding tool created files that were untracked at the start of a run.
- Fixed WhatsApp relay reconnects trying to open a socket before authentication succeeded. Authentication failures now use reconnect backoff.

### Security

- Required a Telegram-related request or an explicit instruction before uploading a desktop file to Telegram.

## [2.9.1] - 2026-09-21

### Added

- Added Fish Audio as a spoken-reply provider alongside ElevenLabs in Voice Setup and chat.
- Added a change manifest to Development for reviewing files edited in a turn and undoing isolated changes.
- Added project plan builds that create linked tickets with parent relationships and dependencies. Rebuilding an unchanged plan reuses its tickets.
- Added read-only Plan mode for direct Development sessions and workspace creation for projects without a linked folder.

### Changed

- Loaded available voices directly from the provider library and labelled licensed voice packs. Custom voices could still be created through the studio.
- Moved Fish Audio and ElevenLabs voice lookups to the background so Settings and chat stayed responsive.
- Planning builds validate referenced wireframes and reject stale or conflicting edits before writing tickets.
- Switched Fish Audio replies to PCM over the provider WebSocket using `s2.1-pro-free`. Settings voice samples remain available as WAV files.

### Fixed

- Updated setup to accept existing voice library IDs from connected providers.
- Fixed interrupted Development executions being shown as active after restart.
- Fixed the voice personality editor opening for library-only rows. Editing is available for locally saved voices.

## [2.9.0] - 2026-09-11

### Added

- Created a project-based Development workspace with Planning, Incoming, Boards, Workflows, Terminals, Reports, and threads that keep their history.
- Added more ways to select and route coding tools and models. Included Impeccable, ECC, and an expanded skill library.
- Added OpenAI Realtime speech-to-speech alongside separate speech recognition and synthesis.
- Linked incoming WhatsApp requests to tracked project work.
- Added Monk Mode to limit distractions and made it stop blocking when the app closes.
- Added clipboard-to-audio export across speech providers with chunking for long passages.
- Added OpenAI models `gpt-transcribe` and `gpt-live-transcribe` and AssemblyAI’s `universal-3-5-pro` to the speech settings.
- Added Jira intake that routes issues into the Development workspace with their project context.

### Changed

- Kept a request’s project, ticket, files, and review evidence together as it moved between tools. Updated the tray and context menus to open the right workspace.
- Improved echo cancellation and double-talk detection in continuous mode. Push-to-talk remains separate.
- Shared project context across Initiative, messaging, scheduled jobs, and workflows, and reduced unnecessary background and storage activity.
- Moved community support and updates from IRC to Discord.
- Updated ElevenLabs to SDK 2.65.0, with v3 and conversational model support, direct PCM streaming, and a compatibility playback path.
- Made Timeline the default workflow view. Ring rendering loads on demand, and preset discovery runs after the browser becomes idle.
- Moved storage maintenance off the web UI thread. Cleanup preserves ticket evidence and referenced media while compacting old progress events.

### Fixed

- Bound SQLite write-ahead log growth with automatic checkpoints and a shutdown checkpoint after database connections close.
- Fixed the first push-to-talk capture missing audio.
- Fixed audio preference recovery overriding an explicit hands-free setting.
- Fixed Telegram delivery and routing for screen and mail requests.
- Fixed overlapping playback on interruption. Continuous mode now clears queued player audio before the next turn.
- Fixed hands-free Oracle glow and audio routing when voice state changes.

## [2.8.5] - 2026-07-17

### Added

- Showed progress, elapsed time, useful activity, and the result together for long-running chat requests.
- Added follow-up messages that can steer an active run, with a separate **Stop** control.
- Added a default Development workflow for coding tickets, with planning, execution, review, retries, and reporting.
- Made ticket progress visible from **Backlog** through **In Progress**, **QA**, and **Complete**. Added desktop and mobile checks for steering, reconnection, and run recovery.
- Added provider and spending checks before dispatching workflow steps, plus readiness-aware timeouts for local models that need to start.
- Added correction and re-review steps to the built-in Development workflow with a bounded retry loop and final reporting.

### Changed

- Made activity summaries easier to read, hid repeated or sensitive details, and improved progress controls on phones.
- Resumed from the last project, ticket, and notes after a long gap. Kept project decisions and mistakes available when work changed hands between tools.
- Limited Initiative to relevant suggestions. Used light, temporary context about the active app for suggestions and kept deeper screen inspection on demand.
- Reused existing workflows where they fit. Kept model and provider choices visible, with **Auto** or a pinned choice for each difficulty level.
- Kept Telegram messages, media, approvals, and run controls attached to the same work as on desktop.
- Archived superseded workflow presets while preserving run history, ticket links, evidence, and project defaults.
- Preserved generated execution settings when importing workflow definitions.
- Limited passive desktop context to the active app and expired it after a day. Screenshots remain available on demand.
- Kept a model pinned by workflow difficulty and added a visible explanation when a paid route cannot run and a free route is available.

### Removed

- Removed the obsolete Spotify workflow harness.

### Fixed

- Fixed active runs disappearing after refresh or disconnect. Recovered runs apply late events in order and report completion, failure, or a stall.

## [2.8.0] - 2026-06-14

### Added

- Added an Automations calendar and job controls for editing, scheduling, manual runs, and run history. Included presets for daily planning, inbox checks, WhatsApp intake, and reports.
- Added live time tracking with board export and ran scheduled jobs in the background while chat remained usable.
- Added import, editing, and export for workflow step lists called Loops, with per-step tools and skills and support for steering a run while it waits on a coding tool.
- Added time limits for stuck steps and launched the next step when the current one was complete.
- Added setup for Codex, Cursor, Claude Code, and Pi, plus support for finding and resuming existing coding sessions from chat.
- Added an IRC page for community chat inside DecisionsAI.
- Added streaming spoken replies and a Stop control to Remote.
- Added calendar blocks for scheduled work and persisted schedule edits.
- Included automation presets for timesheet export, end-of-day wrap-up, and weekly board review.

### Changed

- Routed tickets to the tool and model configured for their difficulty. Added the option to discuss a ticket in chat before starting a workflow.
- Combined model choices for chat, coding, vision, images, desktop control, workflows, and boards on one page.
- Improved screen-aware clicking, typing, waiting, and voice replies after tool use. Routed replies to Telegram or the Remote app.
- Made Snippets, Agent, and Dictate easier to reach in Remote. Linked WhatsApp numbers to ticket boards and simplified ticket links.
- Displayed automation runs as chat activity so they can be distinguished from messages typed by the user.
- Improved workflow ticket dragging, including drops onto external boards.
- Optional model slots inherit the conversation model when left empty.

### Removed

- Removed the unused Sub-agent model slot.

### Fixed

- Fixed Remote clicks failing to use the selected pointer location.
- Fixed the Oracle file-drop glow staying active after the file drop completed.

## [2.7.17] - 2026-06-05

### Added

- Added an Automations page to create, edit, schedule, and run saved jobs and review their history.
- Added project and session reporting from Cursor and Codex, including chats started outside a workflow.
- Opened a live agent thread when sending a ticket and kept it linked to the correct project and conversation.
- Kept browser screenshots, console output, and network evidence with the workflow, automation, project, or coding session that started the run.
- Added daily triage and a morning brief that draws on connected project sources.

### Changed

- Improved setup and repair for Codex, Cursor, and Claude Code. Added ECC skills and reduced duplicate skill entries.
- Routed desktop and Telegram replies through the same rules, reducing idle notices and making provider errors easier to understand.
- Improved board loading, ticket controls, and the switch between Messages and Boards. Hid internal workflows from the regular workflow list.
- Separated conversation history from longer-lived preferences and cleaned up orphaned coding sessions.
- Kept requests for Telegram Remote links intact while the desktop agent bridge starts.

### Fixed

- Held incoming Telegram messages until the agent was ready, deferred rate-limited replies, and removed duplicate automation reports.
- Fixed workflow planning stopping when the selected model is unavailable by adding a fallback route.
- Fixed unreliable startup of dictation capture.

## [2.7.16] - 2026-05-30

### Added

- Showed the coding tool, recent events, checks, retries, approvals, and next action in active workflow runs.
- Kept a record of the work sent to Codex, Cursor, or VS Code and the progress, blockers, evidence, and result that came back.
- Saved what a failed step expected, what it observed, and what to change so a retry could use that evidence.
- Added workflow rules based on recurring feedback and attached relevant skills and rules to tickets before handoff.
- Added regression coverage for handoffs, learning, approvals, validation, retries, and reconnects.
- Added a completion command for Cursor and VS Code to return an IDE run’s result to the originating workflow.

### Changed

- Included project and workflow details in coding handoffs. Kept work waiting for a result and added a way for the editor to report completion.
- Made Telegram reconnects quieter. Improved saving of existing service keys and cloud model settings.
- Preserved cloud model names and existing credentials when saving provider settings.

### Fixed

- Avoided turning the same WhatsApp messages into tickets twice, and explained when there were no new messages to process.

## [2.7.15] - 2026-05-13

### Added

- Restored the dedicated Snippets page, including optional shortcuts and pasting at the cursor from Remote.
- Added the first DecisionsAI worker plugin for Codex. It provides project, ticket, workflow, and Initiative context and a route for reporting progress back.
- Added numbered snippets and a shortcut to the shared snippet list in Remote.

### Changed

- Improved Remote dictation, agent requests, screenshots, and reconnects. Added access to Skills and Workflows.
- Improved how ElevenLabs and other voice providers handle punctuation, long replies, and sentence breaks. Dictation can use the previous reply when you say “type that out.”
- Improved the project CLI setup and selection for Pi, Cursor, Claude Code, and Codex.
- Tightened how Initiative scans for work, asks for approval, and hands tickets to workflows. Added clearer results and feedback when a step finishes.
- Improved Telegram and WhatsApp relay connections, storage, media cleanup, and WebSocket authentication.

### Fixed

- Fixed streamed speech breaking on slashes, punctuation, and long sentence boundaries.

## [2.7.14] - 2026-05-10

### Added

- Recorded workflow starts, waits, resumes, cancellations, and step results in the original chat.
- Added a computer-use step for workflows. It observes the screen, performs an action, checks the result, and stops when it reaches a limit.
- Added explicit clipboard writing and improved how generated or dictated text is typed into apps.

### Changed

- Grouped related tool calls in Chat and kept late activity with the reply it belonged to. Removed duplicate status text and empty reply bubbles.
- Improved ticket creation from chat and attached recommended skills across local, Trello, and Jira boards.
- Limited repository-local ticket files to development mode and kept project and workflow context with generated tickets.
- Made shortcut changes take effect immediately. On macOS, the defaults are `Option + Command` to talk and `Control + Command` to dictate.
- Expanded tests for workflow activity, ticket creation, shortcuts, dictation, clipboard tools, and desktop control.
- Centralised shortcut definitions and validation across Preferences and the live Oracle listener.

### Fixed

- Fixed hold-to-dictate so it types what you say. Synced shortcut settings with how the Oracle handles pressed and released keys.
- Fixed modifier-only dictation shortcuts dispatching transcripts as commands. Dictated text now goes directly to text entry.

## [2.7.13] - 2026-05-05

### Added

- Added stricter confirmations before destructive file actions.

### Changed

- Improved workflow continuation and resuming so longer runs were less likely to repeat a step or stall.
- Improved Initiative status and recovery, WhatsApp media paths, and tool selection.
- Preserved more context when resuming longer workflows and logged Oracle state transitions for troubleshooting.

### Fixed

- Fixed an Oracle state that could get stuck on Thinking after another press of push-to-talk during a reply.
- Reset the Oracle to Idle when a stopped or cancelled turn leaves it stuck in Thinking.

## [2.7.12] - 2026-05-03

### Added

- Added live browser updates for app events. Improved desktop helper compatibility checks and reconnects.
- Added tests for live events, workflow behaviour, file safety, and media paths.
- Added a browser skill editor with create, edit, and delete controls.

### Changed

- Improved workflow resuming, step safety, and context limits. Moved export, duplicate, download, and delete controls into the workflow’s right-click menu.
- Strengthened file confirmations, Initiative status checks, WhatsApp media resolution, and model-to-tool routing.
- Improved voice playback timing and fixed issues in Boards, Chat, and Settings.
- Moved web events to server-sent updates at `/api/events/stream` and added desktop helper protocol version checks with reconnect backoff.

### Fixed

- Fixed voice commands to bring an open app to the foreground being routed as a generic request.

## [2.7.11] - 2026-04-27

### Added

- Added drag-to-reorder for workflow steps, clearer run and wait states, and a list of which boards use the workflow.
- Added support for linking Cursor and VS Code workflow runs to existing tickets and reporting their status.

### Changed

- Split Agent Context into individually editable entries.
- Preferred the board-triggered run if a schedule tried to start the same workflow at the same time.
- Asked for a name when saving an action recording. Added configurable shortcuts for recording, opening app pages, and cycling Oracle skins.
- Improved quitting after confirmation and smoothed text-to-speech playback when events happen close together.
- Improved Oracle WebM playback sharpness on high-DPI displays.
- Added confirmation prompts to workflow step stop and delete controls.

### Fixed

- Fixed duplicate workflow steps and waiting steps that failed to continue. Added project details to active run summaries.

## [2.7.10] - 2026-04-26

### Added

- Added a reset control for individual step results.
- Added single-board and all-board check-in scopes and clarified the result when no check-in ran.

### Changed

- Combined shared workflow instructions and variables under **Agent Context**.
- Moved Schedule to the end of the tab row and grouped export, download, and duplicate with the selected workflow.
- Moved **Add Steps from AI** below the step list and made idle and cancelled steps easier to read.
- Aligned the main navigation with the page content.

### Removed

- Removed the Draft, Active, and Paused status controls from the workflow header. Run, Reset, and Delete became the primary actions.

## [2.7.9] - 2026-04-22

### Added

- Added image previews for outbound WhatsApp media and duration labels for audio messages.

### Changed

- Improved loading of WhatsApp photos, voice notes, and documents in Boards.
- Requested the correct relay item if an attachment was not already on the desktop.
- Kept consecutive media messages separate so each kept its own thumbnail.
- Improved photo and video sizing. Showed attachments as links when there was no preview.
- Cleaned up unreferenced relay media and split the WhatsApp message interface into smaller modules.

### Fixed

- Fixed the ticket board staying hidden after a tab switch and modal overlays appearing during board startup.

## [2.7.8] - 2026-04-17

### Added

- Turned a WhatsApp conversation into a Backlog ticket in one click and marked the messages included.
- Added terminal startup from chat using saved project commands, including shell aliases.
- Added live coding-tool activity and Pi model switching in the CLI tab.
- Added spoken Pi completion summaries and delivery to the originating Telegram chat.
- Stored WhatsApp messages locally and streamed incoming messages to the Boards view.
- Added Masko AI skin generation and refreshed skin cards when the selection changes.

### Changed

- Kept Projects and Boards linked both ways. Included attachment links when copying a ticket.
- Updated the project details view and included tool calls and failures in the terminal overview.
- Grouped Pi model choices by provider in the project CLI and restarted the CLI with the newly selected model.

### Fixed

- Fixed spoken replies going silent after tool execution across the agent process boundary.
- Fixed the WhatsApp Messages tab being hidden when a connected account had no loaded messages yet.

## [2.7.7] - 2026-04-16

### Added

- Added the Pi coding agent to Chat and included it in setup.
- Added terminal output to the assistant’s context for diagnosing build and test failures.
- Added six Step Runner presets for common work, including file operations, app launching, HTTP checks, Python tasks, and browser automation.
- Added an interactive project terminal with a read-aloud overview of recent commands and startup output.

### Changed

- Set the release defaults to `minimax-m2.5:cloud` for chat and `glm-5.1:cloud` for coding on new installations.
- Renamed Kanban to Ticket Boards in the interface and moved it next to Chat.

### Fixed

- Fixed the Oracle’s listening indicator failing to activate or stay visible in hands-free mode.

## [2.7.6] - 2026-04-14

### Added

- Added intent-based tool selection with safety checks for smaller models.
- Added scheduled Initiative checks with four modes. Added an option to start DecisionsAI when you log in.
- Added window controls for minimising, maximising, closing, and moving windows between displays.
- Added local Coqui XTTS v2 voice cloning.

### Changed

- Expanded the desktop helper with screen analysis, Python execution, dragging, scrolling, and waiting for elements.
- Reworked workflow execution to handle background tools, continuation, and timeouts more reliably.
- Grouped chat, coding, vision, images, desktop control, workflow, and board model choices in Settings.
- Named four Initiative modes: `observe`, `assist`, `operate`, and `own`. Each scheduled cycle applies its mode’s action policy.

### Removed

- Removed remaining legacy Step Runner paths after moving execution to Workflows.

### Fixed

- Fixed silent voice replies and incorrect voice selection.

## [2.7.0] - 2026-04-09

### Added

- Added live skin previews, looping and forward-and-back animations, and a resize setting for the Oracle.
- Added a guided KiloCode setup for free cloud models.
- Added Remote dictation, agent input, window switching, and more keyboard commands.
- Added voice commands for opening app pages and specific settings.
- Added an initial setup form and a matching New Chat dialog. Each loads provider, model, voice, and skin choices in the background.

### Changed

- Combined Step Runner and Workflows. Existing sessions moved across on startup.
- Improved speech recognition and fast-action routing. Bundled website styling locally for offline use and applied workflow schema updates on startup.
- Removed duplicate tool descriptions from the Ollama prompt and limited the model picker to models with tool support.

### Fixed

- Fixed speech recognition startup when Whisper cannot load by falling back to Vosk.

## [2.6.9] - 2026-03-31

### Added

- Added Google Gemini and Gemma model selection and made API key, quota, and rate-limit errors visible in chat.
- Added board archiving and restoration, and bulk ticket creation from a voice request.
- Added a project CLI tab for sending instructions and reviewing the execution log.
- Added Kiro CLI as a coding tool for project work.

### Changed

- Sent project tickets to the configured coding tool, kept a live record of its activity, and sent completed work through QA.
- Linked boards to projects and added scheduled check-ins, lane routing, and support for local, Trello, and Jira boards.
- Matched Telegram replies to text or voice input and remembered your text-only preference.
- Sent actual tool results back to Telegram and cleared old screenshot flags between replies.
- Improved Windows shortcuts, uninstall, startup behaviour, and single-instance handling.
- Standardised voice provider names and stopped sentence splitting inside decimal or version numbers.

### Fixed

- Fixed restarting and exiting from background tasks. Added **Restart** to the Oracle menu.
- Fixed Jira and Trello boards disappearing or returning HTTP 401 by loading credentials through the settings store.
- Fixed Anthropic chats losing history and empty follow-ups after tool use.
- Fixed Windows app launching for programs available as Start Menu shortcuts.
- Fixed Windows foreground-window activation when launching or switching apps.

## [2.6.8] - 2026-03-27

### Changed

- Required Python 3.12 at installation to match supported native packages.
- Pinned compatible dependencies for Windows and improved how installation retries handle the package cache.
- Pinned Pydantic and its native core so Windows installs can use binary wheels without a Rust toolchain.

### Fixed

- Fixed conflicting Windows speech-engine libraries that stopped Kokoro from loading.
- Validated the ONNX Runtime native extension before launch and reported a clear installer error if the DLL could not load.

### Security

- Explicitly blocked the compromised LiteLLM versions 1.82.7 and 1.82.8 in the installer, including cached installs.

## [2.6.7] - 2026-03-27

### Added

- Added a disconnect button for Google and checkmarks for connected services.
- Supported bulk ticket creation by voice, consolidated configuration, and showed the version at startup.
- Added automatic Ollama and Visual C++ Redistributable installation on Windows when required.

### Changed

- Improved the Windows installer with Git setup, build tools, long-path support, and a command you could run from any folder.
- Used the configured chat voice for Telegram replies, forwarded the welcome message, and kept connected Macs awake for Telegram.

### Removed

- Removed Qwen3-TTS because of voice reply delays. Kept Kokoro and ElevenLabs as voice choices.

### Fixed

- Fixed mouse-centre commands, blank push-to-talk transcripts, and an idle timeout that stopped the agent.
- Fixed Google OAuth setup showing a stale connection state and failing to continue after uploading the OAuth configuration.

## [2.6.6] - 2026-03-25

### Added

- Added a Skins gallery with live previews, round Oracle designs, and transparent avatars.
- Added separate skin animations for listening, thinking, working, and attention states.
- Added regular loops and forward-and-back playback for video and GIF animations.
- Added background removal for avatar videos, configurable glow effects, and animated Oracle backgrounds.
- Added support for static or animated skins with configurable desktop menu names.
- Added a file format for installing custom skins and automatically moved existing Oracle settings into the new system.
- Added automatic discovery of custom skins through `skin.json`, with configurable shape, border, shadow, scale, and per-event effects.
- Added per-event glow styles for breathing, push-to-talk, dictation, and successful file drops.

### Changed

- Migrated existing Oracle background preferences into the new skin system on first launch.

### Fixed

- Fixed push-to-talk getting stuck after a drag, glow effects persisting after release, and animation flicker.

## [2.6.0] - 2026-03-23

### Added

- Added saved actions as Step Runner steps and improved run controls and pass/fail routing.
- Added a Playwright tool that can open a browser, capture screenshots, and report console errors and failed requests.
- Added a phone-friendly Telegram remote for viewing displays, dragging the pointer, and moving files between devices.
- Sent full-page screenshots, browser console output, and failed requests together to the vision model for browser diagnostics.

### Changed

- Reorganised the codebase and removed unused code.
- Made Chats, Actions, Step Runner, and Snippets available from the remote interface.

### Fixed

- Fixed startup issues when loading a persona, improved custom voice settings, and reduced repeated database work.

### Security

- Protected Remote sessions with signed links and rate limits.

## [2.5.0] - 2026-03-21

### Added

- Added a local REST API for creating chats, sending messages, starting saved actions, and running Step Runner from scripts.
- Published interactive API documentation at `/docs/` for the local service on port `8765`.

### Changed

- Switched chat models and voices without restarting the agent. Kept conversation history when switching chats.
- Updated the default local chat, coding, and vision models and the Kokoro voice for new installs.
- Used the vision model selected in Settings without silently substituting another.
- Set fresh-install defaults to `qwen3:8b` for chat, `qwen2.5-coder:7b` for coding, `qwen3-vl:2b` for vision, and Kokoro Heart for speech.

### Fixed

- Fixed first launch, push-to-talk after chat switching, silent replies after tool use, visible tool-call text, audio crashes, and speaker volume recovery.

## [2.4.0] - 2026-03-20

### Added

- Added a custom-voice setup wizard for recording or uploading reference audio. Custom voices are managed in Settings or Chat and supported in conversations, previews, and Telegram.
- Accepted WAV, MP3, M4A, and WebM reference clips in the custom voice wizard. Custom voices could also be used in saved audio.

### Changed

- Supported local Kokoro voice cloning and ElevenLabs cloning.
- Rebuilt screen understanding so the agent could read errors, find and click controls, identify the active app, navigate menus, or fill in a form.
- Combined text recognition, image matching, and vision models for screen tasks. Smoothed pointer movement to targets.
- Improved echo cancellation and interruption handling in hands-free mode.
- Gated hands-free input based on speech and speaker-echo levels to reduce accidental interruption.

### Fixed

- Fixed pronunciation of common contractions.

## [2.3.1] - 2026-03-18

### Added

- Added custom voices through ElevenLabs and Qwen3-TTS, with automatic reference transcription and support in previews and live replies.
- Added batch and PowerShell launchers for Windows with automated setup.
- Used Whisper to transcribe custom voice references automatically and added custom-voice deletion from the picker.

### Changed

- Loaded provider and voice choices from one registry so the app and Settings showed the same options.
- Improved Qwen3-TTS on Apple Silicon, kept its model files in the local models folder, and changed voices without reloading the model.
- Updated the active Settings icon and adjusted voice dependencies for Python compatibility.

### Removed

- Removed Replicate from the provider list.

### Fixed

- Moved Qwen3-TTS inference to CPU on Apple Silicon to avoid a crash in the Metal backend.

## [2.3.0] - 2026-03-18

### Added

- Added running, completed, and failed states to Step Runner, with controls to cancel a run or skip a stuck step.
- Added Qwen3-TTS as a local voice option.
- Added a prompt when the agent cannot find a target in the visible screen area.

### Changed

- Gave the agent the current step and goal, and ran missed scheduled work at startup.
- Improved chat switching and push-to-talk timing.
- Marked Step Runner steps as failed after five minutes without completion and continued the run.

### Fixed

- Fixed Step Runner showing the wrong reply for one-step runs and labelling failed runs as completed.

## [2.2.0] - 2026-02-08

### Added

- Began testing browser automation with Playwright.
- Added unified access to models from multiple providers through OpenRouter.

### Changed

- Moved Settings, Actions, Snippets, and Projects into tabs in the browser.
- Reorganised tools and shared utilities.

## [2.1.9] - 2026-01-29

### Added

- Enabled screenshots and image analysis for vision-capable models from Anthropic, OpenRouter, Groq, KiloCode, and Ollama.

### Changed

- Compressed images before sending them to vision models to reduce upload size.

## [2.1.8] - 2026-01-26

### Changed

- Updated voice, model, tool, and database dependencies.
- Made PyTorch optional for actions to improve compatibility on macOS.

### Fixed

- Fixed an import path and database migrations, and improved errors for optional dependencies.

## [2.1.7] - 2026-01-19

### Added

- Added voice commands for opening projects in Cursor or VS Code, with fuzzy matching for transcribed project names.

### Changed

- Improved the project layout, context items, and file associations.
- Improved board drag-and-drop, status changes, and audio device switching with fallback.
- Restored Python 3.10 compatibility for that release, updated Kokoro requirements, and fixed a project-selection error when tool inputs were empty.

### Fixed

- Detected duplicate app instances and prevented them competing for resources.

## [2.1.6] - 2026-01-13

### Added

- Added OpenAI Realtime recognition for hands-free mode with a batch option for push-to-talk.

### Changed

- Moved hands-free AssemblyAI transcription to its v3 streaming API.
- Reloaded the agent when changing a speech or language model and showed the active recognition model in transcription output.

### Fixed

- Fixed AssemblyAI hands-free transcription failing when it requested a deprecated streaming model.

## [2.1.5] - 2026-01-03

### Added

- Added double-click, clipboard shortcuts, navigation keys, and a command for sending typed instructions to the agent.

### Changed

- Compressed Telegram screenshots and vision images to reduce transfer size.
- Reduced routine connection notices and kept brief reconnects from generating repeated Telegram notifications.
- Improved message queuing and idle WebSocket handling. Fixed shutdown errors and added a stop method for action playback.

### Fixed

- Fixed broken-pipe and connection-refused errors during shutdown.

## [2.1.4] - 2025-12-27

### Added

- Added Telegram voice and text commands and browser-based Remote access through `remote` and `remote control`.
- Added confirmations and safety checks for file operations.
- Added direct insertion of dictated text and clipboard contents without a model call.
- Added FLAC and other audio conversions, Cursor ticket creation, and clearer command routing.

## [2.1.2] - 2025-12-21

### Added

- Connected Google Calendar, Docs, Drive, Sheets, and Gmail.
- Added tools for calendar events, documents, shared files, and Gmail search, drafts, replies, and sending.
- Added Gmail filters for sent, drafts, starred, important, unread, trash, and spam messages.

### Changed

- Routed Google requests to the connected account and showed the outcome of connection tests.
- Authorised Google Workspace through OAuth 2.0 and added connection checks with feedback about missing APIs.

### Fixed

- Fixed Gmail drafts and inbox filtering, startup prompt formatting, and connection token handling.

## [2.1.1] - 2025-12-20

### Added

- Added tabs and a built-in changelog to the About window.

### Changed

- Improved emoji support and text replacements.

### Fixed

- Fixed nested scrolling in the About window’s changelog.

## [2.1.0] - 2025-12-10

### Added

- Added OpenRouter access to models from multiple providers using one key.
- Added direct support for Anthropic Claude and improved image understanding across providers.

### Changed

- Improved model selection in Chat and made provider connection errors clearer.

## [2.0.0] - 2025-11-25

### Added

- Added speaker diarization to audio transcription.

### Changed

- Redesigned the desktop interface with a dark theme and showed recording and playback status in the tray menu.
- Rebuilt saved actions and expanded tools for files, documents, transcription, images, snippets, and Cursor tickets.
- Improved streaming, memory use, and tool loading.

## [1.5.0] - 2025-10-28

### Added

- Added web search and tools for screenshot analysis, image understanding, and image generation.
- Added PDF page and document text extraction.
- Added tools to run Python, check system information, and type clipboard text.

### Changed

- Improved error handling.

### Fixed

- Fixed memory leaks in long-running sessions.

## [1.4.0] - 2025-09-20

### Added

- Added AssemblyAI streaming transcription with speaker identification and OpenAI Whisper as an alternative.
- Added ElevenLabs and OpenAI voices.
- Added in-session provider switching and chat persistence across restarts.

## [1.3.0] - 2025-08-15

### Added

- Added tools for files, documents, and audio transcription.
- Added clipboard editing and summaries, reusable snippets, and the ability to save conversation audio.
- Added controls for the Oracle globe and for starting or clearing chats.

### Changed

- Kept clipboard tasks from freezing the interface and improved spoken feedback timing.

## [1.2.0] - 2025-07-22

### Added

- Added streaming chat replies, searchable history, model selection, copy, and audio playback.
- Added mouse movement and clicks, text cursor movement, editing commands, media controls, and special keys.

## [1.1.0] - 2025-06-25

### Added

- Added dictation for typing and transcription for saving speech to the clipboard. Improved detection of when you’re speaking.
- Added audio playback controls, saving text as audio, window and shortcut commands, and switching between push-to-talk and continuous mode.

### Changed

- Switched the primary streaming speech recogniser from Vosk to Whisper.cpp.

### Fixed

- Fixed playback speed and duration calculations.

## [1.0.0] - 2025-05-15

### Added

- Added hands-free conversation, push-to-talk, streaming replies, and interruptions.
- Added the Oracle globe, voice commands, desktop input, window and media controls, and basic action recording.

### Changed

- Reduced memory use and response delays in real-time voice sessions.
- Supported Vosk recognition, Kokoro and ElevenLabs voices, and Ollama and OpenAI models.
- Moved voice processing to Pipecat’s frame-based pipeline.

## [0.9.0] - 2025-04-20

### Added

- Added basic Vosk voice commands, spoken replies, window opening, clipboard operations, and action recording.

### Fixed

- Fixed crashes and problems with audio playback and speech recognition.

## [0.8.0] - 2025-03-25

### Added

- Added mouse commands, keyboard shortcuts, and basic file operations.
- Added Vosk model download and setup, and improved command recognition and errors.

## [0.7.0] - 2025-03-05

### Added

- Added a chat window with conversation history and responses from Ollama.
- Connected Vosk speech recognition.

### Fixed

- Fixed memory leaks, freezes, and speech recognition crashes.

## [0.6.0] - 2025-02-15

### Added

- Added a settings window with saved preferences, model selection, and Vosk configuration.

### Fixed

- Fixed settings that failed to save and common configuration errors.

## [0.5.0] - 2025-02-01

### Added

- Added a desktop window for Vosk voice input and text output.

### Fixed

- Fixed startup crashes and unreliable recognition.

## [0.4.0] - 2025-01-20

### Added

- Added the first desktop window structure and an About window.

### Fixed

- Tested Vosk voice recognition and fixed issues with command-line mode.

## [0.3.0] - 2025-01-15

### Added

- Added basic Vosk recognition, command execution, and text output.

### Fixed

- Fixed crashes, command parsing, and voice integration issues.

## [0.2.0] - 2025-01-10

### Added

- Added the first tool and command structure and laid the groundwork for file operations.

### Changed

- Set up the Vosk dependency and improved early stability.

## [0.1.0] - 2025-01-05

### Added

- Added Vosk speech recognition.
