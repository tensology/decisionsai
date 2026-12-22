"""Event type identifiers for in-process pub/sub (EventBus).

These constants are the contract for SSE, audit hooks, and cross-module signals.
Handlers receive ``(event_type, data)`` where ``data`` is caller-defined payload.
"""

# Chat
CHAT_MESSAGE_RECEIVED = "chat.message.received"
CHAT_MESSAGE_SENT = "chat.message.sent"

# Initiative
INITIATIVE_ACTION_PROPOSED = "initiative.action.proposed"
INITIATIVE_ACTION_EXECUTED = "initiative.action.executed"
INITIATIVE_DRAFT_CREATED = "initiative.draft.created"
INITIATIVE_DRAFT_APPROVED = "initiative.draft.approved"
INITIATIVE_DRAFT_REJECTED = "initiative.draft.rejected"

# MCP
MCP_SERVER_CONNECTED = "mcp.server.connected"
MCP_SERVER_DISCONNECTED = "mcp.server.disconnected"
MCP_TOOL_CALLED = "mcp.tool.called"

# Workflows
ORCHESTRATION_EVENT = "orchestration.event"
WORKFLOW_STEP_STARTED = "workflow.step.started"
WORKFLOW_STEP_COMPLETED = "workflow.step.completed"

# Memory
MEMORY_DISTILLED = "memory.distilled"
MEMORY_FILE_CHANGED = "memory.file.changed"

# Proactive / scheduler
PROACTIVE_TASK_CREATED = "proactive.task.created"
PROACTIVE_TASK_EXECUTED = "proactive.task.executed"

# Integrations (platform-agnostic)
INTEGRATION_CONNECTED = "integration.connected"
INTEGRATION_DISCONNECTED = "integration.disconnected"

# Web UI control (select_thread tool -> sidebar selection in open tabs)
UI_THREAD_SELECT = "ui.thread.select"

# Phase 2 Reactive Push Topics (eliminating browser setInterval HTTP polling)
AUDIO_DEVICES_UPDATED = "audio.devices.updated"
AGENT_GROUPS_UPDATED = "chat.groups.updated"
CHAT_ROSTER_UPDATED = "chat.roster.updated"
TERMINALS_UPDATED = "development.terminals.updated"
DEVELOPMENT_SHELL_UPDATED = "development.shell.updated"
DOWNLOADS_UPDATED = "downloads.updated"
INITIATIVE_STATUS_UPDATED = "initiative.status.updated"

ALL_EVENT_TYPES: frozenset[str] = frozenset(
    {
        UI_THREAD_SELECT,
        AUDIO_DEVICES_UPDATED,
        AGENT_GROUPS_UPDATED,
        CHAT_ROSTER_UPDATED,
        TERMINALS_UPDATED,
        DEVELOPMENT_SHELL_UPDATED,
        DOWNLOADS_UPDATED,
        INITIATIVE_STATUS_UPDATED,
        CHAT_MESSAGE_RECEIVED,
        CHAT_MESSAGE_SENT,
        INITIATIVE_ACTION_PROPOSED,
        INITIATIVE_ACTION_EXECUTED,
        INITIATIVE_DRAFT_CREATED,
        INITIATIVE_DRAFT_APPROVED,
        INITIATIVE_DRAFT_REJECTED,
        MCP_SERVER_CONNECTED,
        MCP_SERVER_DISCONNECTED,
        MCP_TOOL_CALLED,
        ORCHESTRATION_EVENT,
        WORKFLOW_STEP_STARTED,
        WORKFLOW_STEP_COMPLETED,
        MEMORY_DISTILLED,
        MEMORY_FILE_CHANGED,
        PROACTIVE_TASK_CREATED,
        PROACTIVE_TASK_EXECUTED,
        INTEGRATION_CONNECTED,
        INTEGRATION_DISCONNECTED,
    }
)
