"""Tool parameter definitions and conversion utilities for OpenAI/Ollama function calling format."""

import json
import logging

logger = logging.getLogger(__name__)


def split_multimodal_tool_result(func_name: str, result_str: str) -> tuple[str, dict | None]:
    """Detach on-demand ``frame_b64`` from ``base_jump_act`` JSON text into a proper vision image_url message.

    Prevents raw base64 ASCII from being tokenized as ~90k text tokens inside ``role: 'tool'`` while
    delivering the actual pixels to vision-capable Orchestrator models when ``request_frame=True``.
    """
    if func_name != "base_jump_act" or '"frame_b64"' not in (result_str or ""):
        return result_str, None
    try:
        parsed = json.loads(result_str)
    except Exception:
        return result_str, None
    if not isinstance(parsed, dict) or not isinstance(parsed.get("frame_b64"), str) or not parsed["frame_b64"]:
        return result_str, None
    fb64 = parsed.pop("frame_b64")
    parsed["frame_attached_as_image"] = True
    clean_json = json.dumps(parsed, ensure_ascii=False)
    img_msg = {
        "role": "user",
        "content": [
            {"type": "text", "text": "[Requested screen frame from base_jump_act]"},
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{fb64}"}},
        ],
    }
    return clean_json, img_msg


def extract_actuator_user_interrupt(messages: list | tuple) -> dict | None:
    """Return the ``base_jump_act`` payload if the latest tool round was aborted via ``interrupted_by_user``."""
    for msg in reversed(list(messages or ())):
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "assistant":
            break
        if role == "user":
            content = msg.get("content")
            if isinstance(content, list):
                continue
            break
        if role == "tool" and msg.get("name") in (None, "", "base_jump_act"):
            raw = msg.get("content")
            if not isinstance(raw, str) or "interrupted_by_user" not in raw:
                continue
            try:
                parsed = json.loads(raw)
            except Exception:
                continue
            if isinstance(parsed, dict) and parsed.get("status") == "interrupted_by_user":
                return parsed
    return None


