"""Tool parameter definitions and conversion utilities for OpenAI/Ollama function calling format."""

import logging

logger = logging.getLogger(__name__)


def get_tool_parameters(tool_name: str) -> dict:
    """Get Ollama-compatible parameters schema for a specific tool.
    
    Args:
        tool_name: Name of the tool
        
    Returns:
        Dictionary with 'type', 'properties', and 'required' keys for Ollama function calling
    """
    tool_params = {
        "open_window": {
            "type": "object",
            "properties": {
                "app_name": {
                    "type": "string",
                    "description": "The name of the application to open or focus on (e.g., 'Chrome', 'Safari', 'Cursor', 'my code editor')"
                },
                "text": {
                    "type": "string",
                    "description": "The full user request text (used to extract app name if app_name not provided)"
                }
            },
            "required": []
        },
        "keyboard_shortcut": {
            "type": "object",
            "properties": {
                "shortcut": {
                    "type": "string",
                    "description": "The shortcut name: 'new_tab', 'previous_tab', 'next_tab', 'close', 'quit', 'minimize', 'maximize', 'fullscreen', 'hide', 'swap_window', 'open_spotlight', 'open_gpt'",
                    "enum": ["new_tab", "previous_tab", "next_tab", "close", "quit", "minimize", "maximize", "fullscreen", "hide", "swap_window", "open_spotlight", "open_gpt"]
                },
                "text": {
                    "type": "string",
                    "description": "The full user request text (used to extract shortcut if shortcut not provided)"
                }
            },
            "required": []
        },
        "oracle_control": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "description": "The action to perform: 'hide', 'show', or 'change'",
                    "enum": ["hide", "show", "change"]
                },
                "text": {
                    "type": "string",
                    "description": "The full user request text (used to extract action if action not provided)"
                }
            },
            "required": []
        },
        "oracle_globe": {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": "The full user request text (e.g., 'change globe', 'next globe', 'previous globe', 'change previous globe')"
                },
                "transcription": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Full transcription buffer if available"
                }
            },
            "required": []
        },
        "open_file_menu": {
            "type": "object",
            "properties": {},
            "required": []
        },
        "open_file": {
            "type": "object",
            "properties": {
                "file_name": {
                    "type": "string",
                    "description": "The name of the file to open (e.g., 'dogbreeds.txt', 'report.pdf', 'image.jpg'). Can include partial path like 'Downloads/image.jpg'"
                },
                "search_folders": {
                    "type": "string",
                    "description": "Optional comma-separated list of folders to search (e.g., 'Downloads,Documents,Desktop'). Defaults to common folders if not specified."
                }
            },
            "required": []
        },
        "text_editing": {
            "type": "object",
            "properties": {
                "operation": {
                    "type": "string",
                    "description": "The text editing operation: 'copy', 'paste', 'cut', 'select_all', 'undo', 'redo', 'backspace', 'delete', 'clear_line', 'delete_line', 'force_delete'",
                    "enum": ["copy", "paste", "cut", "select_all", "undo", "redo", "backspace", "delete", "clear_line", "delete_line", "force_delete"]
                },
                "text": {
                    "type": "string",
                    "description": "The full user request text (used to extract operation if operation not provided)"
                }
            },
            "required": []
        },
        "caret_movement": {
            "type": "object",
            "properties": {
                "direction": {
                    "type": "string",
                    "description": "The direction to move the cursor: 'up', 'down', 'left', 'right', 'page_up', 'page_down', 'home', 'end', 'delete_forward'",
                    "enum": ["up", "down", "left", "right", "page_up", "page_down", "home", "end", "delete_forward"]
                },
                "text": {
                    "type": "string",
                    "description": "The full user request text (used to extract direction if direction not provided)"
                }
            },
            "required": []
        },
        "mouse_movement": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "description": "REQUIRED: The mouse movement action. Absolute positions: 'move_center', 'move_top', 'move_bottom', 'move_left', 'move_right', 'move_middle', 'move_vertical_middle'. Relative movement: 'move' (requires direction parameter).",
                    "enum": ["move_center", "move_top", "move_bottom", "move_left", "move_right", "move_middle", "move_vertical_middle", "move"]
                },
                "direction": {
                    "type": "string",
                    "description": "Direction for 'move' action only: 'up', 'down', 'left', 'right', 'slow_up', 'slow_down', 'slow_left', 'slow_right'"
                },
                "screen_number": {
                    "type": "integer",
                    "description": "Optional: Screen number (1, 2, 3, etc.) to move to. If provided, moves to center of specified screen. If not provided, uses current screen."
                },
                "text": {
                    "type": "string",
                    "description": "The full user request text (used to extract action, direction, and screen number if not provided)"
                }
            },
            "required": ["action"]
        },
        "mouse_actions": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "description": "REQUIRED: The mouse action: 'click', 'double_click', 'right_click', 'scroll_up', 'scroll_down'",
                    "enum": ["click", "double_click", "right_click", "scroll_up", "scroll_down"]
                },
                "text": {
                    "type": "string",
                    "description": "The full user request text (used to extract action if not provided)"
                }
            },
            "required": ["action"]
        },
        "media_control": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "description": "The media or volume action: 'play', 'pause', 'stop', 'next_track', 'previous_track', 'now_playing', 'set_volume', 'volume_up', 'volume_down', 'mute', 'unmute', 'get_volume', 'refresh', 'reload'",
                    "enum": ["play", "pause", "stop", "next_track", "previous_track", "now_playing", "set_volume", "volume_up", "volume_down", "mute", "unmute", "get_volume", "refresh", "reload"]
                },
                "level": {
                    "type": "integer",
                    "description": "Exact volume percentage 0-100 when action is 'set_volume' (100 for max, 50 for half, 0 for silent)."
                },
                "volume_target": {
                    "type": "string",
                    "description": "Which volume to control: 'system' (Mac/computer output volume), 'spotify', 'music' (Apple Music), or 'agent' (Oracle TTS voice volume).",
                    "enum": ["system", "spotify", "music", "agent"]
                },
                "text": {
                    "type": "string",
                    "description": "The full user request text (used to infer action, level, or target if omitted)"
                },
                "target_app": {
                    "type": "string",
                    "description": "Target app such as Spotify, Music, Brave, or Chrome"
                },
                "restore_focus": {
                    "type": "boolean",
                    "description": "Return focus to the user's previous application after the named browser action"
                }
            },
            "required": []
        },
        "function_key": {
            "type": "object",
            "properties": {
                "key": {
                    "type": "string",
                    "description": "The function key to press: 'F1', 'F2', 'F3', 'F4', 'F5', 'F6', 'F7', 'F8', 'F9', 'F10', 'F11', 'F12'",
                    "enum": ["F1", "F2", "F3", "F4", "F5", "F6", "F7", "F8", "F9", "F10", "F11", "F12"]
                },
                "text": {
                    "type": "string",
                    "description": "The full user request text (used to extract key if key not provided)"
                }
            },
            "required": []
        },
        "special_key": {
            "type": "object",
            "properties": {
                "key": {
                    "type": "string",
                    "description": "The special key to press: 'space', 'enter', 'tab', 'escape', 'alt', 'control', 'command'",
                    "enum": ["space", "enter", "tab", "escape", "alt", "control", "command"]
                },
                "text": {
                    "type": "string",
                    "description": "The full user request text (used to extract key if key not provided)"
                }
            },
            "required": []
        },
        "clipboard_action": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "description": "REQUIRED. 'read' speaks the current selection (Accessibility first). 'read_clipboard' speaks the existing clipboard without copying. 'get' loads clipboard into chat context. 'explain'/'elaborate' process the selection. 'set'/'write' write text into the clipboard. When the user asks to read it, just read it — do not ask which format they want.",
                    "enum": ["explain", "elaborate", "get", "set", "write", "read", "read_clipboard"]
                },
                "content": {
                    "type": "string",
                    "description": "REQUIRED when action is 'set' or 'write'. The exact, standalone, ready-to-paste text (prompt, ticket, code, message) to place in the clipboard. Never pass conversational filler or spoken commentary here."
                },
                "text": {
                    "type": "string",
                    "description": "Optional. Raw user command text only used to infer action when action is omitted. For 'set'/'write', pass the clipboard payload in 'content'."
                }
            },
            "required": ["action"]
        },
        "save_audio": {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": "The full user request text (optional, tool will copy clipboard automatically)"
                }
            },
            "required": []
        },
        "exit_app": {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": "The full user request text (optional)"
                }
            },
            "required": []
        },
        "rework_clipboard": {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": "The full user request text (optional, tool will copy clipboard automatically)"
                }
            },
            "required": []
        },
        "summarize_clipboard": {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": "The full user request text (e.g. 'summarize and read', 'summarize this'). Tool copies clipboard automatically."
                }
            },
            "required": []
        },
        "find_skill": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "What you're looking for: a capability, technology, or task. Leave empty to list all. Examples: 'debugging', 'docker setup', 'security audit'."
                },
                "tag": {
                    "type": "string",
                    "description": "Optional tag filter: planning, documentation, execution, quality, auditing, bootstrap, performance, creative, dev-tools, superpowers."
                }
            },
            "required": []
        },
        "create_step_runner": {
            "type": "object",
            "properties": {
                "instruction": {
                    "type": "string",
                    "description": "The task or workflow to break down into steps. Extract from user message (e.g. 'check my calendar every morning' from 'create steps to check my calendar every morning'). Use when user says 'create a workflow', 'break down [task] into steps', or 'build a workflow for this'."
                }
            },
            "required": []
        },
        "push_skill": {
            "type": "object",
            "properties": {
                "skill_id": {
                    "type": "string",
                    "description": "The skill ID to push. Use the ID from find_skill results."
                },
                "project_path": {
                    "type": "string",
                    "description": "Project root. Use '.' or omit when the user means the currently active project — resolves to its folder_location when set."
                },
                "target": {
                    "type": "string",
                    "description": "CLI target: 'pi' (default), 'claude', 'cursor', 'gemini', 'codex'."
                },
                "instructions": {
                    "type": "string",
                    "description": "For pi: how the user will apply this skill in this project — text from the conversation. Saved as USER_INTENT.md beside SKILL.md. If they want a push but have not described usage yet, ask briefly, then include their reply here.",
                },
            },
            "required": []
        },
        "clear_agent_conversation": {
            "type": "object",
            "properties": {
                "confirm": {
                    "type": "boolean",
                    "description": "Confirmation to clear the conversation (default: true). Always set to true when user requests to clear chat."
                }
            },
            "required": []
        },
        "new_agent_conversation": {
            "type": "object",
            "properties": {},
            "required": []
        },
        "send_file_to_telegram": {
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "Full path to the local file to send via Telegram"
                },
                "file_name": {
                    "type": "string",
                    "description": "Filename to search for in Downloads/Desktop/Documents if file_path is unknown"
                },
                "text": {
                    "type": "string",
                    "description": "Original request text or fallback file description"
                }
            },
            "required": []
        },
        "resize_avatar": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "description": "Avatar size change: 'increase', 'decrease', or 'set'",
                    "enum": ["increase", "decrease", "set"]
                },
                "size_px": {
                    "type": "integer",
                    "description": "Exact avatar pixel size (80-320) when action is 'set'"
                },
                "steps": {
                    "type": "integer",
                    "description": "Number of 20px steps for increase/decrease (default 1)"
                }
            },
            "required": ["action"]
        },
        "voice_player": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "description": "Voice player action: 'enable', 'disable', 'increase', 'decrease', 'set_size', 'lock', 'unlock', 'status'",
                    "enum": ["enable", "disable", "increase", "decrease", "set_size", "lock", "unlock", "status"]
                },
                "size_px": {
                    "type": "integer",
                    "description": "Exact pill width in pixels (180-760) when action is 'set_size'"
                },
                "steps": {
                    "type": "integer",
                    "description": "Number of 20px steps for increase/decrease"
                }
            },
            "required": ["action"]
        },
        "create_project_from_folder": {
            "type": "object",
            "properties": {
                "folder_path": {"type": "string", "description": "Absolute path to the project folder"},
                "name": {"type": "string", "description": "Optional project name"}
            },
            "required": ["folder_path"]
        },
        "open_project": {
            "type": "object",
            "properties": {
                "project_name": {"type": "string", "description": "Optional project name (defaults to active project)"}
            },
            "required": []
        },
        "start_project": {
            "type": "object",
            "properties": {
                "project_name": {"type": "string", "description": "Optional project name (defaults to active project)"}
            },
            "required": []
        },
        "create_cursor_ticket": {
            "type": "object",
            "properties": {
                "instruction": {"type": "string", "description": "Task description to hand off to Cursor"},
                "title": {"type": "string", "description": "Optional short ticket title"}
            },
            "required": ["instruction"]
        },
        "click_element_by_id": {
            "type": "object",
            "properties": {
                "element_id": {"type": "integer", "description": "Numeric element ID from get_window_tree or find_element"},
                "element_name": {"type": "string", "description": "Accessible label/name of the UI element to click"},
                "action": {"type": "string", "description": "Click action type", "enum": ["click", "double_click", "right_click"]},
                "app_name": {"type": "string", "description": "Optional target application name"}
            },
            "required": []
        },
        "find_element": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Accessible name or text substring to search for"},
                "control_type": {"type": "string", "description": "Optional UI control type (e.g. button, text, link, menu)"},
                "app_name": {"type": "string", "description": "Optional target application name"}
            },
            "required": []
        },
        "move_to_element": {
            "type": "object",
            "properties": {
                "element_id": {"type": "integer", "description": "Numeric element ID from get_window_tree or find_element"},
                "element_name": {"type": "string", "description": "Accessible label/name of the UI element"},
                "app_name": {"type": "string", "description": "Optional target application name"}
            },
            "required": []
        },
        "get_window_tree": {
            "type": "object",
            "properties": {
                "app_name": {"type": "string", "description": "Optional application name (defaults to frontmost window)"},
                "depth": {"type": "integer", "description": "Maximum accessibility tree traversal depth (default 4)"}
            },
            "required": []
        },
        "get_desktop_snapshot": {
            "type": "object",
            "properties": {
                "force_labels": {"type": "boolean", "description": "Force refreshing labeled UI element overlays"}
            },
            "required": []
        },
        "focus_window": {
            "type": "object",
            "properties": {
                "pid": {"type": "integer", "description": "Process ID from list_windows"},
                "process_name": {"type": "string", "description": "Process name to bring to the foreground"},
                "app_name": {"type": "string", "description": "Application display name"},
                "title": {"type": "string", "description": "Optional window title substring"}
            },
            "required": []
        },
        "launch_app": {
            "type": "object",
            "properties": {
                "app_name": {"type": "string", "description": "Application display name to launch (e.g. 'Spotify', 'Chrome')"},
                "executable": {"type": "string", "description": "Optional executable path or bundle identifier"}
            },
            "required": []
        },
        "set_window_bounds": {
            "type": "object",
            "properties": {
                "pid": {"type": "integer", "description": "Process ID of the target window"},
                "process_name": {"type": "string", "description": "Process name of the target window"},
                "app_name": {"type": "string", "description": "Application name of the target window"},
                "title": {"type": "string", "description": "Window title substring"},
                "snap": {"type": "string", "description": "Optional snap preset (e.g. left, right, maximize, center)"},
                "x": {"type": "integer", "description": "Left X coordinate in pixels"},
                "y": {"type": "integer", "description": "Top Y coordinate in pixels"},
                "w": {"type": "integer", "description": "Window width in pixels"},
                "h": {"type": "integer", "description": "Window height in pixels"},
                "screen": {"type": "integer", "description": "Optional display index"}
            },
            "required": []
        },
        "drag_to": {
            "type": "object",
            "properties": {
                "from_element_id": {"type": "integer", "description": "Starting element ID"},
                "from_x": {"type": "integer", "description": "Starting X pixel coordinate"},
                "from_y": {"type": "integer", "description": "Starting Y pixel coordinate"},
                "to_element_id": {"type": "integer", "description": "Destination element ID"},
                "to_x": {"type": "integer", "description": "Destination X pixel coordinate"},
                "to_y": {"type": "integer", "description": "Destination Y pixel coordinate"},
                "duration_ms": {"type": "integer", "description": "Drag duration in milliseconds (default 500)"}
            },
            "required": []
        },
        "scroll": {
            "type": "object",
            "properties": {
                "direction": {"type": "string", "description": "Scroll direction", "enum": ["up", "down", "left", "right"]},
                "amount": {"type": "integer", "description": "Scroll ticks/steps (default 3)"},
                "x": {"type": "integer", "description": "Optional X pixel coordinate"},
                "y": {"type": "integer", "description": "Optional Y pixel coordinate"}
            },
            "required": []
        },
        "wait_for_element": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Accessible name or text substring to wait for"},
                "control_type": {"type": "string", "description": "Optional UI control type"},
                "timeout": {"type": "integer", "description": "Timeout in milliseconds (default 10000)"},
                "interval": {"type": "integer", "description": "Poll interval in milliseconds (default 500)"},
                "app_name": {"type": "string", "description": "Optional target application name"}
            },
            "required": []
        },
        "run_python": {
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "Python code to execute"},
                "packages": {"type": "array", "items": {"type": "string"}, "description": "Optional packages required"},
                "timeout": {"type": "number", "description": "Execution timeout in milliseconds (default 60000)"}
            },
            "required": ["code"]
        },
        "computer_use_context": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "description": "Context operation: 'get' or 'clear'", "enum": ["get", "clear"]}
            },
            "required": []
        },
        "system_info": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Question about system configuration, models, or setup"}
            },
            "required": []
        },
        "add_files_to_project": {
            "type": "object",
            "properties": {
                "file_paths": {"type": "array", "items": {"type": "string"}, "description": "List of file paths to add to the active project"},
                "description": {"type": "string", "description": "Optional note describing the files"}
            },
            "required": ["file_paths"]
        },
        "create_project_ticket": {
            "type": "object",
            "properties": {
                "instruction": {"type": "string", "description": "Detailed task instruction for the ticket"},
                "title": {"type": "string", "description": "Short ticket title"},
                "context": {"type": "string", "description": "Optional extra background context"},
                "text": {"type": "string", "description": "Original user request text if instruction is omitted"}
            },
            "required": []
        },
        "create_ticket_and_open_project": {
            "type": "object",
            "properties": {
                "instruction": {"type": "string", "description": "Detailed task instruction for the ticket"},
                "title": {"type": "string", "description": "Short ticket title"},
                "context": {"type": "string", "description": "Optional extra background context"},
                "open_editor": {"type": "boolean", "description": "Whether to open the editor after creating the ticket (default true)"},
                "text": {"type": "string", "description": "Original user request text"}
            },
            "required": []
        },
        "deactivate_project": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Optional user request text"}
            },
            "required": []
        },
        "get_project_details": {
            "type": "object",
            "properties": {
                "project_name": {"type": "string", "description": "Name of the project to inspect"},
                "text": {"type": "string", "description": "Original user request text if project_name is omitted"}
            },
            "required": []
        },
        "list_projects": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Optional filter or user request text"}
            },
            "required": []
        },
        "query_current_project": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Optional user request text"}
            },
            "required": []
        },
        "restart_app": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Optional user request text confirming restart"}
            },
            "required": []
        },
        "self_update_via_cursor": {
            "type": "object",
            "properties": {
                "instruction": {"type": "string", "description": "Self-update task description for DecisionsAI"},
                "text": {"type": "string", "description": "Original user request text"},
                "append_mode": {"type": "boolean", "description": "Whether to append to an existing ticket (default true)"}
            },
            "required": []
        }
    }
    
    # Return tool-specific parameters or default
    if tool_name in tool_params:
        return tool_params[tool_name]
    else:
        # Tool not found in hardcoded list - return empty dict to trigger args_schema extraction
        return {}


