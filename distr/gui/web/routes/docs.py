"""
API Documentation routes
"""

from fastapi import APIRouter
from fastapi.responses import JSONResponse
import logging

logger = logging.getLogger(__name__)


def create_routes(base_path: str = "") -> APIRouter:
    del base_path
    router = APIRouter()

    @router.get("/endpoints")
    async def get_api_endpoints():
        """Return the full API endpoint catalogue for the docs UI."""
        base = "http://127.0.0.1:8765"
        endpoints = [
            # ── Agents ──────────────────────────────────────────────
            {
                "section": "Agents",
                "endpoints": [
                    {
                        "method": "GET",
                        "path": "/api/agents",
                        "summary": "List agents",
                        "description": "Returns all root-level agents, ordered by sidebar rank and recent activity. Also returns last_chat_id and agent_current_chat_id.",
                        "curl": f"curl -s {base}/api/agents",
                        "body": None,
                        "response_example": '{"chats": [{"id": 1, "title": "Oracle", "provider": "Ollama", "model_name": "ornith:9b"}], "last_chat_id": 1, "agent_current_chat_id": 1}',
                    },
                    {
                        "method": "GET",
                        "path": "/api/agents/current",
                        "summary": "Current active agent",
                        "description": "Returns the agent the active Oracle is currently using. Switch it with POST /api/agents/{chat_id}/load.",
                        "curl": f"curl -s {base}/api/agents/current",
                        "body": None,
                        "response_example": '{"chat_id": 1, "chat": {"id": 1, "title": "Oracle"}}',
                    },
                    {
                        "method": "GET",
                        "path": "/api/agents/setup",
                        "summary": "Get default agent setup",
                        "description": "Returns the default agent model and voice configuration from settings.",
                        "curl": f"curl -s {base}/api/agents/setup",
                        "body": None,
                        "response_example": '{"provider": "Ollama", "model_name": "ornith:9b", "voice_provider": "Kokoro", "voice_model": "Heart"}',
                    },
                    {
                        "method": "GET",
                        "path": "/api/agents/{chat_id}",
                        "summary": "Get agent with history",
                        "description": "Returns an agent including its message history, provider, model, and voice settings.",
                        "curl": f"curl -s {base}/api/agents/1",
                        "body": None,
                        "params": [{"name": "chat_id", "type": "int", "required": True, "description": "Agent ID"}],
                        "response_example": '{"id": 1, "title": "Oracle", "messages": [{"role": "user", "content": "Hello"}, {"role": "assistant", "content": "Hi!"}], "provider": "Ollama", "model_name": "ornith:9b"}',
                    },
                    {
                        "method": "POST",
                        "path": "/api/agents",
                        "summary": "Create an agent",
                        "description": "Creates an agent. Optionally specify provider, model, voice, title, and a starting_question to send immediately.",
                        "curl": f"""curl -s -X POST {base}/api/agents \\
  -H 'Content-Type: application/json' \\
  -d '{{"provider": "ollama", "model_name": "ornith:9b", "title": "Research Agent", "starting_question": "Hello!"}}'""",
                        "body": {
                            "title": {"type": "string", "required": False, "description": "Agent title"},
                            "provider": {"type": "string", "required": False, "description": "LLM provider: ollama, openai, anthropic, groq, openrouter, kilocode, gemini, nvidia"},
                            "model_name": {"type": "string", "required": False, "description": "Model name (e.g. ornith:9b, gpt-4o)"},
                            "voice_provider": {"type": "string", "required": False, "description": "TTS provider: kokoro, openai, elevenlabs, f5tts"},
                            "voice_model": {"type": "string", "required": False, "description": "Voice model (e.g. af_heart, alloy)"},
                            "starting_question": {"type": "string", "required": False, "description": "First message to send to the agent"},
                            "speak": {"type": "boolean", "required": False, "description": "Whether the agent should speak the reply (default: true)"},
                        },
                        "response_example": '{"id": 5, "title": "Research Agent", "provider": "Ollama", "model_name": "ornith:9b", "message": "Conversation created successfully"}',
                    },
                    {
                        "method": "PATCH",
                        "path": "/api/agents/{chat_id}",
                        "summary": "Update an agent",
                        "description": "Update an agent's title, provider, model, or voice settings. Only provided fields are changed.",
                        "curl": f"""curl -s -X PATCH {base}/api/agents/1 \\
  -H 'Content-Type: application/json' \\
  -d '{{"title": "Renamed Agent"}}'""",
                        "body": {
                            "title": {"type": "string", "required": False, "description": "New title"},
                            "provider": {"type": "string", "required": False, "description": "New LLM provider"},
                            "model_name": {"type": "string", "required": False, "description": "New model name"},
                            "voice_provider": {"type": "string", "required": False, "description": "New voice provider"},
                            "voice_model": {"type": "string", "required": False, "description": "New voice model"},
                        },
                        "params": [{"name": "chat_id", "type": "int", "required": True, "description": "Agent ID"}],
                        "response_example": '{"id": 1, "title": "Renamed Agent", "message": "Conversation updated"}',
                    },
                    {
                        "method": "DELETE",
                        "path": "/api/agents/{chat_id}",
                        "summary": "Delete an agent",
                        "description": "Permanently deletes an agent and its child messages. Requires ?confirm={chat_id}. The primary agent cannot be deleted.",
                        "curl": f"curl -s -X DELETE '{base}/api/agents/5?confirm=5'",
                        "params": [
                            {"name": "chat_id", "type": "int", "required": True, "description": "Agent ID"},
                            {"name": "confirm", "type": "int", "required": True, "description": "Must match chat_id to confirm deletion"},
                        ],
                        "body": None,
                        "response_example": '{"message": "Conversation deleted successfully"}',
                    },
                    {
                        "method": "POST",
                        "path": "/api/agents/{chat_id}/load",
                        "summary": "Load an agent",
                        "description": "Makes this the active agent and applies its model and voice.",
                        "curl": f"curl -s -X POST {base}/api/agents/1/load",
                        "params": [{"name": "chat_id", "type": "int", "required": True, "description": "Agent ID"}],
                        "body": None,
                        "response_example": '{"loaded": true}',
                    },
                    {
                        "method": "POST",
                        "path": "/api/agents/{chat_id}/send",
                        "summary": "Send message to an agent",
                        "description": "Sends a text message to the agent. Pass ?wait=true&timeout=N (max 300 s) to wait for the reply and receive turn_status.assistant_text, or omit wait and poll GET /api/agents/{chat_id}/turns?after_row_id=N.",
                        "curl": f"""curl -s -X POST '{base}/api/agents/1/send?wait=true&timeout=120' \\
  -H 'Content-Type: application/json' \\
  -d '{{"message": "What time is it?", "speak": false}}'""",
                        "body": {
                            "message": {"type": "string", "required": True, "description": "Message text"},
                            "speak": {"type": "boolean", "required": False, "description": "Whether the agent should speak the reply via TTS (default: true)"},
                            "provider": {"type": "string", "required": False, "description": "Override LLM provider for this message"},
                            "model_name": {"type": "string", "required": False, "description": "Override model for this message"},
                        },
                        "params": [
                            {"name": "chat_id", "type": "int", "required": True, "description": "Agent ID"},
                            {"name": "wait", "type": "bool", "required": False, "description": "Wait for the turn to complete (default: false)"},
                            {"name": "timeout", "type": "int", "required": False, "description": "Max wait seconds when wait=true (cap 300)"},
                        ],
                        "response_example": '{"sent": true, "turn_id": 1700, "turn_status": {"status": "completed", "assistant_text": "It is 3:45 PM."}}',
                    },
                    {
                        "method": "GET",
                        "path": "/api/agents/{chat_id}/turns",
                        "summary": "List agent turns",
                        "description": "Returns turn summaries (status, assistant_text, timestamps). Use after_row_id to filter to newer turns.",
                        "curl": f"curl -s '{base}/api/agents/1/turns?after_row_id=1699'",
                        "params": [
                            {"name": "chat_id", "type": "int", "required": True, "description": "Agent ID"},
                            {"name": "after_row_id", "type": "int", "required": False, "description": "Only return turns with id greater than this value"},
                        ],
                        "body": None,
                        "response_example": '{"chat_id": 1, "turns": [{"turn_id": 1700, "status": "completed", "assistant_text": "Hi!"}]}',
                    },
                    {
                        "method": "GET",
                        "path": "/api/agents/{chat_id}/turns/{turn_id}",
                        "summary": "Get one turn",
                        "description": "Returns status (pending, running, completed, failed, cancelled), assistant_text, error, and timestamps. Supports ?wait=true&timeout=N long-polling.",
                        "curl": f"curl -s '{base}/api/agents/1/turns/1700?wait=true&timeout=60'",
                        "params": [
                            {"name": "chat_id", "type": "int", "required": True, "description": "Agent ID"},
                            {"name": "turn_id", "type": "int", "required": True, "description": "Turn ID"},
                        ],
                        "body": None,
                        "response_example": '{"turn_id": 1700, "status": "completed", "assistant_text": "Hi!", "done": true}',
                    },
                    {
                        "method": "GET",
                        "path": "/api/agents/{chat_id}/messages",
                        "summary": "List history rows",
                        "description": "Returns every message row (input and response) for an agent in transcript order.",
                        "curl": f"curl -s {base}/api/agents/1/messages",
                        "params": [{"name": "chat_id", "type": "int", "required": True, "description": "Agent ID"}],
                        "body": None,
                        "response_example": '{"chat_id": 1, "messages": [{"message_id": 1700, "input": "Hello", "response": "Hi!"}]}',
                    },
                    {
                        "method": "GET",
                        "path": "/api/agents/{chat_id}/messages/{message_id}",
                        "summary": "Get one history row",
                        "description": "Returns one message row from an agent's history.",
                        "curl": f"curl -s {base}/api/agents/1/messages/1700",
                        "params": [
                            {"name": "chat_id", "type": "int", "required": True, "description": "Agent ID"},
                            {"name": "message_id", "type": "int", "required": True, "description": "Message row ID"},
                        ],
                        "body": None,
                        "response_example": '{"message_id": 1700, "input": "Hello", "response": "Hi!"}',
                    },
                    {
                        "method": "PATCH",
                        "path": "/api/agents/{chat_id}/messages/{message_id}",
                        "summary": "Edit a history row",
                        "description": "Edits input, response, or is_hidden on a history row. Returns 409 while that turn is running. Reloads Oracle history when active.",
                        "curl": f"""curl -s -X PATCH {base}/api/agents/1/messages/1700 \\
  -H "X-DecisionsAI-Internal-Token: $TOKEN" \\
  -H 'Content-Type: application/json' \\
  -d '{{"response": "Edited"}}'""",
                        "params": [
                            {"name": "chat_id", "type": "int", "required": True, "description": "Agent ID"},
                            {"name": "message_id", "type": "int", "required": True, "description": "Message row ID"},
                        ],
                        "body": {
                            "input": {"type": "string", "required": False, "description": "Updated user input"},
                            "response": {"type": "string", "required": False, "description": "Updated assistant response"},
                            "is_hidden": {"type": "bool", "required": False, "description": "Hide row from transcript"},
                        },
                        "response_example": '{"message_id": 1700, "oracle_reloaded": true}',
                    },
                    {
                        "method": "DELETE",
                        "path": "/api/agents/{chat_id}/messages/{message_id}",
                        "summary": "Delete a history row",
                        "description": "Deletes a single history row. The root row cannot be deleted (use DELETE /api/agents/{chat_id}).",
                        "curl": f'curl -s -X DELETE {base}/api/agents/1/messages/1700 -H "X-DecisionsAI-Internal-Token: $TOKEN"',
                        "params": [
                            {"name": "chat_id", "type": "int", "required": True, "description": "Agent ID"},
                            {"name": "message_id", "type": "int", "required": True, "description": "Message row ID"},
                        ],
                        "body": None,
                        "response_example": '{"deleted": 1}',
                    },
                    {
                        "method": "POST",
                        "path": "/api/agents/{chat_id}/messages/{message_id}/truncate-after",
                        "summary": "Delete everything after a row",
                        "description": "Deletes every message after message_id while keeping message_id itself. Requires ?confirm=true.",
                        "curl": f'curl -s -X POST "{base}/api/agents/1/messages/1700/truncate-after?confirm=true" -H "X-DecisionsAI-Internal-Token: $TOKEN"',
                        "params": [
                            {"name": "chat_id", "type": "int", "required": True, "description": "Agent ID"},
                            {"name": "message_id", "type": "int", "required": True, "description": "Last message row ID to keep"},
                            {"name": "confirm", "type": "bool", "required": True, "description": "Must be true to execute truncation"},
                        ],
                        "body": None,
                        "response_example": '{"deleted": 3}',
                    },
                ],
            },
            # ── Development ────────────────────────────────────────
            {
                "section": "Development",
                "endpoints": [
                    {
                        "method": "GET",
                        "path": "/api/agents?surface=development",
                        "summary": "List Development threads",
                        "description": "Returns root Development threads scoped to project boards.",
                        "curl": f'curl -s "{base}/api/agents?surface=development"',
                        "body": None,
                        "response_example": '{"chats": [{"id": 3203, "title": "Audit payment flow"}]}',
                    },
                    {
                        "method": "POST",
                        "path": "/api/development/threads/{chat_id}/messages",
                        "summary": "Send message to a Development thread",
                        "description": "Routes a Development instruction to the thread's persistent harness. Pass ?wait=true&timeout=N (max 300 s) to wait for the reply.",
                        "curl": f"""curl -s -X POST '{base}/api/development/threads/3203/messages?wait=true' \\
  -H "X-DecisionsAI-Internal-Token: $TOKEN" \\
  -H 'Content-Type: application/json' \\
  -d '{{"message": "Fix the checkout validation bug"}}'""",
                        "params": [
                            {"name": "chat_id", "type": "int", "required": True, "description": "Development thread ID"},
                            {"name": "wait", "type": "bool", "required": False, "description": "Wait for the harness reply (default: false)"},
                            {"name": "timeout", "type": "int", "required": False, "description": "Max wait seconds when wait=true (cap 300)"},
                        ],
                        "body": {
                            "message": {"type": "string", "required": True, "description": "Instruction for the Development thread"},
                            "skill_ids": {"type": "list", "required": False, "description": "Optional list of skill IDs to attach"},
                        },
                        "response_example": '{"started": true, "turn_id": 1701, "turn_status": {"status": "running"}}',
                    },
                    {
                        "method": "GET",
                        "path": "/api/development/incoming/proposals",
                        "summary": "List incoming proposals",
                        "description": "Returns incoming work proposals reconciled across WhatsApp, Gmail, Mailshot, and connected project channels. Pass ?refresh=1 to resync.",
                        "curl": f"curl -s {base}/api/development/incoming/proposals",
                        "params": [
                            {"name": "limit", "type": "int", "required": False, "description": "Max proposals to return (default: 100)"},
                            {"name": "refresh", "type": "int", "required": False, "description": "Pass 1 to force channel resync"},
                        ],
                        "body": None,
                        "response_example": '{"proposals": [{"key": "prop_1", "title": "Fix mobile nav", "source": "whatsapp"}]}',
                    },
                    {
                        "method": "GET",
                        "path": "/api/development/automations",
                        "summary": "List automations",
                        "description": "Returns scheduled automations configured in Development and Calendar.",
                        "curl": f"curl -s {base}/api/development/automations",
                        "params": [{"name": "limit", "type": "int", "required": False, "description": "Max results (default: 50)"}],
                        "body": None,
                        "response_example": '{"scheduled_actions": [{"id": 12, "title": "Morning review", "enabled": true}]}',
                    },
                    {
                        "method": "POST",
                        "path": "/api/development/automations",
                        "summary": "Create an automation",
                        "description": "Creates a scheduled automation from a schedule and action specification.",
                        "curl": f"""curl -s -X POST {base}/api/development/automations \\
  -H 'Content-Type: application/json' \\
  -d '{{"title": "Morning review", "schedule": {{"preset": "weekdays", "time": "09:00"}}, "action": {{"instruction": "Review incoming proposals and board status"}}}}'""",
                        "body": {
                            "title": {"type": "string", "required": True, "description": "Automation name"},
                            "schedule": {"type": "object", "required": True, "description": "Schedule spec (preset, time, days, timezone)"},
                            "action": {"type": "object", "required": True, "description": "Instruction or action to run"},
                        },
                        "response_example": '{"success": true, "workflow_id": 12}',
                    },
                    {
                        "method": "PATCH",
                        "path": "/api/development/automations/{workflow_id}",
                        "summary": "Update an automation",
                        "description": "Updates schedule, instruction, or enabled state for an existing automation.",
                        "curl": f"""curl -s -X PATCH {base}/api/development/automations/12 \\
  -H 'Content-Type: application/json' \\
  -d '{{"enabled": false}}'""",
                        "params": [{"name": "workflow_id", "type": "int", "required": True, "description": "Automation ID"}],
                        "body": {
                            "title": {"type": "string", "required": False, "description": "Updated title"},
                            "enabled": {"type": "bool", "required": False, "description": "Enable or pause schedule"},
                            "schedule": {"type": "object", "required": False, "description": "Updated schedule spec"},
                            "action": {"type": "object", "required": False, "description": "Updated action spec"},
                        },
                        "response_example": '{"success": true}',
                    },
                    {
                        "method": "DELETE",
                        "path": "/api/development/automations/{workflow_id}",
                        "summary": "Delete an automation",
                        "description": "Deletes a scheduled automation.",
                        "curl": f"curl -s -X DELETE {base}/api/development/automations/12",
                        "params": [{"name": "workflow_id", "type": "int", "required": True, "description": "Automation ID"}],
                        "body": None,
                        "response_example": '{"success": true}',
                    },
                ],
            },
            # ── Actions ────────────────────────────────────────────
            {
                "section": "Actions",
                "endpoints": [
                    {
                        "method": "GET",
                        "path": "/api/actions",
                        "summary": "List all actions",
                        "description": "Returns all saved actions and instruction shortcuts. The response is a plain array, not a wrapped object.",
                        "curl": f"curl -s {base}/api/actions",
                        "body": None,
                        "response_example": '[{"id": 1, "title": "Type this out", "description": "Types the previous assistant message", "additional_trigger_words": ["type that out"], "is_instruction": true, "instruction_text": "Type the previous assistant response exactly."}]',
                    },
                    {
                        "method": "GET",
                        "path": "/api/actions/{action_id}",
                        "summary": "Get action details",
                        "description": "Returns a specific saved action or instruction shortcut.",
                        "curl": f"curl -s {base}/api/actions/1",
                        "params": [{"name": "action_id", "type": "int", "required": True, "description": "Action ID"}],
                        "body": None,
                        "response_example": '{"id": 1, "title": "Type this out", "description": "Types the previous assistant message", "additional_trigger_words": ["type that out"], "is_instruction": true, "instruction_text": "Type the previous assistant response exactly.", "recording_filename": null}',
                    },
                    {
                        "method": "POST",
                        "path": "/api/actions",
                        "summary": "Create an action",
                        "description": "Creates a new saved action or instruction shortcut. Use instruction_text for commands interpreted by the agent instead of literal dictated text.",
                        "curl": f"""curl -s -X POST {base}/api/actions \\
  -H 'Content-Type: application/json' \\
  -d '{{"title": "Type this out", "description": "Types the previous assistant message", "additional_trigger_words": ["type that out"], "is_instruction": true, "instruction_text": "Type the previous assistant response exactly."}}'""",
                        "body": {
                            "title": {"type": "string", "required": True, "description": "Action title"},
                            "description": {"type": "string", "required": False, "description": "Short action description"},
                            "additional_trigger_words": {"type": "array", "required": False, "description": "Extra voice phrases that can trigger this action"},
                            "is_instruction": {"type": "boolean", "required": False, "description": "Whether this action is an agent instruction shortcut"},
                            "instruction_text": {"type": "string", "required": False, "description": "Instruction sent to the agent when this shortcut is used"},
                        },
                        "response_example": '{"id": 3, "title": "Type this out", "description": "Types the previous assistant message", "additional_trigger_words": ["type that out"], "is_instruction": true, "instruction_text": "Type the previous assistant response exactly.", "recording_filename": null}',
                    },
                    {
                        "method": "PUT",
                        "path": "/api/actions/{action_id}",
                        "summary": "Update an action",
                        "description": "Updates a saved action or instruction shortcut. Only provided fields are changed.",
                        "curl": f"""curl -s -X PUT {base}/api/actions/1 \\
  -H 'Content-Type: application/json' \\
  -d '{{"title": "Renamed Action"}}'""",
                        "params": [{"name": "action_id", "type": "int", "required": True, "description": "Action ID"}],
                        "body": {
                            "title": {"type": "string", "required": False, "description": "New title"},
                            "description": {"type": "string", "required": False, "description": "New description"},
                            "additional_trigger_words": {"type": "array", "required": False, "description": "Replacement trigger phrase list"},
                            "is_instruction": {"type": "boolean", "required": False, "description": "Whether this action is an agent instruction shortcut"},
                            "instruction_text": {"type": "string", "required": False, "description": "New instruction text"},
                        },
                        "response_example": '{"id": 1, "title": "Renamed Action", "description": "Types the previous assistant message", "additional_trigger_words": ["type that out"], "is_instruction": true, "instruction_text": "Type the previous assistant response exactly.", "recording_filename": null}',
                    },
                    {
                        "method": "DELETE",
                        "path": "/api/actions/{action_id}",
                        "summary": "Delete an action",
                        "description": "Permanently deletes an action.",
                        "curl": f"curl -s -X DELETE {base}/api/actions/1",
                        "params": [{"name": "action_id", "type": "int", "required": True, "description": "Action ID"}],
                        "body": None,
                        "response_example": '{"success": true}',
                    },
                    {
                        "method": "POST",
                        "path": "/api/actions/{action_id}/play",
                        "summary": "Play (run) an action",
                        "description": "Executes a recorded action (replays its clicks and keystrokes).",
                        "curl": f"curl -s -X POST {base}/api/actions/1/play",
                        "params": [{"name": "action_id", "type": "int", "required": True, "description": "Action ID"}],
                        "body": None,
                        "response_example": '{"success": true}',
                    },
                    {
                        "method": "POST",
                        "path": "/api/actions/start-recording",
                        "summary": "Start recording an action",
                        "description": "Begins recording user input (mouse clicks, keystrokes) as a new action. Call stop-recording to finish.",
                        "curl": f"curl -s -X POST {base}/api/actions/start-recording",
                        "body": None,
                        "response_example": '{"success": true}',
                    },
                    {
                        "method": "POST",
                        "path": "/api/actions/stop-recording",
                        "summary": "Stop recording an action",
                        "description": "Stops the current recording session. Returns an error if no recording is in progress.",
                        "curl": f"curl -s -X POST {base}/api/actions/stop-recording",
                        "body": None,
                        "response_example": '{"success": true}',
                    },
                ],
            },
            # ── Snippets ───────────────────────────────────────────
            {
                "section": "Snippets",
                "endpoints": [
                    {
                        "method": "GET",
                        "path": "/api/snippets",
                        "summary": "List all snippets",
                        "description": "Returns snippets used by the main web UI and remote app. A snippet is pasteable text with an optional hotkey.",
                        "curl": f"curl -s {base}/api/snippets",
                        "body": None,
                        "response_example": '[{"id": 1, "text": "Thanks, I will come back to you shortly.", "remote_hotkey": "ctrl+shift+1"}]',
                    },
                    {
                        "method": "POST",
                        "path": "/api/snippets",
                        "summary": "Create a snippet",
                        "description": "Creates a snippet with pasteable text. The number shown in the UI is generated from list order.",
                        "curl": f"""curl -s -X POST {base}/api/snippets \\
  -H 'Content-Type: application/json' \\
  -d '{{"text": "Thanks, I will come back to you shortly.", "remote_hotkey": "ctrl+shift+1"}}'""",
                        "body": {
                            "text": {"type": "string", "required": False, "description": "Snippet text to paste"},
                            "remote_hotkey": {"type": "string", "required": False, "description": "Optional keyboard shortcut used by the main web UI"},
                        },
                        "response_example": '{"id": 1, "text": "Thanks, I will come back to you shortly.", "remote_hotkey": "ctrl+shift+1"}',
                    },
                    {
                        "method": "PUT",
                        "path": "/api/snippets/{snippet_id}",
                        "summary": "Update a snippet",
                        "description": "Updates snippet text and the optional main-web hotkey.",
                        "curl": f"""curl -s -X PUT {base}/api/snippets/1 \\
  -H 'Content-Type: application/json' \\
  -d '{{"text": "Updated snippet text", "remote_hotkey": ""}}'""",
                        "params": [{"name": "snippet_id", "type": "int", "required": True, "description": "Snippet ID"}],
                        "body": {
                            "text": {"type": "string", "required": False, "description": "Snippet text to paste"},
                            "remote_hotkey": {"type": "string", "required": False, "description": "Optional keyboard shortcut used by the main web UI"},
                        },
                        "response_example": '{"id": 1, "text": "Updated snippet text", "remote_hotkey": ""}',
                    },
                    {
                        "method": "DELETE",
                        "path": "/api/snippets/{snippet_id}",
                        "summary": "Delete a snippet",
                        "description": "Permanently deletes a snippet.",
                        "curl": f"curl -s -X DELETE {base}/api/snippets/1",
                        "params": [{"name": "snippet_id", "type": "int", "required": True, "description": "Snippet ID"}],
                        "body": None,
                        "response_example": '{"success": true}',
                    },
                ],
            },
            # ── Projects ───────────────────────────────────────────
            {
                "section": "Projects",
                "endpoints": [
                    {
                        "method": "GET",
                        "path": "/api/projects",
                        "summary": "List all projects",
                        "description": "Returns all projects with their metadata.",
                        "curl": f"curl -s {base}/api/projects",
                        "body": None,
                        "response_example": '{"projects": [{"id": 1, "name": "My App", "path": "/Users/me/projects/myapp"}]}',
                    },
                    {
                        "method": "GET",
                        "path": "/api/projects/{project_id}",
                        "summary": "Get project details",
                        "description": "Returns a specific project with all its context items and files.",
                        "curl": f"curl -s {base}/api/projects/1",
                        "params": [{"name": "project_id", "type": "int", "required": True, "description": "Project ID"}],
                        "body": None,
                        "response_example": '{"id": 1, "name": "My App", "files": [...], "context_items": [...]}',
                    },
                    {
                        "method": "POST",
                        "path": "/api/projects",
                        "summary": "Create a project",
                        "description": "Creates a new project.",
                        "curl": f"""curl -s -X POST {base}/api/projects \\
  -H 'Content-Type: application/json' \\
  -d '{{"name": "New Project", "path": "/path/to/project"}}'""",
                        "body": {
                            "name": {"type": "string", "required": True, "description": "Project name"},
                            "path": {"type": "string", "required": False, "description": "Project folder path"},
                        },
                        "response_example": '{"id": 2, "name": "New Project", "message": "Project created"}',
                    },
                    {
                        "method": "PUT",
                        "path": "/api/projects/{project_id}",
                        "summary": "Update a project",
                        "description": "Update a project's name or settings.",
                        "curl": f"""curl -s -X PUT {base}/api/projects/1 \\
  -H 'Content-Type: application/json' \\
  -d '{{"name": "Renamed Project"}}'""",
                        "params": [{"name": "project_id", "type": "int", "required": True, "description": "Project ID"}],
                        "body": {
                            "name": {"type": "string", "required": False, "description": "New name"},
                        },
                        "response_example": '{"id": 1, "name": "Renamed Project", "message": "Project updated"}',
                    },
                    {
                        "method": "DELETE",
                        "path": "/api/projects/{project_id}",
                        "summary": "Delete a project",
                        "description": "Permanently deletes a project and its associated data.",
                        "curl": f"curl -s -X DELETE {base}/api/projects/1",
                        "params": [{"name": "project_id", "type": "int", "required": True, "description": "Project ID"}],
                        "body": None,
                        "response_example": '{"message": "Project deleted"}',
                    },
                    {
                        "method": "POST",
                        "path": "/api/projects/{project_id}/use",
                        "summary": "Activate a project",
                        "description": "Sets this project as the active project. The agent uses its context for RAG queries.",
                        "curl": f"curl -s -X POST {base}/api/projects/1/use",
                        "params": [{"name": "project_id", "type": "int", "required": True, "description": "Project ID"}],
                        "body": None,
                        "response_example": '{"message": "Project activated"}',
                    },
                ],
            },
            # ── Ticket Boards ──────────────────────────────────────
            {
                "section": "Ticket Boards",
                "endpoints": [
                    {
                        "method": "GET",
                        "path": "/api/tickets/boards",
                        "summary": "List all boards",
                        "description": "Returns local DecisionsAI boards alongside connected Jira and Trello board metadata.",
                        "curl": f"curl -s {base}/api/tickets/boards",
                        "body": None,
                        "response_example": '[{"id": 1, "name": "DecisionsAI", "description": "..."}]',
                    },
                    {
                        "method": "POST",
                        "path": "/api/tickets/boards",
                        "summary": "Create a board",
                        "description": "Creates a new local Ticket board with the canonical delivery lanes (Backlog, In Progress, QA, Complete).",
                        "curl": f"""curl -s -X POST {base}/api/tickets/boards \\
  -H 'Content-Type: application/json' \\
  -d '{{"name": "Sprint Board", "description": "Current sprint"}}'""",
                        "body": {
                            "name": {"type": "string", "required": True, "description": "Board name"},
                            "description": {"type": "string", "required": False, "description": "Board description"},
                        },
                        "response_example": '{"id": 2, "name": "Sprint Board"}',
                    },
                    {
                        "method": "GET",
                        "path": "/api/tickets/boards/{board_id}",
                        "summary": "Get board with lanes and tickets",
                        "description": "Returns a board with all its lanes (Backlog, In Progress, QA, Complete) and tickets.",
                        "curl": f"curl -s {base}/api/tickets/boards/1",
                        "params": [{"name": "board_id", "type": "int", "required": True, "description": "Board ID"}],
                        "body": None,
                        "response_example": '{"id": 1, "name": "DecisionsAI", "lanes": [{"id": 1, "name": "Backlog", "tickets": [...]}]}',
                    },
                    {
                        "method": "PUT",
                        "path": "/api/tickets/boards/{board_id}",
                        "summary": "Update a board",
                        "description": "Update board name, description, default project, or agent settings.",
                        "curl": f"""curl -s -X PUT {base}/api/tickets/boards/1 \\
  -H 'Content-Type: application/json' \\
  -d '{{"name": "Updated Board"}}'""",
                        "params": [{"name": "board_id", "type": "int", "required": True, "description": "Board ID"}],
                        "body": {
                            "name": {"type": "string", "required": False, "description": "Board name"},
                            "description": {"type": "string", "required": False, "description": "Description"},
                            "default_project_id": {"type": "int", "required": False, "description": "Default project ID"},
                        },
                        "response_example": '{"success": true}',
                    },
                    {
                        "method": "DELETE",
                        "path": "/api/tickets/boards/{board_id}",
                        "summary": "Delete a board",
                        "description": "Permanently deletes a board and all its tickets.",
                        "curl": f"curl -s -X DELETE {base}/api/tickets/boards/1",
                        "params": [{"name": "board_id", "type": "int", "required": True, "description": "Board ID"}],
                        "body": None,
                        "response_example": '{"success": true}',
                    },
                    {
                        "method": "POST",
                        "path": "/api/tickets/tickets",
                        "summary": "Create a ticket",
                        "description": "Creates a new ticket in a lane.",
                        "curl": f"""curl -s -X POST {base}/api/tickets/tickets \\
  -H 'Content-Type: application/json' \\
  -d '{{"lane_id": 1, "title": "Fix login bug", "description": "Users cannot log in", "priority": "high"}}'""",
                        "body": {
                            "lane_id": {"type": "int", "required": True, "description": "Lane ID"},
                            "title": {"type": "string", "required": True, "description": "Ticket title"},
                            "description": {"type": "string", "required": False, "description": "Ticket description"},
                            "priority": {"type": "string", "required": False, "description": "low, medium, high, critical"},
                        },
                        "response_example": '{"id": 5, "title": "Fix login bug", "lane_id": 1}',
                    },
                    {
                        "method": "GET",
                        "path": "/api/tickets/tickets/{ticket_id}",
                        "summary": "Get ticket details",
                        "description": "Returns ticket with files, links, and todos.",
                        "curl": f"curl -s {base}/api/tickets/tickets/1",
                        "params": [{"name": "ticket_id", "type": "int", "required": True, "description": "Ticket ID"}],
                        "body": None,
                        "response_example": '{"id": 1, "title": "Fix login bug", "files": [], "links": [], "todos": []}',
                    },
                    {
                        "method": "PUT",
                        "path": "/api/tickets/tickets/{ticket_id}",
                        "summary": "Update a ticket",
                        "description": "Update ticket title, description, priority, lane, or linked project.",
                        "curl": f"""curl -s -X PUT {base}/api/tickets/tickets/1 \\
  -H 'Content-Type: application/json' \\
  -d '{{"title": "Updated title", "priority": "critical"}}'""",
                        "params": [{"name": "ticket_id", "type": "int", "required": True, "description": "Ticket ID"}],
                        "body": {
                            "title": {"type": "string", "required": False, "description": "Title"},
                            "description": {"type": "string", "required": False, "description": "Description"},
                            "priority": {"type": "string", "required": False, "description": "Priority"},
                            "lane_id": {"type": "int", "required": False, "description": "Move to lane"},
                            "linked_project_id": {"type": "int", "required": False, "description": "Link to project"},
                        },
                        "response_example": '{"success": true}',
                    },
                    {
                        "method": "PUT",
                        "path": "/api/tickets/tickets/{ticket_id}/move",
                        "summary": "Move ticket to lane",
                        "description": "Move a ticket to a different lane and optionally set position.",
                        "curl": f"""curl -s -X PUT {base}/api/tickets/tickets/1/move \\
  -H 'Content-Type: application/json' \\
  -d '{{"lane_id": 2, "position": 0}}'""",
                        "params": [{"name": "ticket_id", "type": "int", "required": True, "description": "Ticket ID"}],
                        "body": {
                            "lane_id": {"type": "int", "required": True, "description": "Target lane ID"},
                            "position": {"type": "int", "required": False, "description": "Position in lane"},
                        },
                        "response_example": '{"success": true}',
                    },
                    {
                        "method": "DELETE",
                        "path": "/api/tickets/tickets/{ticket_id}",
                        "summary": "Delete a ticket",
                        "description": "Permanently deletes a ticket.",
                        "curl": f"curl -s -X DELETE {base}/api/tickets/tickets/1",
                        "params": [{"name": "ticket_id", "type": "int", "required": True, "description": "Ticket ID"}],
                        "body": None,
                        "response_example": '{"success": true}',
                    },
                    {
                        "method": "POST",
                        "path": "/api/tickets/tickets/{ticket_id}/files",
                        "summary": "Upload file to ticket",
                        "description": "Attach a file to a ticket (multipart form upload).",
                        "curl": f'curl -s -X POST {base}/api/tickets/tickets/1/files -F "file=@screenshot.png"',
                        "params": [{"name": "ticket_id", "type": "int", "required": True, "description": "Ticket ID"}],
                        "body": None,
                        "response_example": '{"id": 1, "filename": "screenshot.png"}',
                    },
                    {
                        "method": "DELETE",
                        "path": "/api/tickets/tickets/{ticket_id}/files/{file_id}",
                        "summary": "Delete ticket file",
                        "description": "Remove an attached file from a ticket.",
                        "curl": f"curl -s -X DELETE {base}/api/tickets/tickets/1/files/1",
                        "params": [
                            {"name": "ticket_id", "type": "int", "required": True, "description": "Ticket ID"},
                            {"name": "file_id", "type": "int", "required": True, "description": "File ID"},
                        ],
                        "body": None,
                        "response_example": '{"success": true}',
                    },
                    {
                        "method": "POST",
                        "path": "/api/tickets/tickets/{ticket_id}/links",
                        "summary": "Add link to ticket",
                        "description": "Add a URL link to a ticket.",
                        "curl": f"""curl -s -X POST {base}/api/tickets/tickets/1/links \\
  -H 'Content-Type: application/json' \\
  -d '{{"title": "GitHub Issue", "url": "https://github.com/org/repo/issues/42"}}'""",
                        "params": [{"name": "ticket_id", "type": "int", "required": True, "description": "Ticket ID"}],
                        "body": {
                            "title": {"type": "string", "required": True, "description": "Link title"},
                            "url": {"type": "string", "required": True, "description": "URL"},
                        },
                        "response_example": '{"id": 1, "title": "GitHub Issue", "url": "..."}',
                    },
                    {
                        "method": "DELETE",
                        "path": "/api/tickets/tickets/{ticket_id}/links/{link_id}",
                        "summary": "Delete ticket link",
                        "description": "Remove a link from a ticket.",
                        "curl": f"curl -s -X DELETE {base}/api/tickets/tickets/1/links/1",
                        "params": [
                            {"name": "ticket_id", "type": "int", "required": True, "description": "Ticket ID"},
                            {"name": "link_id", "type": "int", "required": True, "description": "Link ID"},
                        ],
                        "body": None,
                        "response_example": '{"success": true}',
                    },
                    {
                        "method": "POST",
                        "path": "/api/tickets/tickets/{ticket_id}/todos",
                        "summary": "Add todo to ticket",
                        "description": "Add a checklist item to a ticket.",
                        "curl": f"""curl -s -X POST {base}/api/tickets/tickets/1/todos \\
  -H 'Content-Type: application/json' \\
  -d '{{"text": "Write unit tests"}}'""",
                        "params": [{"name": "ticket_id", "type": "int", "required": True, "description": "Ticket ID"}],
                        "body": {
                            "text": {"type": "string", "required": True, "description": "Todo text"},
                        },
                        "response_example": '{"id": 1, "text": "Write unit tests", "done": false}',
                    },
                    {
                        "method": "PUT",
                        "path": "/api/tickets/tickets/{ticket_id}/todos/{todo_id}",
                        "summary": "Update todo",
                        "description": "Update a todo's text or toggle its done state.",
                        "curl": f"""curl -s -X PUT {base}/api/tickets/tickets/1/todos/1 \\
  -H 'Content-Type: application/json' \\
  -d '{{"done": true}}'""",
                        "params": [
                            {"name": "ticket_id", "type": "int", "required": True, "description": "Ticket ID"},
                            {"name": "todo_id", "type": "int", "required": True, "description": "Todo ID"},
                        ],
                        "body": {
                            "text": {"type": "string", "required": False, "description": "New text"},
                            "done": {"type": "bool", "required": False, "description": "Toggle done state"},
                        },
                        "response_example": '{"success": true}',
                    },
                    {
                        "method": "DELETE",
                        "path": "/api/tickets/tickets/{ticket_id}/todos/{todo_id}",
                        "summary": "Delete todo",
                        "description": "Remove a checklist item from a ticket.",
                        "curl": f"curl -s -X DELETE {base}/api/tickets/tickets/1/todos/1",
                        "params": [
                            {"name": "ticket_id", "type": "int", "required": True, "description": "Ticket ID"},
                            {"name": "todo_id", "type": "int", "required": True, "description": "Todo ID"},
                        ],
                        "body": None,
                        "response_example": '{"success": true}',
                    },
                    {
                        "method": "POST",
                        "path": "/api/tickets/tickets/{ticket_id}/send-to-project",
                        "summary": "Send ticket to project",
                        "description": "Export ticket as a markdown file to the linked project's .tickets folder.",
                        "curl": f"curl -s -X POST {base}/api/tickets/tickets/1/send-to-project",
                        "params": [{"name": "ticket_id", "type": "int", "required": True, "description": "Ticket ID"}],
                        "body": None,
                        "response_example": '{"success": true, "path": "/path/to/.tickets/fix-login-bug.md"}',
                    },
                ],
            },
            # ── Models & LLMs ──────────────────────────────────
            {
                "section": "Models & LLMs",
                "endpoints": [
                    {"method": "GET", "path": "/api/models", "summary": "Get default LLM model", "description": "Returns the default conversational LLM provider and model from settings.", "curl": f"curl -s {base}/api/models", "body": None, "response_example": '{"provider": "Ollama", "model": "ornith:9b"}'},
                    {"method": "GET", "path": "/api/llms", "summary": "Get LLM settings", "description": "Returns the current LLM provider, model, and related configuration.", "curl": f"curl -s {base}/api/llms", "body": None, "response_example": '{"provider": "Ollama", "model_name": "ornith:9b", "ollama_url": "http://localhost:11434/"}'},
                    {"method": "POST", "path": "/api/llms", "summary": "Save LLM settings", "description": "Update the default LLM provider and model. Triggers agent reload.", "curl": f"curl -s -X POST {base}/api/llms -H 'Content-Type: application/json' -d '{{\"provider\": \"Ollama\", \"model_name\": \"ornith:9b\"}}'", "body": {"provider": {"type": "string", "required": True, "description": "LLM provider: Ollama, OpenAI, Anthropic, Groq, OpenRouter, KiloCode, Google Gemini"}, "model_name": {"type": "string", "required": True, "description": "Model name (e.g. ornith:9b, gpt-4o)"}}, "response_example": '{"success": true, "message": "LLM settings saved"}'},
                    {"method": "GET", "path": "/api/llms/models", "summary": "List available models for a provider", "description": "Returns models available for the given provider. For Ollama, queries the local server.", "curl": f'curl -s "{base}/api/llms/models?provider=Ollama"', "params": [{"name": "provider", "type": "string", "required": True, "description": "Provider name"}], "body": None, "response_example": '{"models": [{"name": "ornith:9b", "size": "6 GB"}]}'},
                    {"method": "GET", "path": "/api/llms/available-providers", "summary": "List enabled LLM providers", "description": "Returns providers that have valid API keys configured or are locally available (Ollama).", "curl": f"curl -s {base}/api/llms/available-providers", "body": None, "response_example": '{"providers": ["Ollama", "OpenAI", "Groq"]}'},
                    {"method": "GET", "path": "/api/llms/recommendations", "summary": "Get model recommendations", "description": "Returns AI-curated model recommendations based on system RAM and available providers.", "curl": f"curl -s {base}/api/llms/recommendations", "body": None, "response_example": '{"recommendations": [{"provider": "Ollama", "model": "ornith:9b", "tier": "free"}]}'},
                    {"method": "POST", "path": "/api/ollama/pull", "summary": "Pull an Ollama model", "description": "Downloads a model from the Ollama library. Returns immediately; poll Ollama API for progress.", "curl": f"curl -s -X POST {base}/api/ollama/pull -H 'Content-Type: application/json' -d '{{\"model\": \"ornith:9b\"}}'", "body": {"model": {"type": "string", "required": True, "description": "Model name to pull"}}, "response_example": '{"success": true, "message": "Pull started for ornith:9b"}'},
                    {"method": "GET", "path": "/api/ollama/library", "summary": "Browse Ollama model library", "description": "Returns the cached Ollama model library with sizes and descriptions.", "curl": f"curl -s {base}/api/ollama/library", "body": None, "response_example": '{"models": [{"name": "qwen3", "tags": ["8b", "1.7b"]}]}'},
                ],
            },
            # ── Voices & TTS ───────────────────────────────────
            {
                "section": "Voices & TTS",
                "endpoints": [
                    {"method": "GET", "path": "/api/tts/providers", "summary": "List all TTS providers with voices", "description": "Returns all enabled TTS providers with their full voice lists. Single source of truth for voice dropdowns.", "curl": f"curl -s {base}/api/tts/providers", "body": None, "response_example": '[{"id": "kokoro", "name": "Kokoro (Offline)", "voices": [{"id": "af_heart", "name": "Heart"}], "supports_custom_voices": true}]'},
                    {"method": "GET", "path": "/api/voices/kokoro", "summary": "List Kokoro voices", "description": "Returns all Kokoro voices including custom cloned voices.", "curl": f"curl -s {base}/api/voices/kokoro", "body": None, "response_example": '[{"id": "af_heart", "name": "Heart"}]'},
                    {"method": "GET", "path": "/api/voices/elevenlabs", "summary": "List ElevenLabs voices", "description": "Returns ElevenLabs voices from their API. Requires a valid ElevenLabs API key.", "curl": f"curl -s {base}/api/voices/elevenlabs", "body": None, "response_example": '[{"id": "21m00Tcm4TlvDq8ikWAM", "name": "Rachel"}]'},
                    {"method": "GET", "path": "/api/voices/openai", "summary": "List OpenAI TTS voices", "description": "Returns the fixed set of OpenAI TTS voices.", "curl": f"curl -s {base}/api/voices/openai", "body": None, "response_example": '[{"id": "alloy", "name": "Alloy"}, {"id": "nova", "name": "Nova"}]'},
                    {"method": "POST", "path": "/api/play-voice", "summary": "Preview a voice", "description": "Generates a short TTS sample and returns it as an MP3 file.", "curl": f"curl -s -X POST {base}/api/play-voice -H 'Content-Type: application/json' -d '{{\"provider\": \"kokoro\", \"voice\": \"af_heart\", \"speed\": 1.0}}' --output sample.mp3", "body": {"provider": {"type": "string", "required": True, "description": "TTS provider: kokoro, elevenlabs, openai"}, "voice": {"type": "string", "required": True, "description": "Voice ID"}, "speed": {"type": "float", "required": False, "description": "Playback speed 0.5-2.0 (default 1.0)"}, "voice_name": {"type": "string", "required": False, "description": "Display name (ElevenLabs fallback)"}}, "response_example": "(binary MP3 audio)"},
                ],
            },
            # ── Custom Voice Cloning ───────────────────────────
            {
                "section": "Custom Voice Cloning",
                "endpoints": [
                    {"method": "GET", "path": "/api/custom-voices", "summary": "List custom voices", "description": "Returns all custom cloned voices, optionally filtered by provider. Status: pending, processing, ready, or failed.", "curl": f'curl -s "{base}/api/custom-voices?provider=kokoro"', "params": [{"name": "provider", "type": "string", "required": False, "description": "Filter: kokoro, elevenlabs"}], "body": None, "response_example": '[{"id": 1, "name": "My Voice", "provider": "kokoro", "status": "ready", "provider_voice_id": "custom_1"}]'},
                    {"method": "POST", "path": "/api/custom-voices", "summary": "Clone a voice", "description": "Create a custom voice clone by uploading audio samples (multipart form). Cloning runs in background; poll status endpoint. Providers: kokoro (Kanade offline), elevenlabs (IVC API, max 5).", "curl": f"curl -s -X POST {base}/api/custom-voices -F 'name=My Voice' -F 'provider=kokoro' -F 'personality=cheerful' -F 'gender=female' -F 'audio=@sample.wav'", "body": {"name": {"type": "string", "required": True, "description": "Voice name"}, "provider": {"type": "string", "required": True, "description": "kokoro or elevenlabs"}, "system_prompt": {"type": "string", "required": False, "description": "Voice description"}, "personality": {"type": "string", "required": False, "description": "Personality description"}, "gender": {"type": "string", "required": False, "description": "male or female (default: female)"}, "audio": {"type": "file", "required": True, "description": "Audio files (.wav, .mp3, .m4a, .ogg, .flac, .webm)"}}, "response_example": '{"id": 3, "status": "processing", "name": "My Voice"}'},
                    {"method": "GET", "path": "/api/custom-voices/{voice_id}/status", "summary": "Poll voice cloning status", "description": "Check the processing status of a custom voice clone.", "curl": f"curl -s {base}/api/custom-voices/3/status", "params": [{"name": "voice_id", "type": "int", "required": True, "description": "Custom voice ID"}], "body": None, "response_example": '{"id": 3, "status": "ready", "error_message": ""}'},
                    {"method": "PATCH", "path": "/api/custom-voices/{voice_id}", "summary": "Update a custom voice", "description": "Update a custom voice's personality text.", "curl": f"curl -s -X PATCH {base}/api/custom-voices/3 -H 'Content-Type: application/json' -d '{{\"personality\": \"calm\"}}'", "params": [{"name": "voice_id", "type": "int", "required": True, "description": "Custom voice ID"}], "body": {"personality": {"type": "string", "required": False, "description": "New personality"}}, "response_example": '{"success": true}'},
                    {"method": "DELETE", "path": "/api/custom-voices/{voice_id}", "summary": "Delete a custom voice", "description": "Deletes a custom voice and its audio files. For ElevenLabs, also deletes from their API.", "curl": f"curl -s -X DELETE {base}/api/custom-voices/3", "params": [{"name": "voice_id", "type": "int", "required": True, "description": "Custom voice ID"}], "body": None, "response_example": '{"success": true}'},
                    {"method": "POST", "path": "/api/custom-voices/transcribe", "summary": "Transcribe audio", "description": "Upload an audio file and get its transcription. Uses OpenAI Whisper API or local whisper.", "curl": f'curl -s -X POST {base}/api/custom-voices/transcribe -F "audio=@recording.wav"', "body": None, "response_example": '{"transcript": "Hello, this is a sample recording."}'},
                ],
            },
            # ── Skills ───────────────────────────────────────
            {
                "section": "Skills",
                "endpoints": [
                    {"method": "GET", "path": "/api/skills", "summary": "List all skills", "description": "Returns the skills registry.", "curl": f"curl -s {base}/api/skills", "body": None, "response_example": '[{"id": "brainstorming", "name": "brainstorming", "description": "..."}]'},
                    {"method": "GET", "path": "/api/skills/{skill_id}", "summary": "Get skill detail", "description": "Returns the full SKILL.md content for a skill.", "curl": f"curl -s {base}/api/skills/brainstorming", "params": [{"name": "skill_id", "type": "str", "required": True, "description": "Skill ID"}], "body": None, "response_example": '{"id": "brainstorming", "content": "..."}'},
                    {"method": "POST", "path": "/api/skills/{skill_id}/push", "summary": "Push skill to project", "description": "Copies SKILL.md into project/.pi/skills/<id>/. Optional instructions become USER_INTENT.md beside SKILL.md.", "curl": f"curl -s -X POST {base}/api/skills/brainstorming/push -H 'Content-Type: application/json' -d '{{\"project_path\": \"/path/to/repo\", \"instructions\": \"audit auth\"}}'", "body": {"project_path": {"type": "str", "required": False, "description": "Project folder (must match DB project folder_location)"}, "instructions": {"type": "str", "required": False, "description": "Saved as USER_INTENT.md next to SKILL.md"}}, "response_example": '{"success": true, "message": "...", "user_intent_file": ".../USER_INTENT.md"}'},
                    {"method": "POST", "path": "/api/skills/{skill_id}/invoke", "summary": "Invoke a skill in a Development thread", "description": "Sends a Development-thread message with skill_ids=[skill_id]; supports ?wait=true. Only Development threads are accepted.", "curl": f"curl -s -X POST {base}/api/skills/decisions-playwright/invoke -H \"X-DecisionsAI-Internal-Token: $TOKEN\" -H 'Content-Type: application/json' -d '{{\"chat_id\": 1, \"message\": \"Check example.com\"}}'", "body": {"chat_id": {"type": "int", "required": True, "description": "Development thread ID"}, "message": {"type": "string", "required": False, "description": "Instruction for the skill run"}}, "response_example": '{"started": true, "turn_id": 1702}'},
                    {"method": "POST", "path": "/api/skills/{skill_id}/spoken-overview", "summary": "Spoken AI overview of a skill", "description": "Summarizes the skill for speech and returns plain-text overview plus base64-encoded MP3.", "curl": f"curl -s -X POST {base}/api/skills/brainstorming/spoken-overview -H 'Content-Type: application/json' -d '{{}}'", "body": None, "response_example": '{"overview": "This skill helps you...", "audio_mp3_base64": "..."}'},
                ],
            },
            # ── Settings ───────────────────────────────────────
            {
                "section": "Settings",
                "endpoints": [
                    {"method": "GET", "path": "/api/general", "summary": "Get general settings", "description": "Returns general settings: user display name override, voice provider and voices, playback speed, volume, VAD, oracle position, and UI preferences.", "curl": f"curl -s {base}/api/general", "body": None, "response_example": '{"user_display_name": "the owner", "voice_provider": "kokoro", "kokoro_voice": "af_heart", "playback_speed": 1.0, "oracle_position": "custom"}'},
                    {"method": "POST", "path": "/api/general", "summary": "Save general settings", "description": "Saves general settings and emits live-update signals for oracle, voice, and playback changes.", "curl": f"curl -s -X POST {base}/api/general -H 'Content-Type: application/json' -d '{{\"voice_provider\": \"kokoro\", \"playback_speed\": 1.2}}'", "body": {"user_display_name": {"type": "string", "required": False, "description": "Override name used by agents (blank uses system name)"}, "voice_provider": {"type": "string", "required": False, "description": "kokoro, elevenlabs, openai, coqui"}, "playback_speed": {"type": "float", "required": False, "description": "0.5-2.0"}, "speech_volume": {"type": "int", "required": False, "description": "0-100"}, "oracle_position": {"type": "string", "required": False, "description": "custom, top_left, top_right, etc."}}, "response_example": '{"success": true, "message": "Settings saved and oracle updated"}'},
                    {"method": "POST", "path": "/api/voice/playback-speed", "summary": "Update playback speed", "description": "Live-update TTS playback speed.", "curl": f"curl -s -X POST {base}/api/voice/playback-speed -H 'Content-Type: application/json' -d '{{\"playback_speed\": 1.5}}'", "body": {"playback_speed": {"type": "float", "required": True, "description": "0.5-2.0"}}, "response_example": '{"success": true, "playback_speed": 1.5}'},
                    {"method": "GET", "path": "/api/skins", "summary": "List oracle skins", "description": "Returns available oracle avatar skins.", "curl": f"curl -s {base}/api/skins", "body": None, "response_example": '[{"name": "0", "display_name": "Skin 0"}]'},
                    {"method": "POST", "path": "/api/skins/select", "summary": "Select oracle skin", "description": "Live-switch the oracle skin. Requires the internal token header.", "curl": f"curl -s -X POST {base}/api/skins/select -H \"X-DecisionsAI-Internal-Token: $TOKEN\" -H 'Content-Type: application/json' -d '{{\"skin_name\": \"3\"}}'", "body": {"skin_name": {"type": "string", "required": True, "description": "Skin name"}}, "response_example": '{"success": true}'},
                    {"method": "GET", "path": "/api/thirdparty", "summary": "Get third-party API keys", "description": "Returns third-party provider settings with keys redacted (masked).", "curl": f"curl -s {base}/api/thirdparty", "body": None, "response_example": '{"ollama_url": "http://localhost:11434/", "openai_enabled": true, "openai_key": "sk-****abcd"}'},
                    {"method": "POST", "path": "/api/thirdparty", "summary": "Save third-party API keys", "description": "Saves API keys for providers. Send the masked value back to keep existing keys unchanged. Triggers agent reload.", "curl": f"curl -s -X POST {base}/api/thirdparty -H 'Content-Type: application/json' -d '{{\"openai_enabled\": true, \"openai_key\": \"sk-proj-...\"}}'", "body": {"ollama_url": {"type": "string", "required": False, "description": "Ollama server URL"}, "openai_enabled": {"type": "bool", "required": False, "description": "Enable OpenAI"}, "openai_key": {"type": "string", "required": False, "description": "OpenAI API key"}, "elevenlabs_enabled": {"type": "bool", "required": False, "description": "Enable ElevenLabs"}, "elevenlabs_key": {"type": "string", "required": False, "description": "ElevenLabs API key"}}, "response_example": '{"success": true, "message": "Settings saved successfully"}'},
                    {"method": "POST", "path": "/api/validate", "summary": "Validate an API key", "description": "Tests whether an API key is valid for a given provider.", "curl": f"curl -s -X POST {base}/api/validate -H 'Content-Type: application/json' -d '{{\"provider\": \"openai\", \"key\": \"sk-proj-...\"}}'", "body": {"provider": {"type": "string", "required": True, "description": "Provider: openai, anthropic, elevenlabs, groq, openrouter, assemblyai"}, "key": {"type": "string", "required": True, "description": "API key to validate"}}, "response_example": '{"valid": true, "error": ""}'},
                ],
            },
            # ── Audio Devices ──────────────────────────────────
            {
                "section": "Audio Devices",
                "endpoints": [
                    {"method": "GET", "path": "/api/audio", "summary": "Get audio settings", "description": "Returns current input/output device selections and lock preferences.", "curl": f"curl -s {base}/api/audio", "body": None, "response_example": '{"input_device": "System Default", "output_device": "MacBook Pro Speakers", "remember_audio_settings": true}'},
                    {"method": "POST", "path": "/api/audio", "summary": "Save audio settings", "description": "Saves input/output device selections. Emits signal for live hot-swap.", "curl": f"curl -s -X POST {base}/api/audio -H 'Content-Type: application/json' -d '{{\"input_device\": \"System Default\", \"output_device\": \"AirPods Pro\"}}'", "body": {"input_device": {"type": "string", "required": True, "description": "Input device name"}, "output_device": {"type": "string", "required": True, "description": "Output device name"}, "remember_audio_settings": {"type": "bool", "required": False, "description": "Lock selections across restarts"}}, "response_example": '{"success": true, "message": "Audio settings saved"}'},
                    {"method": "GET", "path": "/api/audio/devices", "summary": "List audio devices", "description": "Returns available input and output audio devices detected on the system.", "curl": f"curl -s {base}/api/audio/devices", "body": None, "response_example": '{"input_devices": [{"name": "System Default", "id": -1}], "output_devices": [...]}'},
                    {"method": "POST", "path": "/api/audio/detect", "summary": "Detect new audio devices", "description": "Runs a full device scan and merges newly found devices into the known list.", "curl": f"curl -s -X POST {base}/api/audio/detect", "body": None, "response_example": '{"input_devices": [...], "output_devices": [...], "success": true}'},
                ],
            },
            # ── Integrations ──────────────────────────────────
            {
                "section": "Integrations",
                "endpoints": [
                    {"method": "POST", "path": "/api/advanced/telegram/request", "summary": "Request Telegram connection", "description": "Generates a short code and QR code for linking a Telegram account.", "curl": f"curl -s -X POST {base}/api/advanced/telegram/request", "body": None, "response_example": '{"short_code": "ABC123", "qr_url": "https://telegram.me/..."}'},
                    {"method": "POST", "path": "/api/advanced/telegram/status", "summary": "Check Telegram connection status", "description": "Polls whether the Telegram account has been linked.", "curl": f"curl -s -X POST {base}/api/advanced/telegram/status", "body": None, "response_example": '{"connected": true, "telegram_user_id": 123456}'},
                    {"method": "GET", "path": "/api/advanced/google/oauth-url", "summary": "Get Google OAuth URL", "description": "Returns the Google OAuth authorization URL.", "curl": f"curl -s {base}/api/advanced/google/oauth-url", "body": None, "response_example": '{"url": "https://accounts.google.com/o/oauth2/..."}'},
                    {"method": "GET", "path": "/api/advanced/trello/auth-url", "summary": "Get Trello auth URL", "description": "Returns the Trello authorization URL.", "curl": f"curl -s {base}/api/advanced/trello/auth-url", "body": None, "response_example": '{"url": "https://trello.com/1/authorize?..."}'},
                    {"method": "GET", "path": "/api/advanced/connection-status", "summary": "Get all integration statuses", "description": "Returns connection status for Telegram, Google, Trello, and Jira.", "curl": f"curl -s {base}/api/advanced/connection-status", "body": None, "response_example": '{"telegram": {"connected": true}, "google": {"connected": false}}'},
                    {"method": "GET", "path": "/api/advanced/accounts", "summary": "List connected accounts", "description": "Returns all connected third-party accounts.", "curl": f"curl -s {base}/api/advanced/accounts", "body": None, "response_example": '[{"type": "trello", "name": "My Trello"}]'},
                ],
            },
            # ── Programmatic API ──────────────────────────────
            {
                "section": "Programmatic API",
                "endpoints": [
                    {"method": "GET", "path": "/api/settings", "summary": "All settings sections", "description": "Returns general, audio, llms, advanced, initiative, shortcuts, thirdparty, and mcp sections. Secrets are always masked.", "curl": f"curl -s {base}/api/settings", "body": None, "response_example": '{"sections": {"general": {...}}, "secrets_masked": true}'},
                    {"method": "GET", "path": "/api/settings/schema", "summary": "Settings schema", "description": "Returns writable keys and JSON schema per settings section.", "curl": f"curl -s {base}/api/settings/schema", "body": None, "response_example": '{"sections": {"audio": {"writable": true, "keys": [...]}}}'},
                    {"method": "PATCH", "path": "/api/settings/{section}", "summary": "Patch one settings section", "description": "Merges only allowed keys in the section model and saves through the section's POST handler with full side effects. thirdparty and mcp are read-only here.", "curl": f"curl -s -X PATCH {base}/api/settings/audio -H \"X-DecisionsAI-Internal-Token: $TOKEN\" -H 'Content-Type: application/json' -d '{{\"remember_audio_settings\": true}}'", "params": [{"name": "section", "type": "string", "required": True, "description": "Settings section name"}], "body": None, "response_example": '{"success": true, "updated_keys": ["remember_audio_settings"]}'},
                ],
            },
            # ── System ─────────────────────────────────────────
            {
                "section": "System",
                "endpoints": [
                    {"method": "GET", "path": "/health", "summary": "Health check", "description": "Returns server health status.", "curl": f"curl -s {base}/health", "body": None, "response_example": '{"status": "ok", "services": ["flow", "board", "settings", "agents"]}'},
                    {"method": "GET", "path": "/api/logs", "summary": "Get application logs", "description": "Returns recent application log entries for debugging.", "curl": f"curl -s {base}/api/logs", "body": None, "response_example": '{"logs": "2025-03-24 10:00:00 INFO Agent started..."}'},
                ],
            },
        ]
        return JSONResponse({"sections": endpoints})

    return router