def enforce_user_interrupt_reply_truth(reply_text: str, interrupt_payload: dict) -> str:
    """Guarantee the Orchestrator never claims completion after an ``interrupted_by_user`` hard stop."""
    intr = interrupt_payload.get("interrupted") if isinstance(interrupt_payload.get("interrupted"), dict) else {}
    what = str(intr.get("what_was_interrupted") or "the screen action").strip()
    phase = str(intr.get("phase") or "execution").strip()
    progress = str(intr.get("progress") or "").strip()
    trigger = str(intr.get("trigger") or "double_escape").strip()
    phase_desc = f"{phase} ({progress})" if progress else phase
    factual = (
        f"Stopped: you interrupted {what} during {phase_desc} ({trigger}). "
        "The action was aborted and not completed."
    )

    clean = " ".join((reply_text or "").strip().split())
    if not clean:
        return factual

    try:
        from distr.core.agent.services.live.diagnostic_log import is_spoken_success_claim

        claimed_success, _pat = is_spoken_success_claim(clean)
        if claimed_success:
            return factual
    except Exception:
        pass

    low = clean.lower()
    false_done_markers = (
        "completed successfully",
        "action succeeded",
        "finished the ",
        "i have clicked",
        "i clicked ",
        "i dragged ",
        "all steps completed",
        "done.",
    )
    if low in ("done", "done.", "completed", "completed.", "finished", "finished.") or any(m in low for m in false_done_markers):
        if not any(neg in low for neg in ("not completed", "interrupted", "aborted", "stopped", "cancelled", "canceled")):
            return factual
    if not any(w in low for w in ("interrupt", "abort", "stop", "cancel", "did not complete", "not completed")):
        return factual
    return reply_text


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
                "content": {
                    "type": "string",
                    "description": "The exact text to speak and save as audio (message, reply, note). Omit to use the current clipboard."
                },
                "text": {
                    "type": "string",
                    "description": "Optional. The raw user request text, used only to infer format (MP3/WAV) and destination (Desktop/Downloads)."
                },
                "audio_format": {
                    "type": "string",
                    "description": "Output format: 'mp3' (default) or 'wav'.",
                    "enum": ["mp3", "wav"]
                },
                "destination": {
                    "type": "string",
                    "description": "Output folder: 'desktop' or 'downloads' (default).",
                    "enum": ["desktop", "downloads"]
                },
                "provider": {
                    "type": "string",
                    "description": "Optional TTS provider override; omit to use the selected agent's configured voice provider."
                },
                "voice": {
                    "type": "string",
                    "description": "Optional voice override; omit to use the selected agent's configured voice."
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
        },
        "call_domain_tool": {
            "type": "object",
            "properties": {
                "tool_name": {
                    "type": "string",
                    "description": "Exact name of the domain tool to invoke (from <turn_context> hints or request_tool)."
                },
                "arguments": {
                    "type": "object",
                    "description": "JSON object of keyword arguments matching the target domain tool's parameters."
                }
            },
            "required": ["tool_name"]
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


_EXTRACTED_SCHEMA_CACHE: dict[tuple[str, type], dict] = {}


def _extract_parameters_from_args_schema(tool) -> dict:
    """Extract and cache normalized OpenAI parameters from a tool's Pydantic args_schema."""
    cache_key = (str(getattr(tool, "name", "")), tool.args_schema)
    cached_params = _EXTRACTED_SCHEMA_CACHE.get(cache_key)
    if cached_params is not None:
        return cached_params
    try:
        try:
            schema = tool.args_schema.model_json_schema()
        except AttributeError:
            schema = tool.args_schema.schema()
        schema = inline_schema_refs(schema)

        def _normalize_prop(f_info: dict) -> dict:
            f_type = f_info.get("type")
            if f_type is None and isinstance(f_info.get("anyOf"), list):
                non_null = [
                    branch for branch in f_info["anyOf"]
                    if isinstance(branch, dict) and branch.get("type") != "null"
                ]
                if non_null:
                    f_info = {**non_null[0], **{k: v for k, v in f_info.items() if k != "anyOf"}}
                    f_type = f_info.get("type", "string")
            if isinstance(f_type, list):
                f_type = next((t for t in f_type if t != "null"), f_type[0] if f_type else "string")
            if f_type is None:
                f_type = "object" if isinstance(f_info.get("properties"), dict) else "string"

            if f_type in ("integer", "int"):
                norm_type = "integer"
            elif f_type in ("number", "float"):
                norm_type = "number"
            elif f_type in ("boolean", "bool"):
                norm_type = "boolean"
            elif f_type == "array":
                norm_type = "array"
            elif f_type == "object":
                norm_type = "object"
            else:
                norm_type = "string"

            out_prop: dict = {
                "type": norm_type,
                "description": f_info.get("description", ""),
            }
            if isinstance(f_info.get("enum"), list) and f_info["enum"]:
                out_prop["enum"] = f_info["enum"]
            if norm_type == "array" and "items" in f_info:
                items = f_info["items"]
                if isinstance(items, dict):
                    out_prop["items"] = _normalize_prop(items) if ("properties" in items or "anyOf" in items) else items
                elif isinstance(items, list) and items:
                    out_prop["items"] = items[0]
            if norm_type == "object" and isinstance(f_info.get("properties"), dict):
                out_prop["properties"] = {
                    sub_k: _normalize_prop(sub_v)
                    for sub_k, sub_v in f_info["properties"].items()
                    if isinstance(sub_v, dict)
                }
                if isinstance(f_info.get("required"), list):
                    out_prop["required"] = list(f_info["required"])
            return out_prop

        properties = {
            field_name: _normalize_prop(field_info)
            for field_name, field_info in schema.get("properties", {}).items()
            if isinstance(field_info, dict)
        }
        required = schema.get("required", [])
        parameters = {
            "type": "object",
            "properties": properties,
            "required": required,
        }
        _EXTRACTED_SCHEMA_CACHE[cache_key] = parameters
        logger.debug(
            "Extracted parameters from args_schema for tool '%s': %d properties, %d required",
            tool.name,
            len(properties),
            len(required),
        )
        return parameters
    except Exception as e:
        logger.error("Failed to extract parameters from args_schema for tool '%s': %s", tool.name, e, exc_info=True)
        return {
            "type": "object",
            "properties": {},
            "required": [],
        }


_OPENAI_TOOL_SCHEMA_CACHE: dict[tuple, dict] = {}


def compact_json_schema(schema):
    """Strip redundant Pydantic metadata ('title' on properties) to save prompt tokens.

    Preserves all JSON Schema semantics (type, description, enum, required, items,
    anyOf/oneOf, default) while staying deterministic and byte-identical for KV cache.
    """
    if isinstance(schema, list):
        return [compact_json_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    out = {}
    for key, value in schema.items():
        if key == "title" and isinstance(value, str):
            continue
        if key == "properties" and isinstance(value, dict):
            out[key] = {
                pname: compact_json_schema(pdef)
                for pname, pdef in value.items()
            }
        elif key == "description" and isinstance(value, str):
            out[key] = " ".join(value.split())
        else:
            out[key] = compact_json_schema(value)
    return out


def clear_tool_schema_cache() -> None:
    """Clear memoized OpenAI tool schemas (primarily for tests)."""
    _OPENAI_TOOL_SCHEMA_CACHE.clear()


def convert_tools_to_openai_format(tools_list):
    """Convert LangChain tools to OpenAI/Ollama function calling format.
    
    Args:
        tools_list: List of tool objects to convert
        
    Returns:
        List of dictionaries in OpenAI function calling format
    """
    import copy

    result_tools = []
    for tool in tools_list:
        # Sanitize description — must be a string (not a tuple, list, etc.)
        description = tool.description
        if not isinstance(description, str):
            if isinstance(description, (tuple, list)):
                description = ' '.join(str(x) for x in description)
            else:
                description = str(description)
            logger.warning(f"Tool '{tool.name}' description was {type(description).__name__}, converted to string")
        clean_description = " ".join(description.split())

        args_schema = getattr(tool, "args_schema", None)
        cache_key = (
            type(tool),
            str(tool.name),
            clean_description,
            args_schema if isinstance(args_schema, type) else id(args_schema),
        )
        cached = _OPENAI_TOOL_SCHEMA_CACHE.get(cache_key)
        if cached is not None:
            result_tools.append(copy.deepcopy(cached))
            continue

        # Try to get tool-specific parameters from hardcoded list first
        parameters = get_tool_parameters(tool.name)
        
        # If not found in hardcoded list, try to extract from tool's args_schema (for LangChain tools)
        if not parameters or parameters == {}:
            if args_schema:
                parameters = _extract_parameters_from_args_schema(tool)
            else:
                parameters = _infer_parameters_from_run_signature(tool)

        compacted_params = compact_json_schema(parameters)

        # Create OpenAI/Ollama function format
        ollama_tool = {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": clean_description,
                "parameters": compacted_params,
            }
        }
        if len(_OPENAI_TOOL_SCHEMA_CACHE) < 1024:
            _OPENAI_TOOL_SCHEMA_CACHE[cache_key] = ollama_tool
        result_tools.append(copy.deepcopy(ollama_tool))
    
    return result_tools