def inline_schema_refs(schema: dict, _defs: dict | None = None, _depth: int = 0) -> dict:
    """Resolve ``$ref`` against ``$defs`` so the schema stands on its own.

    Pydantic emits nested models as ``{"$ref": "#/$defs/TicketDraftInput"}`` plus a
    top-level ``$defs`` block. Callers here copy only the field snippets, so the
    definitions were dropped and providers with strict schema validation rejected
    the request outright:

        reference to undefined schema at properties.tickets.items

    Inlining makes every tool schema self-contained, which every provider accepts.
    """
    defs = _defs if _defs is not None else (schema.get("$defs") or schema.get("definitions") or {})
    if not isinstance(schema, dict) or _depth > 12:
        return schema

    ref = schema.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/"):
        target = defs
        parts = ref[2:].split("/")
        # ``defs`` already points inside $defs/definitions, so drop that prefix.
        if parts and parts[0] in ("$defs", "definitions"):
            parts = parts[1:]
        for part in parts:
            if not isinstance(target, dict) or part not in target:
                # Unresolvable: drop the ref rather than ship a dangling pointer.
                return {}
            target = target[part]
        if isinstance(target, dict):
            return inline_schema_refs(target, defs, _depth + 1)
        return schema

    resolved = {}
    for key, value in schema.items():
        if key in ("$defs", "definitions"):
            continue
        if isinstance(value, dict):
            resolved[key] = inline_schema_refs(value, defs, _depth + 1)
        elif isinstance(value, list):
            resolved[key] = [
                inline_schema_refs(item, defs, _depth + 1) if isinstance(item, dict) else item
                for item in value
            ]
        else:
            resolved[key] = value
    return resolved


