# Outcome brief

**Draft from source discovery.** These observations need product review before approval.

## Outcome

Operate and evolve **DecisionsAI** from the linked codebase at `/Users/paul/development/TENSOLOGY/DECISIONS/DecisionsAI`.

## Product surfaces observed

### Pages
- `/board/test` (Test page)
- `/board` (Root)
- `/settings` (Settings)
- `/agents` (Chat)
- `/diagram` (Diagram)
- `/actions` (Actions)
- `/snippets` (Snippets)
- `/skills` (Skills)
- `/development` (Studio)
- `/development/:development_path` (Studio)
- `/calendar` (Studio)
- `/workflows` (Studio)
- `/docs` (Docs)

## Domain models observed

- 78 model classes across: `core`, `db`, `reports`, `workflow`

### Key entities
- `Settings` (`core`): `id`, `last_chat_id`, `agent_current_chat_id`, `language`, `theme`, `show_splash_video`
- `AutoWorkflowStep` (`db`): `id`, `workflow_id`, `position`, `name`, `description`, `action_type`
- `KanbanTicket` (`db`): `id`, `lane_id`, `title`, `description`, `priority`, `complexity`
- `AutoWorkflow` (`db`): `id`, `name`, `description`, `status`, `workflow_type`, `chat_id`
- `WhatsAppMessage` (`core`): `id`, `message_id`, `jid`, `jid_phone`, `chat_type`, `sender_jid`
- `Automation` (`db`): `id`, `name`, `description`, `status`, `automation_type`, `preset_id`
- `Chat` (`core`): `id`, `parent_id`, `project_id`, `title`, `input`, `response`
- `TelegramGroupMessage` (`core`): `id`, `telegram_message_id`, `chat_id`, `chat_type`, `chat_title`, `chat_username`
- `OrchestratorUserMemory` (`db`): `id`, `memory_uid`, `content`, `normalized_content`, `content_hash`, `category`
- `Project` (`db`): `id`, `name`, `description`, `notes`, `folder_location`, `additional_trigger_words`
- `ProjectExecutionSession` (`db`): `id`, `ticket_id`, `project_id`, `workflow_id`, `run_id`, `step_id`
- `OrchestratorValidationRecord` (`db`): `id`, `workflow_id`, `run_id`, `step_id`, `step_result_id`, `ticket_id`

## UI surfaces inspected

- 10 route pages resolved to source with observed headings, controls or links

## Boundaries

- In scope: journeys and domain objects present in first-party routes and models
- Out of scope for this scan: inventing features, vendor dumps, and generated assets

## Project notes

https://github.com/user-attachments/assets/cba7775e-f61e-4625-aefd-76417e72ca33

<h1 align="center">DecisionsAI</h1>

<p align="center"><strong>A local-first agent for your computer, projects, and phone.</strong></p>

<p align="center">
  <img src="https://img.shields.io/badge/macOS-14.0%2B-black?style=flat-square&logo=apple" alt="macOS" />
  <img src="https://img.shields.io/badge/Windows-10%2B-black?style=flat-square&logo=windows" alt="Windows" />
  <img src="https://img.shields.io/badge/Linux-black?style=flat-square&logo=linux" alt="Linux" />
  <img src="https://img.shields.io/badge/Python-3.12-blue?style=flat-square&logo=python" alt="Python 3.12" />
  <a href="LICENSE.md"><img src="https://img.shields.io/badge/license-MIT-blue?style=flat-square" alt="MIT License" /></a>
</p>

<p align="center">
  <a href="https://decisions.tensology.com/"><strong>Website</strong></a> ·
  <a href="#install"><strong>Install</strong></a> ·
  <a href="#how-it-fits-together"><strong>Architecture</strong></a> ·
  <a href="CHANGELOG.md"><strong>Changelog</strong></a>
</p>

**Current source version: 2.9.8.** DecisionsAI now includes Antigravity-style live step checklists, parallel workstream fan-out, a thread diff viewer, and humanized date badges across Development and Agents. See the [changelog](CHANGELOG.md) for details.

## What it is

DecisionsAI is a free, open-source AI orchestration layer, development environment, and personal voice assistant that sits across your models, coding harnesses, and desktop. Instead of juggling separate chats and IDE windows, it gives you one unified workspace to work with Antigravity, Codex, Claude Code, Cursor, local Ollama models, and any cloud provider you connect.

The product is local-first. Speech recognition (Whisper/Vosk), voices (Kokoro), project context, memory, and models can all stay on your machine. Cloud models and services like Gmail, Google Workspace, [MailShot](https://github.com/tensology/mailshot), WhatsApp, and Telegram are optional and only receive data when you configure and use them.

Whether you want to dictate into any app, talk hands-free to a floating desktop Oracle, plan and build software with live chunked step checklists and diff reviews, or control your desktop and active coding runs from your phone, DecisionsAI keeps the whole workflow in one place.

![DecisionsAI Agents showing a sample conversation that sends a checkout fix to Development](assets/readme/chat.webp)

## Start with the Oracle

The Oracle is the

## Discovery coverage

- Source discovery covers supported React/Django routes, static FastAPI HTML handlers, and Django/SQLAlchemy models. Dynamic registration and other frameworks may be missing.
- Discovered implementation is reference material, not approved product requirements or proof of live behavior.
- The ERD reports any models or relationships omitted to fit the diagram size limit.
- Python routes: 61 discovery limitations. 15 Dynamic registration loop is not expanded: bin/start.py:118: Dynamic registration loop is not expanded; 3 HTTP path is dynamic or not an absolute literal: distr/gui/web/routes/dev_approvals.py:385: HTTP path is dynamic or not an absolute literal; 14 HTTP registration depends on a condition or successful try block: distr/gui/web/server.py:402: HTTP registration depends on a condition or successful try block; 25 HTTP registration has conditional app or router linkage: distr/gui/web/server.py:635: HTTP registration has conditional app or router linkage; 1 additional limitation categories omitted from this summary
- SQLAlchemy models: 35 discovery limitations. 1 field_limit: distr/core/db/__init__.py:93: Only 80 of 281 mapped scalar fields are returned.; 34 relationship_not_inferred: distr/core/db/__init__.py:480: relationship() properties do not establish additional database foreign keys.
