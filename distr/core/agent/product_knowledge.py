"""On-demand DecisionsAI Product Knowledge Bank (zero static system-prompt bloat).

Retrieved dynamically into `dynamic_suffix` ONLY when the user asks about DecisionsAI's
capabilities, UI sections, settings, Basejump Live, Development, audio/AEC, hotkeys,
messaging (Telegram/WhatsApp/Remote/Incoming Triage), LLMs/API endpoints, or MCPs/Skills.
Returns "" (0 tokens) on normal non-product turns so KV-cached static prompts stay lean.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Sequence


@dataclass(frozen=True)
class KnowledgeCard:
    topic_id: str
    title: str
    keywords: tuple[str, ...]
    phrases: tuple[str, ...]
    body: str


PRODUCT_KNOWLEDGE_CARDS: tuple[KnowledgeCard, ...] = (
    KnowledgeCard(
        topic_id="overview",
        title="Decisions AI Overview (What You Can Do Out of the Box)",
        keywords=("capabilities", "features", "decisions", "decisionsai", "overview", "components", "modules"),
        phrases=(
            "what can you do",
            "what do you do",
            "how do you work",
            "what is decisions",
            "help me get started",
            "show me around",
            "what features",
        ),
        body=(
            "Decisions AI is a local-first desktop AI workspace, voice assistant, and engineering orchestrator. "
            "Core areas: (1) The Oracle floating desktop assistant (voice, dictation, Push-to-Talk, Hands-Free, drag-and-drop files); "
            "(2) Basejump Live (continuous hands-free eyes-and-ears desktop control and visual screen guidance with no Push-to-Talk needed); "
            "(3) The Web UI (Agents chat, Snippets, Projects and Kanban boards, Development area, Calendar, Automations, Startup Terminals, Incoming Triage, Remote App, Activity Logs, Diagram Viewer, and Settings); "
            "(4) Messaging and remote control (Telegram, WhatsApp, Remote App); "
            "(5) Settings for LLM providers, API keys/endpoints, local model downloads, audio/AEC, hotkeys, MCP servers, and Skills."
        ),
    ),
    KnowledgeCard(
        topic_id="base_jump_live",
        title="Basejump Live (Continuous Voice + Screen Collaborator)",
        keywords=("basejump", "skydive", "captions", "annotations", "overlay"),
        phrases=(
            "base jump",
            "bass jump",
            "base jump live",
            "decisions live",
            "screen collaborator",
            "control my screen",
            "live desktop",
        ),
        body=(
            "Basejump Live is toggled from the Oracle menu (Basejump Live). Once it is on, you simply keep talking naturally: "
            "you do NOT need to press Push-to-Talk, hold a hotkey, or type anything. "
            "It watches your shared display(s) live, reads the macOS Accessibility tree plus local Apple Vision ANE OCR and vision grounding, "
            "executes verified desktop actions (clicking, scrolling, switching tabs, filling forms) with confirmation before destructive or irreversible steps, "
            "and draws live arrows, highlights, and compact structured bullet-point cards right beside whatever you are discussing on screen. "
            "Double-tap Escape at any time for an instant emergency stop. If you press your Dictation or main Agent Push-to-Talk hotkey while Basejump Live is running, "
            "Basejump Live automatically quick-pauses so you can dictate or speak to the main agent without mic conflicts, then resumes cleanly."
        ),
    ),
    KnowledgeCard(
        topic_id="oracle_and_hotkeys",
        title="The Oracle, Dictation & Hotkeys",
        keywords=("oracle", "hotkey", "hotkeys", "dictation", "dictate", "ptt", "handsfree", "avatar", "skin", "globe"),
        phrases=(
            "push to talk",
            "push-to-talk",
            "hands free",
            "hands-free",
            "hold to dictate",
            "ticket dictation",
            "drag and drop",
            "drop a file",
        ),
        body=(
            "The Oracle is the floating desktop assistant. You can interact via: "
            "Push-to-Talk (hold hotkey to speak to the main agent), Hold-to-Dictate (transcribes directly into your active app or context), "
            "Ticket Dictation (dictate straight into a project ticket), Hands-Free continuous listening, typed chat in the Web UI, or Telegram. "
            "Drag and drop files or folders onto the Oracle to attach them as immediate context with on-demand folder indexing. "
            "Right-click the Oracle to toggle Basejump Live, open Web UI pages, switch skins/avatars, or adjust voice state. "
            "All hotkeys are configurable in Settings."
        ),
    ),
    KnowledgeCard(
        topic_id="audio_and_aec",
        title="Audio Setup, Echo Cancellation (AEC), STT & TTS",
        keywords=("audio", "microphone", "mic", "aec", "echo", "vpio", "vad", "silero", "stt", "tts", "whisper", "parakeet", "voice", "barge"),
        phrases=(
            "echo cancellation",
            "acoustic echo",
            "audio setup",
            "speech to text",
            "text to speech",
            "mic setup",
            "barge in",
            "barge-in",
        ),
        body=(
            "Audio devices (input microphone and output speaker) are configured in Settings -> Audio. "
            "On macOS, Decisions AI uses native Voice Processing IO (VPIO) hardware Acoustic Echo Cancellation (AEC) so the microphone cancels out Decisions' own spoken TTS output, "
            "allowing natural barge-in without headphones and preventing self-triggering loops. "
            "Voice activity detection uses Silero VAD. Speech-to-Text (STT) supports local ONNX/Whisper models (such as Parakeet/Whisper) or cloud providers in Settings -> LLMs -> Speech to Text. "
            "Text-to-Speech (TTS) supports streaming clause-level synthesis and can be toggled for Basejump Live under Settings -> Basejump Live. "
            "Diagnostics: run transcription_doctor for STT/audio checks or Basejump doctor (--json) for macOS Accessibility and Screen Recording permission verification."
        ),
    ),
    KnowledgeCard(
        topic_id="web_ui_navigation",
        title="Decisions AI Web UI & Sections",
        keywords=("webui", "dashboard", "snippets", "snippet", "calendar", "terminals", "terminal", "logs", "mermaid", "diagram", "docs"),
        phrases=(
            "web ui",
            "agents section",
            "snippets section",
            "activity log",
            "diagram viewer",
            "open page",
            "what pages",
            "sections in the app",
        ),
        body=(
            "The Decisions AI Web UI runs locally at http://127.0.0.1:8765 (with REST API docs at /docs/). Main sections: "
            "Agents (conversational chat threads), Snippets (reusable saved prompts and text blocks), Projects & Kanban Board, "
            "Development (durable coding threads, workflows, and terminals), Calendar (schedule and events), Automations/Actions (scheduled recurring jobs), "
            "Incoming Triage (triaging inbound email/messages/proposals), Remote App (mobile/remote control), Activity Logs, Diagram/Mermaid Viewer, and Settings/Preferences. "
            "You can ask the agent to open any page directly (for example: open snippets, open development, open settings, open kanban)."
        ),
    ),
    KnowledgeCard(
        topic_id="development_area",
        title="Development Area, Kanban Boards, Workflows & Terminals",
        keywords=("development", "kanban", "ticket", "tickets", "workflow", "workflows", "loop", "terminals", "harness", "board", "codex", "cursor"),
        phrases=(
            "development area",
            "development section",
            "development thread",
            "startup terminal",
            "loop view",
            "project board",
        ),
        body=(
            "The Development area is Decisions AI's durable engineering workspace for software projects. "
            "It combines Kanban ticket boards (Backlog, In Progress, QA, Complete; moving a ticket to In Progress starts its work timer and QA/Complete stops it), "
            "durable Development threads attached to local git repositories and coding harnesses (controlled via development_control), "
            "repeatable multi-step Workflows with Loop view and checkpoint approvals, project Startup Terminals (list, read, start, stop, restart via terminal_overview), "
            "and IDE thread bridges (ide_thread) for inspecting or continuing Cursor and Codex IDE threads."
        ),
    ),
    KnowledgeCard(
        topic_id="automations_and_triage",
        title="Automations, Calendar & Incoming Triage",
        keywords=("automation", "automations", "schedule", "scheduled", "cron", "triage", "incoming", "calendar", "nudge", "initiative"),
        phrases=(
            "incoming triage",
            "scheduled action",
            "recurring task",
            "automate",
        ),
        body=(
            "Automations let you run recurring or one-shot scheduled tasks (managed via scheduled_action) with completion summaries delivered to your active surface. "
            "Incoming Triage collects inbound messages, emails, and proposed work items so you can approve, dismiss, or convert them into Kanban tickets on the right project board. "
            "Calendar connects your schedule so the agent can check events, plan blocks, and coordinate reminders."
        ),
    ),
    KnowledgeCard(
        topic_id="messaging_and_remote",
        title="Telegram, WhatsApp & Remote App",
        keywords=("telegram", "whatsapp", "remote", "mobile", "phone", "bot", "messaging"),
        phrases=(
            "connect telegram",
            "connect whatsapp",
            "remote app",
            "talk to you in telegram",
            "voice note",
            "voice notes",
        ),
        body=(
            "Decisions AI supports remote messaging and control via Telegram, WhatsApp, and the Remote App: "
            "Telegram connects through a bot token in Settings -> Integrations/Telegram so you can send text or voice notes (automatically transcribed into your chat history), trigger actions, and receive project/automation updates. "
            "WhatsApp connects through the WhatsApp bridge for inbound triage and outbound drafts. "
            "The Remote App lets you interact with Decisions AI, monitor runs, and dispatch project work from another device."
        ),
    ),
    KnowledgeCard(
        topic_id="settings_llms_advanced",
        title="Settings, LLM Providers, API Keys, Endpoints & Advanced Downloads",
        keywords=("settings", "preferences", "provider", "providers", "api", "endpoint", "endpoints", "ollama", "openrouter", "openai", "anthropic", "gemini", "groq", "advanced", "download", "downloads", "model", "models"),
        phrases=(
            "api key",
            "api keys",
            "api endpoint",
            "connect llm",
            "advanced section",
            "download models",
            "local models",
            "provider setup",
        ),
        body=(
            "In Settings -> LLMs & Providers, you can configure API keys and custom OpenAI-compatible endpoints for OpenAI, Anthropic, Gemini, OpenRouter, Groq, Nvidia, or local Ollama/MLX servers. "
            "You can assign separate models per role: conversational chat, vision, Speech-to-Text, Text-to-Speech, step-runner, and validator. "
            "The Advanced section handles local model downloads, capability packs, performance/runtime toggles, and diagnostic tools. "
            "Never paste secrets into chat output; guide the user to enter keys safely in Settings."
        ),
    ),
    KnowledgeCard(
        topic_id="mcp_and_skills",
        title="Connecting MCP Servers, Skills & Shared Memory",
        keywords=("mcp", "mcps", "skill", "skills", "plugin", "plugins", "mempalace", "memory", "tool", "tools"),
        phrases=(
            "connect mcp",
            "install mcp",
            "add mcp",
            "install skill",
            "build tool",
            "core memory",
            "knowledge bank",
        ),
        body=(
            "Decisions AI can extend its capabilities with external MCP servers (install_mcp_server, queued for user approval; never expose env secrets in replies), "
            "reusable Skills (find_skill, install_skill, push_skill), and on-the-fly deterministic tools (build_tool). "
            "Durable decisions, user preferences, and project facts are stored in local shared memory (MemPalace) so context persists across chats and coding agents."
        ),
    ),
)

_PRODUCT_INTENT_RE = re.compile(
    r"(?i)\b("
    r"what\s+can\s+you\s+do|what\s+do\s+you\s+do|how\s+do\s+you\s+work|what\s+is\s+decisions|"
    r"base\s*jump|bass\s*jump|skydive|decisions\s+live|"
    r"oracle|web\s*ui|snippet|snippets|development\s+area|development\s+section|"
    r"incoming\s+triage|remote\s+app|startup\s+terminal|kanban|"
    r"echo\s+cancellation|\baec\b|\bvpio\b|audio\s+setup|hotkey|hotkeys|dictat(?:e|ion)|push[\s-]to[\s-]talk|hands[\s-]free|"
    r"connect\s+telegram|connect\s+whatsapp|telegram|whatsapp|"
    r"connect\s+mcp|\bmcps?\b|api\s+key|api\s+endpoint|settings|preferences|advanced\s+section|"
    r"how\s+do\s+i\s+(?:use|set\s*up|configure|connect|enable|download|open)"
    r")\b"
)


def retrieve_product_knowledge(
    user_text: str,
    *,
    max_topics: int = 3,
    cards: Sequence[KnowledgeCard] = PRODUCT_KNOWLEDGE_CARDS,
) -> str:
    """Return a compact, targeted product-knowledge block ONLY when the user asks about DecisionsAI.

    Returns ``""`` (0 tokens) on ordinary non-product turns so there is zero system-prompt bloat.
    """
    raw = (user_text or "").strip()
    if not raw or not _PRODUCT_INTENT_RE.search(raw):
        return ""

    low = raw.lower()
    words = set(re.findall(r"[a-z0-9]+", low))
    scored: list[tuple[float, KnowledgeCard]] = []

    for card in cards:
        score = 0.0
        for ph in card.phrases:
            if ph in low:
                score += 4.0
        for kw in card.keywords:
            if kw in words:
                score += 1.5
        if score > 0.0:
            scored.append((score, card))

    if not scored:
        # Broad "what can you do" / general product question fallback -> overview + base_jump_live
        selected = [c for c in cards if c.topic_id in ("overview", "base_jump_live")][:max_topics]
    else:
        scored.sort(key=lambda pair: pair[0], reverse=True)
        selected = [c for _s, c in scored[: max(1, int(max_topics))]]

    if not selected:
        return ""

    lines = [
        "DECISIONS AI PRODUCT KNOWLEDGE (auto-retrieved for this question; answer accurately in plain, natural language):"
    ]
    for card in selected:
        lines.append(f"- {card.title}: {card.body}")
    return "\n".join(lines)