def _infer_parameters_from_run_signature(tool) -> dict:
    """Fallback schema extraction from ``tool._run`` signature when no args_schema exists."""
    import inspect

    run_fn = getattr(tool, "_run", None)
    if not callable(run_fn):
        return {"type": "object", "properties": {}, "required": []}
    try:
        sig = inspect.signature(run_fn)
    except (TypeError, ValueError):
        return {"type": "object", "properties": {}, "required": []}

    ignored = {"self", "cls", "run_manager", "last_user_message", "is_telegram_request"}
    properties = {}
    required = []
    for pname, param in sig.parameters.items():
        if pname in ignored or param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue
        ann = str(param.annotation or "").lower()
        default = param.default
        if "bool" in ann or isinstance(default, bool):
            ptype = "boolean"
        elif "int" in ann or (isinstance(default, int) and not isinstance(default, bool)):
            ptype = "integer"
        elif "float" in ann or isinstance(default, float):
            ptype = "number"
        elif "list" in ann or "sequence" in ann or isinstance(default, list):
            ptype = "array"
        elif "dict" in ann or isinstance(default, dict):
            ptype = "object"
        else:
            ptype = "string"
        prop = {"type": ptype, "description": pname.replace("_", " ")}
        if ptype == "array":
            prop["items"] = {"type": "string"}
        properties[pname] = prop
        if default is inspect.Parameter.empty:
            required.append(pname)
    return {"type": "object", "properties": properties, "required": required}


