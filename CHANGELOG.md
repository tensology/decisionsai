# DecisionsAI Changelog

## What is DecisionsAI?

DecisionsAI is a free, open-source desktop assistant for voice, everyday tasks, and project work. Talk to the floating Oracle, dictate into another app, or use Agents to chat with a local model or a provider you connect.

**Planning** turns ideas into page maps, interface sketches, and tickets. **Development** gives those tickets a board and a thread where you can follow the work, review changed files, and see which checks ran. **Workflows** tie repeatable steps together, and **Automations** run scheduled jobs.

**Telegram** gives you access to your agent and the Remote app from your phone. DecisionsAI also connects to **Gmail** and other Google services, and can bring **WhatsApp** requests into Incoming for review. **Snippets** store text you reuse, and **Actions** replay recorded desktop tasks.

### Get started

- [Install DecisionsAI](https://github.com/tensology/decisionsai#install) and open the Oracle or Agents.
- Ask a question or try dictating into an app. On macOS, hold `Option + Command` to talk to DecisionsAI or `Control + Command` to dictate.
- For project work, connect a folder, open **Planning**, and describe what you want to build.
- To use DecisionsAI from your phone, link Telegram under **Settings → Advanced**, then send `remote` to the DecisionsAI bot.

## [Unreleased]

### Added
- Shared local memory hub: MemPalace pinned to 3.11.0, with one loopback-only `mempalace serve` LaunchAgent (port 8766, token 0600). Decisions' memory adapter now goes through the hub over MCP/HTTP, with a local journal fallback, and never opens Chroma while the hub is up.
- `distr.core.mempalace.installer` (install/uninstall/status) and the first-run bootstrap (`firstrun.maybe_bootstrap`). `installer/install.sh` runs it by default.
- Harness wiring for Claude Code, Codex, Cursor, Kilo (stdio forwarder) and Pi (skill). It applies only to installed harnesses, backs up configs, is idempotent and removable.
- Frustration capture (Laya with regex fallback, redaction on by default) and a nightly review every second night that queues proposals for approval and never applies them automatically. Reviewer order: codex, then claude, then Decisions LLM (OpenRouter `minimax/minimax-m3.1-flash`, then free `thinkingmachines/inkling-small:free`).
- Off switches: the `frustration_capture` setting, `DECISIONS_FRUSTRATION_CAPTURE`, `DECISIONS_MEMPALACE_HUB` and `DECISIONS_MEMPALACE_HARNESS_WIRING`.
- In developer debug mode, a daily self-review can flag recurring issues from recent activity and suggest improvements for review. It does not edit project files.
### Changed
- The MemPalace bootstrap prefers the installed package over the reference clone. Seed mining is skipped while the hub owns the palace.
- Planning can reuse a saved local test session to capture pages behind sign-in and attach a captured page to a route with a variable path.

## [2.9.6] - 2026-11-24

### Added

- Added a visual page designer to Planning with undo, redo, page deletion, and desktop and mobile previews.
- Added reusable widgets, layouts, and shared templates. Planning saves the design in the project’s planning folder.
- Added editable page stencils generated from rendered layouts, including columns, spacing, sidebars, inherited components, and links from controls to application logic.
- Added trial rendering for page designs and agent previews for build tickets. Trial renders write outside the project.
- Added support for creating multiple tickets from one conversation while preserving each ticket’s board and Development thread links.
- Added resume controls for interrupted workflows in Development review. Resumed runs preserve tool activity, changed files, and notices in the original thread.
- Added ticket-specific approval for code changes requested in chat, with approval cards on desktop, in Telegram, and in Remote. Investigation permissions distinguish between local edits and read-only production access.
- Added inbox triage that preserves original messages and attachments, identifies a project for review, and drafts a fix plan and reply. Supported fixes can be tested on a copy and verified after approval. Reply drafts accept typed or spoken feedback.
- Added per-chat agent, model, voice, and Oracle skin settings. Chat groups can use their own assigned agent.
- Added continuous voice conversations with echo cancellation and support for interrupting spoken replies on supported setups.
- Added more Hayley animations and a Llama skin with headphones.
- Added Remote touch gestures for pointer movement, click, double-click, and drag, plus two-finger right-click and scrolling and pinch-to-zoom.
- Added numbered monitor selection and a stitched **All screens** view in Remote.
- Added streaming text-to-speech in Remote. Playback starts as audio arrives, with live PCM audio and an Ogg fallback.

### Changed

- Expanded Planning’s page scanner to recognise more server-rendered pages and React routes, skip generated bundles, and reuse scan results for unchanged source.
- Updated the Planning map to show page thumbnails and preserve node positions. The Data tab brings the database diagram and project files together.
- Linked Development threads and timers to ticket status. Moving a ticket to **In Progress** opens its thread and starts the timer. **QA** pauses the timer, and a reviewer can return the ticket to **In Progress** or mark it **Complete**. Overdue tickets are flagged.
- Improved workflow recovery so a blocked worker checks available project context and retries once before escalating. Runs stay open when the configured fallback model takes over.
- Expanded the Development sidebar with projects, boards, workflows, active work, and read controls. Planning links directly to the associated ticket.
- Updated job progress in place in Telegram and added a status line to the Remote app.
- Switched the Remote Computer view to WebRTC screen streaming by default. The redesigned layout gives the desktop feed more room and hides the keyboard controls until needed.
- Updated Remote’s slide-to-cancel control to align with the held voice button. Added Boards and Incoming counts and made the voice button follow the open thread’s agent.
- Updated the read-aloud player to stay open, handle longer sentences, and read clipboard contents or selected text on request.
- Blocked project tools from reading credential files and added credential redaction to tool and chat output.
- Updated vision requests to use the configured model and report missing image support. Web search results include titles and source links.

### Fixed

- Fixed Jira links that used the wrong project or board name and boards that failed to refresh after ticket edits within the same column.
- Synced approval decisions across Incoming and Telegram and prevented duplicate ticket launches. Declined and resolved Initiative suggestions stay dismissed.
- Fixed the desktop expiry check so regular Incoming proposals remain available to launch or combine. Expired Initiative actions still require fresh approval.
- Queued Telegram messages and button presses during short desktop disconnects and prevented repeated button presses from running the same action twice.
- Improved Remote reconnection so screen controls stay visible and replies stay linked to the original request. Spoken replies play only on the page that requested them.
- Prevented superseded read-aloud replies from replaying and fixed Hayley animation playback in Safari.
- Fixed background model calls that ignored saved provider settings. Setup prompts appear when no working option is configured.

## [2.9.5] - 2026-11-07

### Installation and voice

- Packaged the portable Apple Silicon app as a DMG and added optional speech model downloads after installation.
- Added local speech engine and voice selection during setup, alongside cloud provider setup.
- Added update checks and installation from Settings for Git installations.
- Fixed custom voice personality lookup and kept the configured voice when opening chat settings.
- Made push-to-talk interruptions more reliable and kept queued speech from building up behind newer work.

### Development

- Added standalone Pi CLI access in Development and made the sidebar easier to collapse.
- Kept retired workflow links out of new runs and avoided marking a step done when its result was unclear.
- Updated workflow reports to distinguish completed from stopped runs and display token counts reported by the coding tool.

## [2.9.4] - 2026-10-22

- Added live Development pipelines for taking project work from intake through planning, coding, checks, and review.
- Brought Incoming, Planning, Workflows, and Terminals into one Development workspace and improved how they hand work off.
- Added an Automations calendar and scheduling controls.
- Added tools for finding, selecting, and opening existing Development threads.
- Improved routing to Pi, Claude Code, Codex, and Cursor with manual and automatic tool selection.
- Expanded workflow run and learning record review.
- Added full message and thread views for connected inboxes.

## [2.9.3] - 2026-10-07

- Kept project work attached to its project, ticket, and Development thread through intake, startup, and coding-tool handoff.
- Applied the same stop and retry checks to connected tools to prevent an interrupted or repeated turn from making the same change twice.
- Preserved the original event and time zone when updating Google Calendar, keeping a record of the change.
- Improved dictation into the active app, media commands, and Oracle visibility during voice and desktop actions.
- Expanded design, accessibility, frontend, animation, and product-quality skills. Kept them available to Codex and Cursor through setup and recorded the skills and model used in Development.
- Licensed DecisionsAI under MIT. The hosted site and relay use separate service and privacy terms.

## [2.9.2] - 2026-10-02

- Added a product memory pack to new installs and enabled local project memory by default. The app can still start if optional memory tools need setup.
- Cleaned up starts, stops, and interruptions in continuous voice conversations with improved echo cancellation. Push-to-talk remained separate.
- Expanded Hayley animations for listening, dictation, recording, actions, thinking, file drops, snippets, and speech. Added transparent previews in the Skins editor.
- Listed new and changed files from coding-tool runs in Development, including files created during the run.
- Added a Telegram review step for WhatsApp requests before ticket creation. Replies drafted after QA wait for your approval.
- Recorded feedback on individual skills and let DecisionsAI propose a change for review.
- Required a Telegram-related request or an explicit instruction before uploading a desktop file to Telegram.
- Improved intake, relay reliability, workflow dispatch, and connected-service settings.

## [2.9.1] - 2026-09-21

- Added Fish Audio as a spoken-reply provider alongside ElevenLabs in Voice Setup and chat.
- Loaded available voices directly from the provider library and labelled licensed voice packs. Custom voices could still be created through the studio.
- Streamed Fish Audio replies so speech could start before the full recording was ready. Kept downloadable voice samples in Settings.
- Moved Fish Audio and ElevenLabs voice lookups to the background so Settings and chat stayed responsive.
- Fixed the personality editor for saved voices and let setup use voice IDs already available through the connected providers.

## [2.9.0] - 2026-09-11

- Created a project-based Development workspace with Planning, Incoming, Boards, Workflows, Terminals, Reports, and threads that keep their history.
- Kept a request’s project, ticket, files, and review evidence together as it moved between tools. Updated the tray and context menus to open the right workspace.
- Added more ways to select and route coding tools and models. Included Impeccable, ECC, and an expanded skill library.
- Added OpenAI Realtime speech-to-speech alongside separate speech recognition and synthesis. Updated ElevenLabs streaming and kept a compatibility option for playback.
- Improved echo handling, interruptions, and playback in continuous mode. Kept push-to-talk as a separate mode.
- Shared project context across Initiative, messaging, scheduled jobs, and workflows, and reduced unnecessary background and storage activity.
- Added Jira intake, improved Telegram delivery, and linked incoming WhatsApp requests to project work.
- Added Monk Mode to limit distractions and made it stop blocking when the app closes.
- Moved community support and updates from IRC to Discord.

## [2.8.5] - 2026-07-17

- Showed progress, elapsed time, useful activity, and the result together for long-running chat requests.
- Let a new message steer active work while keeping **Stop** as a separate action.
- Restored the current run and its activity after a page refresh or disconnect. Merged late updates in order and reported work that had finished, failed, or stalled.
- Made activity summaries easier to read, hid repeated or sensitive details, and improved progress controls on phones.
- Resumed from the last project, ticket, and notes after a long gap. Kept project decisions and mistakes available when work changed hands between tools.
- Limited Initiative to relevant suggestions. Used light, temporary context about the active app for suggestions and kept deeper screen inspection on demand.
- Added a default Development workflow for coding tickets, with planning, execution, review, retries, and reporting.
- Reused existing workflows where they fit. Kept model and provider choices visible, with **Auto** or a pinned choice for each difficulty level.
- Kept Telegram messages, media, approvals, and run controls attached to the same work as on desktop.
- Made ticket progress visible from **Backlog** through **In Progress**, **QA**, and **Complete**. Added desktop and mobile checks for steering, reconnection, and run recovery.

## [2.8.0] - 2026-06-14

- Added an Automations calendar and job controls for editing, scheduling, manual runs, and run history. Included presets for daily planning, inbox checks, WhatsApp intake, and reports.
- Added live time tracking with board export and ran scheduled jobs in the background while chat remained usable.
- Added import, editing, and export for workflow step lists called Loops, with per-step tools and skills and support for steering a run while it waits on a coding tool.
- Routed tickets to the tool and model configured for their difficulty. Added the option to discuss a ticket in chat before starting a workflow.
- Added time limits for stuck steps and launched the next step when the current one was complete.
- Added setup for Codex, Cursor, Claude Code, and Pi, plus support for finding and resuming existing coding sessions from chat.
- Combined model choices for chat, coding, vision, images, desktop control, workflows, and boards on one page.
- Improved screen-aware clicking, typing, waiting, and voice replies after tool use. Routed replies to Telegram or the Remote app.
- Made Snippets, Agent, and Dictate easier to reach in Remote. Linked WhatsApp numbers to ticket boards and simplified ticket links.
- Added an IRC page for community chat inside DecisionsAI.

## [2.7.17] - 2026-06-05

- Added an Automations page to create, edit, schedule, and run saved jobs and review their history.
- Added project and session reporting from Cursor and Codex, including chats started outside a workflow.
- Opened a live agent thread when sending a ticket and kept it linked to the correct project and conversation.
- Kept browser screenshots, console output, and network evidence with the workflow, automation, project, or coding session that started the run.
- Improved setup and repair for Codex, Cursor, and Claude Code. Added ECC skills and reduced duplicate skill entries.
- Routed desktop and Telegram replies through the same rules, reducing idle notices and making provider errors easier to understand.
- Held incoming Telegram messages until the agent was ready, deferred rate-limited replies, and removed duplicate automation reports.
- Improved board loading, ticket controls, and the switch between Messages and Boards. Hid internal workflows from the regular workflow list.
- Separated conversation history from longer-lived preferences and cleaned up orphaned coding sessions.

## [2.7.16] - 2026-05-30

- Showed the coding tool, recent events, checks, retries, approvals, and next action in active workflow runs.
- Kept a record of the work sent to Codex, Cursor, or VS Code and the progress, blockers, evidence, and result that came back.
- Included project and workflow details in coding handoffs. Kept work waiting for a result and added a way for the editor to report completion.
- Saved what a failed step expected, what it observed, and what to change so a retry could use that evidence.
- Added workflow rules based on recurring feedback and attached relevant skills and rules to tickets before handoff.
- Avoided turning the same WhatsApp messages into tickets twice, and explained when there were no new messages to process.
- Made Telegram reconnects quieter. Improved saving of existing service keys and cloud model settings.
- Added regression coverage for handoffs, learning, approvals, validation, retries, and reconnects.

## [2.7.15] - 2026-05-13

- Restored the dedicated Snippets page, including optional shortcuts and pasting at the cursor from Remote.
- Added the first DecisionsAI worker plugin for Codex. It provides project, ticket, workflow, and Initiative context and a route for reporting progress back.
- Improved Remote dictation, agent requests, screenshots, and reconnects. Added access to Skills and Workflows.
- Improved how ElevenLabs and other voice providers handle punctuation, long replies, and sentence breaks. Dictation can use the previous reply when you say “type that out.”
- Improved the project CLI setup and selection for Pi, Cursor, Claude Code, and Codex.
- Tightened how Initiative scans for work, asks for approval, and hands tickets to workflows. Added clearer results and feedback when a step finishes.
- Improved Telegram and WhatsApp relay connections, storage, media cleanup, and WebSocket authentication.

## [2.7.14] - 2026-05-10

- Grouped related tool calls in Chat and kept late activity with the reply it belonged to. Removed duplicate status text and empty reply bubbles.
- Recorded workflow starts, waits, resumes, cancellations, and step results in the original chat.
- Improved ticket creation from chat and attached recommended skills across local, Trello, and Jira boards.
- Limited repository-local ticket files to development mode and kept project and workflow context with generated tickets.
- Added a computer-use step for workflows. It observes the screen, performs an action, checks the result, and stops when it reaches a limit.
- Added explicit clipboard writing and improved how generated or dictated text is typed into apps.
- Made shortcut changes take effect immediately. On macOS, the defaults are `Option + Command` to talk and `Control + Command` to dictate.
- Fixed hold-to-dictate so it types what you say. Synced shortcut settings with how the Oracle handles pressed and released keys.
- Expanded tests for workflow activity, ticket creation, shortcuts, dictation, clipboard tools, and desktop control.

## [2.7.13] - 2026-05-05

- Improved workflow continuation and resuming so longer runs were less likely to repeat a step or stall.
- Added stricter confirmations before destructive file actions.
- Improved Initiative status and recovery, WhatsApp media paths, and tool selection.
- Fixed an Oracle state that could get stuck on Thinking after another press of push-to-talk during a reply.

## [2.7.12] - 2026-05-03

- Added live browser updates for app events. Improved desktop helper compatibility checks and reconnects.
- Improved workflow resuming, step safety, and context limits. Moved export, duplicate, download, and delete controls into the workflow’s right-click menu.
- Strengthened file confirmations, Initiative status checks, WhatsApp media resolution, and model-to-tool routing.
- Improved voice playback timing and fixed issues in Boards, Chat, and Settings.
- Added tests for live events, workflow behaviour, file safety, and media paths.

## [2.7.11] - 2026-04-27

- Fixed duplicate workflow steps and waiting steps that failed to continue. Added project details to active run summaries.
- Split Agent Context into individually editable entries.
- Added drag-to-reorder for workflow steps, clearer run and wait states, and a list of which boards use the workflow.
- Preferred the board-triggered run if a schedule tried to start the same workflow at the same time.
- Asked for a name when saving an action recording. Added configurable shortcuts for recording, opening app pages, and cycling Oracle skins.
- Improved quitting after confirmation and smoothed text-to-speech playback when events happen close together.
- Added support for linking Cursor and VS Code workflow runs to existing tickets and reporting their status.

## [2.7.10] - 2026-04-26

- Put run, reset, and delete in the workflow header and removed the old Draft, Active, and Paused controls.
- Combined shared workflow instructions and variables under **Agent Context**.
- Moved Schedule to the end of the tab row and grouped export, download, and duplicate with the selected workflow.
- Moved **Add Steps from AI** below the step list and made idle and cancelled steps easier to read.
- Added a reset control for individual step results.
- Added single-board and all-board check-in scopes and clarified the result when no check-in ran.
- Aligned the main navigation with the page content.

## [2.7.9] - 2026-04-22

- Improved loading of WhatsApp photos, voice notes, and documents in Boards.
- Requested the correct relay item if an attachment was not already on the desktop.
- Kept consecutive media messages separate so each kept its own thumbnail.
- Improved photo and video sizing. Showed attachments as links when there was no preview.
- Cleaned up unreferenced relay media and split the WhatsApp message interface into smaller modules.

## [2.7.8] - 2026-04-17

- Turned a WhatsApp conversation into a Backlog ticket in one click and marked the messages included.
- Added terminal startup from chat using saved project commands, including shell aliases.
- Added live coding-tool activity and Pi model switching in the CLI tab.
- Added spoken Pi completion summaries and delivery to the originating Telegram chat.
- Kept Projects and Boards linked both ways. Included attachment links when copying a ticket.
- Updated the project details view and included tool calls and failures in the terminal overview.

## [2.7.7] - 2026-04-16

- Changed the default chat and coding choices to cloud models for that release.
- Added the Pi coding agent to Chat and included it in setup.
- Added terminal output to the assistant’s context for diagnosing build and test failures.
- Added six Step Runner presets for common work, including file operations, app launching, HTTP checks, Python tasks, and browser automation.

## [2.7.6] - 2026-04-14

- Expanded the desktop helper with screen analysis, Python execution, dragging, scrolling, and waiting for elements.
- Reworked workflow execution to handle background tools, continuation, and timeouts more reliably.
- Added intent-based tool selection with safety checks for smaller models.
- Grouped chat, coding, vision, images, desktop control, workflow, and board model choices in Settings.
- Added Coqui voice cloning and fixed silent replies and incorrect voice selection.
- Added scheduled Initiative checks with four modes. Added an option to start DecisionsAI when you log in.
- Removed remaining legacy Step Runner paths after moving execution to Workflows.

## [2.7.0] - 2026-04-09

- Combined Step Runner and Workflows. Existing sessions moved across on startup.
- Added a new chat setup screen for choosing a provider, model, voice, and Oracle skin. Loaded choices in the background.
- Added live skin previews, looping and forward-and-back animations, and a resize setting for the Oracle.
- Added a guided KiloCode setup for free cloud models.
- Added Remote dictation, agent input, window switching, and more keyboard commands.
- Shortened prompts for local Ollama models and showed models that support tool use.
- Added voice commands for opening app pages and specific settings.
- Improved speech recognition and fast-action routing. Bundled website styling locally for offline use and applied workflow schema updates on startup.

## [2.6.9] - 2026-03-31

- Added Google Gemini and Gemma model selection and made API key, quota, and rate-limit errors visible in chat.
- Sent project tickets to the configured coding tool, kept a live record of its activity, and sent completed work through QA.
- Linked boards to projects and added scheduled check-ins, lane routing, and support for local, Trello, and Jira boards.
- Added board archiving and restoration, and bulk ticket creation from a voice request.
- Matched Telegram replies to text or voice input and remembered your text-only preference.
- Sent actual tool results back to Telegram and cleared old screenshot flags between replies.
- Improved Windows shortcuts, uninstall, startup behaviour, and single-instance handling.
- Fixed restarting and exiting from background tasks. Added **Restart** to the Oracle menu.
- Standardised voice provider names and stopped sentence splitting inside decimal or version numbers.

## [2.6.8] - 2026-03-27

- Explicitly blocked the compromised LiteLLM versions 1.82.7 and 1.82.8 in the installer, including cached installs.
- Required Python 3.12 at installation to match supported native packages.
- Fixed conflicting Windows speech-engine libraries that stopped Kokoro from loading.
- Pinned compatible dependencies for Windows and improved how installation retries handle the package cache.

## [2.6.7] - 2026-03-27

- Improved the Windows installer with Git setup, build tools, long-path support, and a command you could run from any folder.
- Removed Qwen3-TTS because of voice reply delays. Kept Kokoro and ElevenLabs as voice choices.
- Used the configured chat voice for Telegram replies, forwarded the welcome message, and kept connected Macs awake for Telegram.
- Added a disconnect button for Google and checkmarks for connected services.
- Fixed mouse-centre commands, blank push-to-talk transcripts, and an idle timeout that stopped the agent.
- Supported bulk ticket creation by voice, consolidated configuration, and showed the version at startup.

## [2.6.6] - 2026-03-25

- Added a Skins gallery with live previews, round Oracle designs, and transparent avatars.
- Added separate skin animations for listening, thinking, working, and attention states.
- Added regular loops and forward-and-back playback for video and GIF animations.
- Added background removal for avatar videos, configurable glow effects, and animated Oracle backgrounds.
- Added support for static or animated skins with configurable desktop menu names.
- Added a file format for installing custom skins and automatically moved existing Oracle settings into the new system.
- Fixed push-to-talk getting stuck after a drag, glow effects persisting after release, and animation flicker.

## [2.6.0] - 2026-03-23

- Reorganised the codebase and removed unused code.
- Added saved actions as Step Runner steps and improved run controls and pass/fail routing.
- Added a Playwright tool that can open a browser, capture screenshots, and report console errors and failed requests.
- Added a phone-friendly Telegram remote for viewing displays, dragging the pointer, and moving files between devices.
- Made Chats, Actions, Step Runner, and Snippets available from the remote interface. Added token checks and rate limits.
- Fixed startup issues when loading a persona, improved custom voice settings, and reduced repeated database work.

## [2.5.0] - 2026-03-21

- Added a local REST API with interactive documentation for creating chats, sending messages, starting saved actions, and running Step Runner from scripts.
- Switched chat models and voices without restarting the agent. Kept conversation history when switching chats.
- Updated the default local chat, coding, and vision models and the Kokoro voice for new installs.
- Used the vision model selected in Settings without silently substituting another.
- Fixed first launch, push-to-talk after chat switching, silent replies after tool use, visible tool-call text, audio crashes, and speaker volume recovery.

## [2.4.0] - 2026-03-20

- Added a custom-voice setup wizard for recording or uploading reference audio. Custom voices are managed in Settings or Chat and supported in conversations, previews, and Telegram.
- Supported local Kokoro voice cloning and ElevenLabs cloning.
- Rebuilt screen understanding so the agent could read errors, find and click controls, identify the active app, navigate menus, or fill in a form.
- Combined text recognition, image matching, and vision models for screen tasks. Smoothed pointer movement to targets.
- Improved echo cancellation and interruption handling in hands-free mode. Fixed pronunciation of common contractions.

## [2.3.1] - 2026-03-18

- Added custom voices through ElevenLabs and Qwen3-TTS, with automatic reference transcription and support in previews and live replies.
- Loaded provider and voice choices from one registry so the app and Settings showed the same options.
- Added batch and PowerShell launchers for Windows with automated setup.
- Improved Qwen3-TTS on Apple Silicon, kept its model files in the local models folder, and changed voices without reloading the model.
- Updated the active Settings icon, removed Replicate from the provider list, and adjusted voice dependencies for Python compatibility.

## [2.3.0] - 2026-03-18

- Added running, completed, and failed states to Step Runner, with controls to cancel a run or skip a stuck step.
- Gave the agent the current step and goal, timed out stuck steps, and caught up on missed runs at startup.
- Added Qwen3-TTS as a local voice option.
- Improved chat switching and push-to-talk timing. Showed the real reply from a one-step run and stopped treating failed runs as completed.
- Asked you to bring an off-screen item into view if the agent could not find it.

## [2.2.0] - 2026-02-08

- Moved Settings, Actions, Snippets, and Projects into tabs in the browser.
- Reorganised tools and shared utilities.
- Began testing browser automation with Playwright.
- Added unified access to models from multiple providers through OpenRouter.

## [2.1.9] - 2026-01-29

- Enabled screenshots and image analysis for vision-capable models from Anthropic, OpenRouter, Groq, KiloCode, and Ollama.
- Compressed images before sending them to vision models to reduce upload size.

## [2.1.8] - 2026-01-26

- Updated voice, model, tool, and database dependencies.
- Made PyTorch optional for actions to improve compatibility on macOS.
- Fixed an import path and database migrations, and improved errors for optional dependencies.

## [2.1.7] - 2026-01-19

- Added voice commands for opening projects in Cursor or VS Code, with fuzzy matching for transcribed project names.
- Detected duplicate app instances and prevented them competing for resources.
- Improved the project layout, context items, and file associations.
- Improved board drag-and-drop, status changes, and audio device switching with fallback.
- Restored Python 3.10 compatibility for that release, updated Kokoro requirements, and fixed a project-selection error when tool inputs were empty.

## [2.1.6] - 2026-01-13

- Moved hands-free AssemblyAI transcription to its v3 streaming API.
- Added OpenAI Realtime recognition for hands-free mode with a batch option for push-to-talk.
- Reloaded the agent when changing a speech or language model and showed the active recognition model in transcription output.

## [2.1.5] - 2026-01-03

- Compressed Telegram screenshots and vision images to reduce transfer size.
- Added double-click, clipboard shortcuts, navigation keys, and a command for sending typed instructions to the agent.
- Reduced routine connection notices and kept brief reconnects from generating repeated Telegram notifications.
- Improved message queuing and idle WebSocket handling. Fixed shutdown errors and added a stop method for action playback.

## [2.1.4] - 2025-12-27

- Connected the Telegram bot for voice and text commands. Added a browser-based remote when you sent `remote` or `remote control`.
- Added confirmations and safety checks for file operations.
- Added direct insertion of dictated text and clipboard contents without a model call.
- Added FLAC and other audio conversions, Cursor ticket creation, and clearer command routing.

## [2.1.2] - 2025-12-21

- Connected Google Calendar, Docs, Drive, Sheets, and Gmail.
- Added tools for calendar events, documents, shared files, and Gmail search, drafts, replies, and sending.
- Routed Google requests to the connected account and showed the outcome of connection tests.
- Fixed Gmail drafts and inbox filtering, startup prompt formatting, and connection token handling.

## [2.1.1] - 2025-12-20

- Added tabs and a built-in changelog to the About window.
- Improved emoji support and text replacements, and fixed nested scrolling in the changelog.

## [2.1.0] - 2025-12-10

- Added OpenRouter access to models from multiple providers using one key.
- Added direct support for Anthropic Claude and improved image understanding across providers.
- Improved model selection in Chat and made provider connection errors clearer.

## [2.0.0] - 2025-11-25

- Redesigned the desktop interface with a dark theme and showed recording and playback status in the tray menu.
- Rebuilt saved actions and expanded tools for files, documents, transcription, images, snippets, and Cursor tickets.
- Improved streaming, memory use, and tool loading.

## [1.5.0] - 2025-10-28

- Added web search and tools for screenshot analysis, image understanding, and image generation.
- Added PDF page and document text extraction.
- Added tools to run Python, check system information, and type clipboard text.
- Improved error handling and fixed memory leaks in long sessions.

## [1.4.0] - 2025-09-20

- Added AssemblyAI streaming transcription with speaker identification and OpenAI Whisper as an alternative.
- Added ElevenLabs and OpenAI voices.
- Added in-session provider switching and chat persistence across restarts.

## [1.3.0] - 2025-08-15

- Added tools for files, documents, and audio transcription.
- Added clipboard editing and summaries, reusable snippets, and the ability to save conversation audio.
- Added controls for the Oracle globe and for starting or clearing chats.
- Kept clipboard tasks from freezing the interface and improved spoken feedback timing.

## [1.2.0] - 2025-07-22

- Added streaming chat replies, searchable history, model selection, copy, and audio playback.
- Added mouse movement and clicks, text cursor movement, editing commands, media controls, and special keys.

## [1.1.0] - 2025-06-25

- Switched primary speech recognition from Vosk to Whisper.cpp for faster, more accurate streaming.
- Added dictation for typing and transcription for saving speech to the clipboard. Improved detection of when you’re speaking.
- Added audio playback controls, saving text as audio, window and shortcut commands, and switching between push-to-talk and continuous mode.
- Fixed playback speed and duration calculations.

## [1.0.0] - 2025-05-15

- Rebuilt real-time voice around Pipecat to reduce memory use and response delays.
- Added hands-free conversation, push-to-talk, streaming replies, and interruptions.
- Supported Vosk recognition, Kokoro and ElevenLabs voices, and Ollama and OpenAI models.
- Added the Oracle globe, voice commands, desktop input, window and media controls, and basic action recording.

## [0.9.0] - 2025-04-20

- Added basic Vosk voice commands, spoken replies, window opening, clipboard operations, and action recording.
- Fixed crashes and problems with audio playback and speech recognition.

## [0.8.0] - 2025-03-25

- Added mouse commands, keyboard shortcuts, and basic file operations.
- Added Vosk model download and setup, and improved command recognition and errors.

## [0.7.0] - 2025-03-05

- Added a chat window with conversation history and responses from Ollama.
- Connected Vosk speech recognition and fixed memory leaks, freezes, and recognition crashes.

## [0.6.0] - 2025-02-15

- Added a settings window with saved preferences, model selection, and Vosk configuration.
- Fixed settings that failed to save and common configuration errors.

## [0.5.0] - 2025-02-01

- Added a desktop window for Vosk voice input and text output.
- Fixed startup crashes and unreliable recognition.

## [0.4.0] - 2025-01-20

- Added the first desktop window structure and an About window.
- Tested Vosk voice recognition and fixed issues with command-line mode.

## [0.3.0] - 2025-01-15

- Added basic Vosk recognition, command execution, and text output.
- Fixed crashes, command parsing, and voice integration issues.

## [0.2.0] - 2025-01-10

- Added the first tool and command structure and laid the groundwork for file operations.
- Set up the Vosk dependency and improved early stability.

## [0.1.0] - 2025-01-05

- Set up the project structure and added Vosk speech recognition to the early codebase.