def convert_tools_to_openai_format(tools_list):
    """Convert LangChain tools to OpenAI/Ollama function calling format.
    
    Args:
        tools_list: List of tool objects to convert
        
    Returns:
        List of dictionaries in OpenAI function calling format
    """
    result_tools = []
    for tool in tools_list:
        # Try to get tool-specific parameters from hardcoded list first
        parameters = get_tool_parameters(tool.name)
        
        # If not found in hardcoded list, try to extract from tool's args_schema (for LangChain tools)
        if not parameters or parameters == {}:
            if hasattr(tool, 'args_schema') and tool.args_schema:
                try:
                    # Get JSON schema from Pydantic model (try v2 first, fallback to v1)
                    try:
                        # Pydantic v2
                        schema = tool.args_schema.model_json_schema()
                    except AttributeError:
                        # Pydantic v1
                        schema = tool.args_schema.schema()
                    # Nested models arrive as $ref/$defs; inline them so strict
                    # providers (Gemini) do not reject an undefined schema.
                    schema = inline_schema_refs(schema)
                    
                    # Convert Pydantic schema to OpenAI/Ollama format
                    properties = {}
                    required = []
                    
                    for field_name, field_info in schema.get('properties', {}).items():
                        # Map Pydantic types (including Pydantic v2 anyOf unions) to JSON schema types
                        field_type = field_info.get('type')
                        if field_type is None and isinstance(field_info.get('anyOf'), list):
                            non_null = [
                                branch for branch in field_info['anyOf']
                                if isinstance(branch, dict) and branch.get('type') != 'null'
                            ]
                            if non_null:
                                field_type = non_null[0].get('type', 'string')
                                if field_type == 'array' and 'items' in non_null[0] and 'items' not in field_info:
                                    field_info = {**field_info, 'items': non_null[0]['items']}
                        if field_type is None:
                            field_type = 'string'
                        # Handle union types (e.g., "string | None" -> "string")
                        if isinstance(field_type, list):
                            # For Optional types, get the non-None type
                            field_type = next((t for t in field_type if t != 'null'), field_type[0] if field_type else 'string')
                        
                        # Normalize type
                        if field_type == 'string':
                            field_type = 'string'
                        elif field_type == 'integer' or field_type == 'int':
                            field_type = 'integer'
                        elif field_type == 'number' or field_type == 'float':
                            field_type = 'number'
                        elif field_type == 'boolean' or field_type == 'bool':
                            field_type = 'boolean'
                        elif field_type == 'array':
                            field_type = 'array'
                        elif field_type == 'object':
                            field_type = 'object'
                        else:
                            # Default to string if unknown type
                            field_type = 'string'
                        
                        properties[field_name] = {
                            "type": field_type,
                            "description": field_info.get('description', '')
                        }
                        if isinstance(field_info.get('enum'), list) and field_info['enum']:
                            properties[field_name]['enum'] = field_info['enum']
                        
                        # Handle array items if present
                        if field_type == 'array' and 'items' in field_info:
                            items = field_info['items']
                            # Handle both dict and list formats
                            if isinstance(items, dict):
                                properties[field_name]['items'] = items
                            elif isinstance(items, list) and items:
                                properties[field_name]['items'] = items[0]
                    
                    # Get required fields
                    required = schema.get('required', [])
                    
                    parameters = {
                        "type": "object",
                        "properties": properties,
                        "required": required
                    }
                    
                    logger.info(f"✅ Extracted parameters from args_schema for tool '{tool.name}': {len(properties)} properties, {len(required)} required")
                    logger.debug(f"Tool '{tool.name}' parameters: {parameters}")
                except Exception as e:
                    logger.error(f"❌ Failed to extract parameters from args_schema for tool '{tool.name}': {e}", exc_info=True)
                    # Fallback to empty parameters
                    parameters = {
                        "type": "object",
                        "properties": {},
                        "required": []
                    }
            else:
                parameters = _infer_parameters_from_run_signature(tool)
        
        # Sanitize description — must be a string (not a tuple, list, etc.)
        description = tool.description
        if not isinstance(description, str):
            if isinstance(description, (tuple, list)):
                description = ' '.join(str(x) for x in description)
            else:
                description = str(description)
            logger.warning(f"Tool '{tool.name}' description was {type(description).__name__}, converted to string")

        # Create Ollama function format
        ollama_tool = {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": description,
                "parameters": parameters
            }
        }
        result_tools.append(ollama_tool)
    
    return result_tools
