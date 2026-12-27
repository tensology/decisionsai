"""
Fast Action Detector - Pre-LLM pattern matching for instant tool routing.

This module provides ultra-fast detection of common commands before sending to LLM,
dramatically reducing latency for frequent operations like clipboard actions.

The detector distinguishes between:
- "this" context (copy selection first, then process)
- "clipboard" context (use existing clipboard content)
- Conversational queries (route to LLM for context-aware response)
"""

import re
import logging
import os
from typing import Optional, Dict, Any
from dataclasses import dataclass
from enum import Enum

from distr.core.agent.input_mode import requested_input_mode

logger = logging.getLogger(__name__)

_QUOTED_SPAN_RE = re.compile(r'"[^"\n]*"|\u201c[^\u201d\n]*\u201d|\'[^\'\n]*\'')
_SINGLE_INTENT_PAIR_RE = re.compile(
    r"^\s*(?:please\s+)?(?:(?:can|could|would)\s+you\s+)?(?:summarize|summarise|read)\s+and\s+(?:summarize|summarise|read)\b",
    re.IGNORECASE,
)
_LEADING_GO_AND_RE = re.compile(
    r"^\s*(?:(?:can|could|would)\s+you\s+)?(?:please\s+)?(?:go\s+ahead|go|come)\s+and\s+",
    re.IGNORECASE,
)
_IMPERATIVE_ACTION_VERBS = (
    r"type|dictate|press|hit|tap|click|double[- ]?click|right[- ]?click|"
    r"copy|cut|paste|open|launch|close|quit|focus|switch|bring|scroll|move|drag|"
    r"take\s+a\s+(?:screenshot|picture)|screenshot|run|play|pause|stop|mute|unmute|"
    r"turn\s+(?:(?:the\s+)?volume\s+)?(?:up|down)|volume|search|google|delete|remove|save|send|create|make|"
    r"write|draft|put|set|ingest|read|summarize|summarise|reword|rewrite|clear|"
    r"select\s+all|undo|redo|convert|export|check"
)
_CLAUSE_SPLIT_RE = re.compile(
    r"[.?!;]+\s*"
    r"|\s*,?\s*\band\s+then\b\s*"
    r"|\s*,\s*then\s+"
    r"|\s+\bthen\b\s+"
    r"|\s*,?\s*\bafter\s+that\b\s*"
    r"|\s*,?\s*\bafterwards\b\s*"
    r"|\s*,?\s*\band\s+also\b\s*"
    r"|\s*,?\s*\bbut\s+also\b\s*"
    r"|\s*,?\s*\bnext\s*,?\s+"
    rf"|\s*,?\s*\band\s+(?=(?:please\s+)?(?:{_IMPERATIVE_ACTION_VERBS})\b)",
    re.IGNORECASE,
)
_CONVERSATIONAL_FOLLOWUP_RE = re.compile(
    r"^(?:let'?s\s+(?:talk|discuss|chat|go\s+through|look)|"
    r"(?:tell|give|show)\s+me\s+(?:what\s+you\s+think|an?\s+update|your\s+thoughts|what'?s\s+going\s+on)|"
    r"(?:talk|discuss)\s+about\s+(?:it|that|this)|"
    r"explain\s+(?:what|how|why))\b",
    re.IGNORECASE,
)
_CLAUSE_ACTION_RE = re.compile(
    rf"\b(?:{_IMPERATIVE_ACTION_VERBS})\b",
    re.IGNORECASE,
)


def has_multiple_imperative_actions(text: str) -> bool:
    """Return True when *text* chains two or more distinct executable actions."""
    raw = (text or "").strip()
    if not raw:
        return False
    masked = _QUOTED_SPAN_RE.sub(" __QUOTED__ ", raw)
    if _SINGLE_INTENT_PAIR_RE.match(masked) and masked.count(",") == 0:
        return False
    masked = _LEADING_GO_AND_RE.sub("", masked, count=1)
    clauses = [c.strip(" ,") for c in _CLAUSE_SPLIT_RE.split(masked) if c and c.strip(" ,")]
    if len(clauses) < 2:
        return False
    action_count = 0
    for clause in clauses:
        if _CONVERSATIONAL_FOLLOWUP_RE.match(clause):
            continue
        if _CLAUSE_ACTION_RE.search(clause):
            action_count += 1
    return action_count >= 2


class ActionType(Enum):
    """Types of actions that can be detected."""
    CLIPBOARD_GET = "clipboard_get"           # Get/read clipboard content
    CLIPBOARD_COPY = "clipboard_copy"         # Copy selection
    CLIPBOARD_CUT = "clipboard_cut"           # Cut selection
    CLIPBOARD_PASTE = "clipboard_paste"       # Paste
    CLIPBOARD_EXPLAIN = "clipboard_explain"   # Explain clipboard/selection
    CLIPBOARD_ELABORATE = "clipboard_elaborate"  # Elaborate on clipboard/selection
    CLIPBOARD_SUMMARIZE = "clipboard_summarize"  # Summarize clipboard/selection
    CLIPBOARD_REWRITE = "clipboard_rewrite"   # Rewrite clipboard/selection (paste back)
    CLIPBOARD_REWORD = "clipboard_reword"     # Reword clipboard/selection (paste back)
    CLIPBOARD_READ = "clipboard_read"         # Read clipboard aloud (TTS)
    SKILL_FIND = "skill_find"               # Find/search for a skill
    SKILL_PUSH = "skill_push"               # Push a skill to a project
    ACTION_CREATE = "action_create"           # Create new action
    ACTION_PLAY = "action_play"               # Play/execute an action
    ACTION_STOP = "action_stop"               # Stop a currently playing action
    ACTION_START_RECORDING = "action_start_recording"  # Start recording action
    ACTION_STOP_RECORDING = "action_stop_recording"    # Stop recording action
    TYPE_TEXT = "type_text"                   # Type/dictate text as keyboard input
    CLEAR_CHAT = "clear_agent_conversation"                 # Clear chat history
    NEW_CHAT = "new_agent_conversation"                     # Start new chat
    EXIT_APP = "exit_app"                     # Exit application
    OPEN_WINDOW = "open_window"                # Open/focus application or URL
    CHANGE_ORACLE = "change_oracle"           # Change oracle/globe image
    CHANGE_MODE = "change_mode"               # Change input mode (PTT/Continuous)
    MOUSE_MOVEMENT = "mouse_movement"          # Move mouse
    WINDOW_MOVE_TO_SCREEN = "window_move_to_screen"  # Move app/window to display by index
    MOUSE_ACTION = "mouse_action"             # Mouse click/scroll
    KEYBOARD_SHORTCUT = "keyboard_shortcut"    # Keyboard shortcuts
    MEDIA_CONTROL = "media_control"            # Media playback & volume control
    MACHINE_CONTROL = "machine_control"        # Mac brightness, dark mode, battery, lock/sleep, Wi-Fi
    CARET_MOVEMENT = "caret_movement"          # Cursor/caret movement
    SPECIAL_KEY = "special_key"                # Special key presses
    FUNCTION_KEY = "function_key"              # Function key presses (F1-F12)
    SAVE_AUDIO = "save_audio"                  # Save text as audio
    FILE_OPERATIONS = "file_operations"        # Fast file operations (list, read, etc.)
    FILE_COPY = "file_copy"                    # Copy file/folder
    FILE_MOVE = "file_move"                    # Move file/folder
    FILE_DELETE = "file_delete"                # Delete file/folder
    FILE_RENAME = "file_rename"                # Rename file/folder
    FILE_CREATE = "file_create"                # Create file/folder (complex, needs execute_code)
    FILE_CONVERT = "file_convert"              # Convert audio/video files to different formats
    DOCUMENT_CONVERT = "document_convert"      # Convert documents (MD → PDF/DOCX/Google Doc)
    IMAGE_GENERATE = "image_generate"          # Generate image using image_generator tool
    SCREENSHOT_ANALYZE = "screenshot_analyze"   # Analyze screenshot with vision model
    CURSOR_TICKET = "cursor_ticket"            # Create Cursor plugin handoff
    AUDIO_TRANSCRIBE = "audio_transcribe"      # Transcribe audio files
    WEB_SEARCH = "web_search"                  # Search the web for current info
    WORKFLOW_CONTINUE = "workflow_continue"    # Continue waiting workflow run
    DEVELOPER_CONTEXT = "developer_context"    # Inspect recorded developer/Codex/Cursor context
    PROJECT_LIFECYCLE = "project_lifecycle"    # Start and/or launch a project
    CONVERSATIONAL = "conversational"         # Pass to LLM for response
    UNKNOWN = "unknown"                       # Need LLM to determine


@dataclass
class DetectedAction:
    """Result of action detection."""
    action_type: ActionType
    tool_name: str
    tool_args: Dict[str, Any]
    needs_copy_first: bool  # Whether to copy selection before processing
    response_type: str  # "done", "tts", "paste_back", "llm_response"
    confidence: float  # 0.0 to 1.0
    original_text: str


class FastActionDetector:
    """
    Fast pre-LLM action detection for common commands.
    
    This runs before the LLM to instantly route common patterns,
    reducing latency from ~2s to <50ms for known actions.
    """
    
    def __init__(self):
        # Compile regex patterns for speed
        self._compile_patterns()
        
    def _compile_patterns(self):
        """Pre-compile regex patterns for fast matching."""
        # Context indicators
        self.THIS_PATTERN = re.compile(r'\b(this|that|these|those|it)\b', re.IGNORECASE)
        self.CLIPBOARD_PATTERN = re.compile(r'\b(clipboard|clip board|club board|copied|clipped)\b', re.IGNORECASE)
        self.SELECTION_PATTERN = re.compile(r'\b(selected|selection|highlighted|text)\b', re.IGNORECASE)
        
        # Spoken "bring up" is an open verb, not a generic app-focus.
        # Ticket board / product page / project beat "bring up <remainder>".
        _polite = r'^\s*(?:can\s+you\s+|could\s+you\s+|would\s+you\s+|please\s+)?'
        _open = r'(?:open(?:\s+up)?|show(?:\s+me)?|pull\s+up|launch|go\s+to|bring\s+up)'
        self.PROJECT_LIFECYCLE_PATTERN = re.compile(
            r"^\s*(?:(?:i(?:'m| am)\s+)?sorry\s*[,;:]?\s*)?"
            r"(?:(?:can|could|would)\s+you\s+|please\s+)?"
            + r'(?:start(?:\s+and\s+launch)?|launch(?:\s+and\s+start)?|run|boot\s+up|initialize)'
            + r'\s+(?:(?:the|this|my)\s+)?project\b(?!\s+(?:ticket|board))',
            re.IGNORECASE,
        )

        # Action patterns - ordered by specificity (most specific first)
        self.action_patterns = [
            (re.compile(r"^(?:snippet from what['’]s selected|make (?:this|that|the selection) a snippet|turn (?:this|that|the selection|the clipboard) into a snippet|save (?:this|the selection) as a snippet)[.!?]*$", re.IGNORECASE),
             ActionType.CLIPBOARD_GET, "clipboard_action", {"action": "snippet", "text": "__ORIGINAL_TEXT__"}, False, "tts"),
            # Common speech-to-text rendering of "It's in my clipboard".
            (re.compile(r"\b(?:it|that|this)(?:'s|\s+is)?\s+in\s+(?:my|the)\s+(?:clip\s*board|club\s+board)\b", re.IGNORECASE),
             ActionType.CLIPBOARD_GET, "clipboard_action", {"action": "get"}, False, "llm_response"),
            # === DECISIONSAI INTERNAL SURFACES ===
            (re.compile(
                _polite + _open +
                r'\s+(?:the\s+)?(?:ticket\s+boards?|kanban(?:\s+board)?|boards?\s+view)\b',
                re.IGNORECASE),
             ActionType.OPEN_WINDOW, "create_ticket",
             {"action": "open_board", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # Spoken lists ("web UI, development, ticket boards") still mean the board.
            (re.compile(
                _polite + _open +
                r'\s+.{0,80}?\b(?:web\s*ui|web\s*interface|development)\b.{0,80}?\b(?:ticket\s+boards?|kanban(?:\s+board)?)\b',
                re.IGNORECASE),
             ActionType.OPEN_WINDOW, "create_ticket",
             {"action": "open_board", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # Resolve known product pages before generic window/screenshot tools.
            # Not anchored at the start: "I want you to open the chat web UI" still counts.
            (re.compile(
                r'(?:can\s+you\s+|could\s+you\s+|would\s+you\s+|please\s+)?'
                + _open + r'\s+(?:the\s+)?(?:decisions\s*ai\s+)?'
                r'(chat|development|incoming|automations?|terminals?|reports?|'
                r'web\s*ui|web\s*interface|webui|preferences?|settings)'
                r'(?:\s+(?:web\s*ui|window|page|section|interface))?'
                r'(?:\s+in\s+(?:brave|chrome|safari|firefox|the\s+browser))?',
                re.IGNORECASE),
             ActionType.OPEN_WINDOW, "open_page", {"page": "__INTERNAL_PAGE_MATCH__"}, False, "done"),
            (re.compile(
                _polite + _open +
                r'\s+(?:the\s+|this\s+|a\s+|my\s+)?project(?:\s+folder)?'
                r'(?:\s+in\s+(?:cursor|codex))?(?!\s+ticket)',
                re.IGNORECASE),
             ActionType.OPEN_WINDOW, "open_project", {"text": "__ORIGINAL_TEXT__"}, False, "done"),

            # === DEVELOPER / CODEX / CURSOR CONTEXT QUESTIONS ===
            (re.compile(r'\b(can|do|could)\s+you\b.*\b(see|know|tell|answer|access)\b.*\b(working|work|doing|inside|in)\b.*\b(codex|codecs|cursor)\b', re.IGNORECASE),
             ActionType.DEVELOPER_CONTEXT, "developer_context", {"user_request": "__ORIGINAL_TEXT__", "format": "summary"}, False, "developer_context"),
            (re.compile(r'\b(can|do|could)\s+you\b.*\b(see|know|tell|answer|access)\b.*\b(codex|codecs|cursor)\b.*\b(working|work|doing|inside|in|running)\b', re.IGNORECASE),
             ActionType.DEVELOPER_CONTEXT, "developer_context", {"user_request": "__ORIGINAL_TEXT__", "format": "summary"}, False, "developer_context"),
            (re.compile(r'\b(where\s+am\s+i|what\s+am\s+i\s+working\s+on|what\'?s?\s+running|what\'?s?\s+active)\b.*\b(codex|codecs|cursor|workload|project\s+work)\b', re.IGNORECASE),
             ActionType.DEVELOPER_CONTEXT, "developer_context", {"user_request": "__ORIGINAL_TEXT__", "format": "summary"}, False, "developer_context"),

            # === CURSOR TICKET ACTIONS ===
            # Clipboard variants (more specific, must come first)
            (re.compile(r'\btell\s+cursor\s+(what\'?s?\s+in\s+the\s+clipboard|what\s+is\s+in\s+the\s+clipboard|whats\s+in\s+the\s+clipboard|from\s+the\s+clipboard|from\s+clipboard|clipboard\s+content|the\s+clipboard)', re.IGNORECASE),
             ActionType.CURSOR_TICKET, "create_cursor_ticket", {"text": "__ORIGINAL_TEXT__"}, False, "done"),
            # Regular message variants
            (re.compile(r'\btell\s+cursor\s+(.+)', re.IGNORECASE),
             ActionType.CURSOR_TICKET, "create_cursor_ticket", {"text": "__ORIGINAL_TEXT__"}, False, "done"),
            
            # === AUDIO TRANSCRIPTION ===
            # "transcribe this", "transcribe that", "transcribe it", "transcribe the audio"
            (re.compile(r'\b(can\s+you\s+|could\s+you\s+|please\s+)?transcribe\s+(this|that|it|the\s+audio)\b', re.IGNORECASE),
             ActionType.AUDIO_TRANSCRIBE, "audio_transcriber", {"audio_file_path": None}, False, "llm_response"),
            # "transcribe this file", "transcribe that file"
            (re.compile(r'\b(can\s+you\s+|could\s+you\s+|please\s+)?transcribe\s+(this|that|the)\s+file\b', re.IGNORECASE),
             ActionType.AUDIO_TRANSCRIBE, "audio_transcriber", {"audio_file_path": None}, False, "llm_response"),
            # "transcribe the audio file", "transcribe audio"
            (re.compile(r'\b(can\s+you\s+|could\s+you\s+|please\s+)?transcribe\s+(the\s+)?audio\b', re.IGNORECASE),
             ActionType.AUDIO_TRANSCRIBE, "audio_transcriber", {"audio_file_path": None}, False, "llm_response"),
            
            # === SKILL ACTIONS ===
            (re.compile(r'\b(find|search|show|list)\b.*\bskill\b', re.IGNORECASE),
             ActionType.SKILL_FIND, "find_skill", {}, False, "done"),
            (re.compile(r'\b(push|install|add)\b.*\bskill\b', re.IGNORECASE),
             ActionType.SKILL_PUSH, "push_skill", {}, False, "done"),
            # Legacy: "snippet" redirects to skill finding
            (re.compile(r'\b(create|make|save|new|find|use)\b.*\bsnippet\b', re.IGNORECASE),
             ActionType.SKILL_FIND, "find_skill", {}, False, "done"),
            
            # === TYPE / DICTATE TEXT ===
            # "type out ...", "type this", "dictate ...", "type from clipboard"
            # These bypass the LLM entirely — just type and done, no screenshot verification.
            #
            # IMPORTANT: Must NOT match figurative uses like:
            #   "Type your thoughts" → LLM
            #   "That's a different type of problem" → LLM
            #   "Dictate the terms of the agreement" → LLM
            # Guard: require explicit type/dictate intent — quoted strings, intent keywords,
            # or short direct phrases. NOT "type of", "type your", "dictate the terms".
            (re.compile(
                _polite
                + r'(?:paste|type|insert)[\s,.:;-]+'
                r'(?:(?:the|my|at)[\s,.:;-]+)?'
                r'(?:last|latest|previous|lost)[\s,.:;-]+dictation[\s.!?,]*$',
                re.IGNORECASE,
            ),
             ActionType.TYPE_TEXT, "type_text", {"source": "last_dictation"}, False, "done"),
            (re.compile(r'\btype\s+(?:out\s+)?from\s+clipboard\b', re.IGNORECASE),
             ActionType.TYPE_TEXT, "type_text", {"source": "clipboard"}, False, "done"),
            (re.compile(r'\bdictate\s+from\s+clipboard\b', re.IGNORECASE),
             ActionType.TYPE_TEXT, "type_text", {"source": "clipboard"}, False, "done"),
            # Quoted text: type/dictate "hello world" or type/dictate 'hello world'
            (re.compile(r'^\s*(?:(?:can|could|would)\s+you\s+|please\s+)?(?:type|dictate)\s+(?:out\s+)?["\u201c](.+?)["\u201d]\s*[.!?]*$', re.IGNORECASE),
             ActionType.TYPE_TEXT, "type_text", {"text": "__MATCH_GROUP_PRESERVE_CASE__"}, False, "done"),
            (re.compile(r"^\s*(?:(?:can|could|would)\s+you\s+|please\s+)?(?:type|dictate)\s+(?:out\s+)?'([^']+)'\s*[.!?]*$", re.IGNORECASE),
             ActionType.TYPE_TEXT, "type_text", {"text": "__MATCH_GROUP_PRESERVE_CASE__"}, False, "done"),
            # Intent keywords: "type text ...", "type message ...", "dictate text ..."
            (re.compile(r'\btype\s+(?:out\s+)?(?:text|message|words?|letters?)\b', re.IGNORECASE),
             ActionType.TYPE_TEXT, "type_text", {"text": "__ORIGINAL_TEXT__"}, False, "done"),
            (re.compile(r'\bdictate\s+(?:text|message|words?|letters?)\b', re.IGNORECASE),
             ActionType.TYPE_TEXT, "type_text", {"text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "type the word X"
            (re.compile(r'\btype\s+the\s+word\b', re.IGNORECASE),
             ActionType.TYPE_TEXT, "type_text", {"text": "__ORIGINAL_TEXT__"}, False, "done"),
            # Short direct phrases: "type hello", "type the password"
            # NEGATIVE LOOKAHEAD: exclude figurative/descriptive uses and compound tails
            #   "type of" ("type of problem"), "type your" ("type your thoughts")
            #   "dictate the terms", "dictate how", "dictate what"
            (re.compile(
                r'^\s*(?:(?:can|could|would)\s+you\s+|please\s+)?type\s+'
                r'(?!of\b|your\b|a\s|an\s|the\s+\w{4,}|out\s+(?:a|an|the|this|that|it|my)\b)'
                r'(?!.*?\b(?:and|then)\s+(?:press|hit|tap|click|copy|paste|open|close|focus|switch|type|scroll|run|play|save|send|search)\b)'
                r'([\w\s]{1,25})$',
                re.IGNORECASE,
            ),
             ActionType.TYPE_TEXT, "type_text", {"text": "__MATCH_GROUP_PRESERVE_CASE__"}, False, "done"),
            (re.compile(
                r'^\s*(?:(?:can|could|would)\s+you\s+|please\s+)?dictate\s+'
                r'(?!the\s+terms|how\b|what\b|that\b|whether\b)'
                r'(?!.*?\b(?:and|then)\s+(?:press|hit|tap|click|copy|paste|open|close|focus|switch|type|scroll|run|play|save|send|search)\b)'
                r'([\w\s]{1,25})$',
                re.IGNORECASE,
            ),
             ActionType.TYPE_TEXT, "type_text", {"text": "__MATCH_GROUP_PRESERVE_CASE__"}, False, "done"),
            
            # === ACTION ACTIONS ===
            # More specific patterns first. Accept articles and dictation punctuation:
            # "run action X", "run the action X", "run, action, X".
            (re.compile(
             r'\b(run|play|execute)(?:\s+|\s*[,;:]\s*)(?:the(?:\s+|\s*[,;:]\s*))?action(?:\s+|\s*[,;:]\s*)([^\n]+)',
             re.IGNORECASE),
             ActionType.ACTION_PLAY, "play_action", {"text": "__ORIGINAL_TEXT__", "action_name": "__MATCH_GROUP_LAST__"}, False, "action_playback"),
            # Generic patterns - "run action", "play action", "execute action" (no extra words between verb and "action")
            # Negative lookahead prevents matching conversational phrases like "how to run this action in Python"
            (re.compile(r'\b(run|play|execute)\s+action\b(?!\s+in\b|\s+with\b|\s+from\b|\s+using\b|\s+on\b)', re.IGNORECASE), 
             ActionType.ACTION_PLAY, "play_action", {"text": "__ORIGINAL_TEXT__"}, False, "action_playback"),
            (re.compile(r'\b(stop|cancel|abort)\s+(?:the\s+|this\s+|that\s+|current\s+)?action\b', re.IGNORECASE),
             ActionType.ACTION_STOP, "stop_action", {"text": "__ORIGINAL_TEXT__"}, False, "action_playback"),
            (re.compile(r'\b(create|make|save|new)\b.*\baction\b', re.IGNORECASE), 
             ActionType.ACTION_CREATE, "create_action", {}, False, "done"),
            (re.compile(r'\baction\b.*\b(create|make|save)\b', re.IGNORECASE), 
             ActionType.ACTION_CREATE, "create_action", {}, False, "done"),
            (re.compile(r'\b(start|begin)\b.*\brecording\b', re.IGNORECASE), 
             ActionType.ACTION_START_RECORDING, "start_recording", {"text": "__ORIGINAL_TEXT__"}, False, "action_playback"),
            (re.compile(r'\brecord\s+(?:an?\s+|new\s+)?action\b', re.IGNORECASE),
             ActionType.ACTION_START_RECORDING, "start_recording", {"text": "__ORIGINAL_TEXT__"}, False, "action_playback"),
            (re.compile(r'\b(stop|end|finish)\b.*\brecording\b', re.IGNORECASE), 
             ActionType.ACTION_STOP_RECORDING, "stop_recording", {"text": "__ORIGINAL_TEXT__"}, False, "action_playback"),

            # === SUMMARIZE (before generic READ patterns — "summarize and read this") ===
            # IMPORTANT: More specific patterns must come FIRST within this section
            (re.compile(r'\b(can\s+you\s+|could\s+you\s+|please\s+)?summar(ize|ise)\s+and\s+paste\s+this\b', re.IGNORECASE),
             ActionType.CLIPBOARD_SUMMARIZE, "summarize_clipboard", {"text": "__ORIGINAL_TEXT__"}, False, "done"),
            (re.compile(r'\bsummar(ize|ise)\s+and\s+paste\s+this\b', re.IGNORECASE),
             ActionType.CLIPBOARD_SUMMARIZE, "summarize_clipboard", {"text": "__ORIGINAL_TEXT__"}, False, "done"),
            (re.compile(r'\bsummar(ize|ise)\b.*\b(and\s+)?read\b.*\b(from\s+)?clipboard\b', re.IGNORECASE),
             ActionType.CLIPBOARD_SUMMARIZE, "summarize_clipboard", {"text": "__ORIGINAL_TEXT__"}, False, "tts"),
            (re.compile(r'\bsummar(ize|ise)\b.*\b(from\s+)?clipboard\b.*\b(and\s+)?read\b', re.IGNORECASE),
             ActionType.CLIPBOARD_SUMMARIZE, "summarize_clipboard", {"text": "__ORIGINAL_TEXT__"}, False, "tts"),
            (re.compile(r'\bsummar(ize|ise)\b.*\b(and\s+)?read\b.*\b(this|that|it)\b', re.IGNORECASE),
             ActionType.CLIPBOARD_SUMMARIZE, "summarize_clipboard", {"text": "__ORIGINAL_TEXT__"}, False, "tts"),
            (re.compile(r'^(can\s+you\s+|could\s+you\s+|please\s+)?summar(ize|ise)\s+(this|that|it)\.?$', re.IGNORECASE),
             ActionType.CLIPBOARD_SUMMARIZE, "summarize_clipboard", {"text": "__ORIGINAL_TEXT__"}, False, "done"),
            (re.compile(r'\b(can\s+you\s+|could\s+you\s+|please\s+)?summar(ize|ise)\s+(this|that|it)\.?$', re.IGNORECASE),
             ActionType.CLIPBOARD_SUMMARIZE, "summarize_clipboard", {"text": "__ORIGINAL_TEXT__"}, False, "done"),
            (re.compile(r'\bsummar(ize|ise)\b.*\b(from\s+)?clipboard\b', re.IGNORECASE),
             ActionType.CLIPBOARD_SUMMARIZE, "summarize_clipboard", {"text": "__ORIGINAL_TEXT__"}, False, "done"),

            # === CLIPBOARD READ (TTS) ===
            # IMPORTANT: More specific patterns must come FIRST
            # Consumption/context requests: read/inspect clipboard so the LLM can discuss it.
            # These must not go straight to TTS just because they contain "read".
            (re.compile(r'\b(read|inspect|check|look\s+at|review|pull\s+in|load)\b.*\bclipboard\b.*\b(talk|discuss|review|go\s+through|walk\s+through|explain|summari[sz]e|tell\s+me|what\s+you\s+think|about\s+it|with\s+me)\b', re.IGNORECASE),
             ActionType.CLIPBOARD_GET, "clipboard_action", {"action": "get"}, False, "llm_response"),
            (re.compile(r'\b(talk|discuss|review|go\s+through|walk\s+through|explain|summari[sz]e|tell\s+me|what\s+you\s+think)\b.*\bclipboard\b', re.IGNORECASE),
             ActionType.CLIPBOARD_GET, "clipboard_action", {"action": "get"}, False, "llm_response"),
            # Existing clipboard — pbpaste only, never Cmd+C.
            # STT often drops "read", leaving just "From Clipboard."
            (re.compile(
                r'^(?:(?:can|could|would|will)\s+you\s+|please\s+)?'
                r'(?:'
                r'(?:read(?:\s+(?:aloud|out\s*loud|to\s*me))?\s+)(?:from\s+|what(?:\'?s|\s+is)\s+(?:in|on)\s+)?(?:the\s+|my\s+)?clipboard'
                r'|'
                r'from\s+(?:the\s+|my\s+)?clipboard'
                r')'
                r'(?:\s+(?:aloud|out\s*loud|to\s*me|please))*(?:[.!?,]+)?$',
                re.IGNORECASE,
             ),
             ActionType.CLIPBOARD_READ, "clipboard_action", {"action": "get"}, False, "tts_clipboard"),
            (re.compile(
                r'^(?:(?:can|could|would|will)\s+you\s+|please\s+)?'
                r'read(?:\s+(?:aloud|out\s*loud|to\s*me))?\s+what\s+I\s+copied'
                r'(?:\s+please)?(?:[.!?,]+)?$',
                re.IGNORECASE,
             ),
             ActionType.CLIPBOARD_READ, "clipboard_action", {"action": "get"}, False, "tts_clipboard"),
            # "read this / that / selected / the selection" — AX selection, then TTS
            (re.compile(
                r'^(?:(?:can|could|would|will)\s+you\s+|please\s+)?'
                r'read\s+(this|that|it|selected)'
                r'(?:\s+(?:aloud|out\s*loud|to\s*me|please))*(?:[.!?,]+)?$',
                re.IGNORECASE,
             ),
             ActionType.CLIPBOARD_READ, "clipboard_action", {"action": "read", "text": "__ORIGINAL_TEXT__"}, False, "tts"),
            (re.compile(
                r'^(?:(?:can|could|would|will)\s+you\s+|please\s+)?'
                r'read(?:\s+(?:aloud|out\s*loud|to\s*me))?\s+'
                r'(?:the\s+|this\s+|that\s+)?(?:selection|selected(?:\s+text)?)'
                r'(?:\s+(?:aloud|out\s*loud|to\s*me|please))*(?:[.!?,]+)?$',
                re.IGNORECASE,
             ),
             ActionType.CLIPBOARD_READ, "clipboard_action", {"action": "read", "text": "__ORIGINAL_TEXT__"}, False, "tts"),
            # Broader "read … clipboard" (not summarize / discuss) still reads aloud
            (re.compile(r'^(?!.*\bsummar(ize|ise)\b)(?!.*\b(talk|discuss|review|go\s+through|walk\s+through|explain|tell\s+me|what\s+you\s+think|about\s+it|with\s+me)\b).*\bread\b.*\b(from\s+)?(the\s+|my\s+)?clipboard\b', re.IGNORECASE),
             ActionType.CLIPBOARD_READ, "clipboard_action", {"action": "get"}, False, "tts_clipboard"),
            
            # === CLIPBOARD GET (show content, LLM responds) ===
            # "what's in the clipboard", "what is in the clipboard", "show clipboard"
            (re.compile(r'\b(what\'?s?\s+(in|on)|show|see)\b.*\bclipboard\b', re.IGNORECASE), 
             ActionType.CLIPBOARD_GET, "clipboard_action", {"action": "get"}, False, "llm_response"),
            # "get the clipboard", "get clipboard"
            (re.compile(r'\bget\b.*\bclipboard\b', re.IGNORECASE), 
             ActionType.CLIPBOARD_GET, "clipboard_action", {"action": "get"}, False, "llm_response"),
            
            # === FILE OPERATIONS (fast direct execution for simple operations) ===
            # "take a look at what's in", "look at what's in", "see what's in"
            (re.compile(r'\b(take\s+a\s+look\s+at|look\s+at|see)\s+(what\'?s?\s+in|what\s+is\s+in)\s+(my\s+)?(desktop|documents|downloads|pictures|music|videos|folder|directory)\b', re.IGNORECASE), 
             ActionType.FILE_OPERATIONS, "file_operations", {"operation": "list", "path": "__EXTRACT_PATH__"}, False, "llm_response"),
            # "list files", "list the files", "show files", "what files", "tell me what files"
            (re.compile(r'\b(list|show|what)\s+(the\s+)?files?\b.*\b(in|on|that\s+are)\b', re.IGNORECASE), 
             ActionType.FILE_OPERATIONS, "file_operations", {"operation": "list", "path": "__EXTRACT_PATH__"}, False, "llm_response"),
            # "list files in my downloads", "files in my desktop"
            (re.compile(r'\bfiles?\s+(in|on)\s+(my\s+)?(desktop|documents|downloads|pictures|music|videos|folder|directory)\b', re.IGNORECASE), 
             ActionType.FILE_OPERATIONS, "file_operations", {"operation": "list", "path": "__EXTRACT_PATH__"}, False, "llm_response"),
            # NOTE: Simple file operations (copy, move, delete, rename) are NOT fast-detected
            # EXCEPT delete — LLMs frequently misroute "delete <file>" to text_editing
            # "delete the file", "delete it", "can you delete it", "delete that file"
            # Guard: Must refer to a file/object, not figurative uses like "delete that thought"
            (re.compile(r'\b(can\s+you\s+|could\s+you\s+|please\s+)?(delete|remove)\s+(it|that\s+(?:file|image|photo|picture|document|folder|video|pdf|screenshot)|this\s+(?:file|image|photo|picture|document|folder|video|pdf|screenshot)|the\s+(?:file|image|photo|picture|document|folder|video|pdf|screenshot))\b', re.IGNORECASE),
             ActionType.FILE_DELETE, "file_operations", {"operation": "delete", "path": "__EXTRACT_PATH__"}, False, "llm_response"),
            # "delete the whatsapp image", "remove the screenshot", "delete that pdf"
            (re.compile(r'\b(can\s+you\s+|could\s+you\s+|please\s+)?(delete|remove)\s+.{0,60}\b(file|image|photo|picture|screenshot|document|pdf|video|folder)\b', re.IGNORECASE),
             ActionType.FILE_DELETE, "file_operations", {"operation": "delete", "path": "__EXTRACT_PATH__"}, False, "llm_response"),
            # Other file ops (copy, move, rename) go to LLM which routes to execute_code or file_operations
            
            # === DOCUMENT CONVERSION (MD → PDF/DOCX, must come BEFORE audio conversion) ===
            # Explicit file/path requests can safely bypass the LLM.
            (re.compile(r'\b(?:convert|turn|export|save)\s+[`"\']?[^`"\']+\.(?:md|markdown|txt|docx?|rtf)[`"\']?\s+(?:into|to|as)\s+(?:a\s+)?(?:pdf|docx|word)\b', re.IGNORECASE),
             ActionType.DOCUMENT_CONVERT, "convert_document", {"input_path": "__EXTRACT_DOCUMENT_PATH__", "output_format": "__EXTRACT_DOC_FORMAT__"}, False, "llm_response"),
            # "convert to pdf", "convert this to pdf", "convert that to a pdf", "make a pdf"
            (re.compile(r'\b(can\s+you\s+|could\s+you\s+|please\s+)?(convert|turn|export|make)\s+(this|that|it|the\s+file)?\s*(in)?to\s+(a\s+)?(pdf|docx|word)\s*(document|file|doc)?\b', re.IGNORECASE),
             ActionType.DOCUMENT_CONVERT, "convert_document", {"output_format": "__EXTRACT_DOC_FORMAT__"}, False, "llm_response"),
            # "make a pdf of this", "create a pdf from this"
            (re.compile(r'\b(make|create|generate)\s+(a\s+)?(pdf|docx|word)\s*(document|file|doc)?\s*(of|from)\b', re.IGNORECASE),
             ActionType.DOCUMENT_CONVERT, "convert_document", {"output_format": "__EXTRACT_DOC_FORMAT__"}, False, "llm_response"),
            # "export as pdf", "save as pdf"
            (re.compile(r'\b(export|save)\s+(this\s+|that\s+|it\s+)?as\s+(a\s+)?(pdf|docx|word)\b', re.IGNORECASE),
             ActionType.DOCUMENT_CONVERT, "convert_document", {"output_format": "__EXTRACT_DOC_FORMAT__"}, False, "llm_response"),

            # === FILE CONVERSION (must come BEFORE generic execute_code patterns) ===
            # Audio/video format conversion patterns - extract target format from text
            # IMPORTANT: More specific patterns must come FIRST
            # "convert this to mp3", "convert that to mp3", "convert it to mp3" (single file)
            (re.compile(r'\bconvert\s+(this|that|it|the\s+file)\s+to\s+(mp3|wav|flac|m4a|ogg|opus|aac|wma|text)\b', re.IGNORECASE), 
             ActionType.FILE_CONVERT, "file_converter", {"target_format": "__EXTRACT_TARGET_FORMAT__", "convert_all": False}, False, "llm_response"),
            # "convert flac to mp3", "convert flac files to mp3", "convert those flac files to mp3"
            (re.compile(r'\bconvert\b.*\b(flac|mp3|wav|m4a|ogg|opus|aac|wma)\s+(files?\s+)?to\s+(mp3|wav|flac|m4a|ogg|opus|aac|wma|text)\b', re.IGNORECASE), 
             ActionType.FILE_CONVERT, "file_converter", {"target_format": "__EXTRACT_TARGET_FORMAT__", "convert_all": True}, False, "llm_response"),
            # "convert the files I just dropped to mp3"
            (re.compile(r'\bconvert\b.*\b(files?\s+)?(I\s+)?(just\s+)?(dropped|gave|provided)\s+to\s+(mp3|wav|flac|m4a|ogg|opus|aac|wma|text)\b', re.IGNORECASE), 
             ActionType.FILE_CONVERT, "file_converter", {"target_format": "__EXTRACT_TARGET_FORMAT__", "convert_all": True}, False, "llm_response"),
            # "convert to mp3", "convert files to mp3", "convert those files to mp3", "convert the files to mp3"
            (re.compile(r'\bconvert\b.*\b(files?\s+)?to\s+(mp3|wav|flac|m4a|ogg|opus|aac|wma|text)\b', re.IGNORECASE), 
             ActionType.FILE_CONVERT, "file_converter", {"target_format": "__EXTRACT_TARGET_FORMAT__", "convert_all": True}, False, "llm_response"),
            
            # === IMAGE GENERATION (must come BEFORE "create file" pattern) ===
            # "create an image", "generate an image", "make an image", "create image", "generate image"
            (re.compile(r'\b(can\s+you\s+|could\s+you\s+|please\s+)?(create|generate|make|draw|design)\s+(an\s+)?image\b', re.IGNORECASE), 
             ActionType.IMAGE_GENERATE, "image_generator", {"prompt": "__ORIGINAL_TEXT__"}, False, "llm_response"),
            # "create a picture", "generate a picture", "make a picture"
            (re.compile(r'\b(can\s+you\s+|could\s+you\s+|please\s+)?(create|generate|make|draw|design)\s+(a\s+)?picture\b', re.IGNORECASE), 
             ActionType.IMAGE_GENERATE, "image_generator", {"prompt": "__ORIGINAL_TEXT__"}, False, "llm_response"),
            # "create an icon", "generate an icon", "make an icon", "create icon", "generate icon"
            (re.compile(r'\b(can\s+you\s+|could\s+you\s+|please\s+)?(create|generate|make|draw|design)\s+(an\s+)?icon\b', re.IGNORECASE), 
             ActionType.IMAGE_GENERATE, "image_generator", {"prompt": "__ORIGINAL_TEXT__"}, False, "llm_response"),
            # "create a logo", "generate a logo", "make a logo"
            (re.compile(r'\b(can\s+you\s+|could\s+you\s+|please\s+)?(create|generate|make|draw|design)\s+(a\s+)?logo\b', re.IGNORECASE), 
             ActionType.IMAGE_GENERATE, "image_generator", {"prompt": "__ORIGINAL_TEXT__"}, False, "llm_response"),
            # "create an SVG", "generate an SVG", "make an SVG"
            (re.compile(r'\b(can\s+you\s+|could\s+you\s+|please\s+)?(create|generate|make|draw|design)\s+(an\s+)?svg\b', re.IGNORECASE), 
             ActionType.IMAGE_GENERATE, "image_generator", {"prompt": "__ORIGINAL_TEXT__"}, False, "llm_response"),
            
            # "create file", "make file", "new file" - route to LLM for proper handling
            # NOTE: Do NOT fast-detect this - it needs LLM to understand context and generate proper content
            # The LLM will use file_operations or execute_code appropriately based on the request
            # REMOVED: This was incorrectly passing raw text as Python code to execute_code
            # (re.compile(r'\b(create|make|new)\b.*\b(file|folder|directory)\b', re.IGNORECASE), 
            #  ActionType.FILE_CREATE, "execute_code", {"code": "__ORIGINAL_TEXT__"}, False, "llm_response"),
            
            # === COPY/CUT/PASTE (text editing only) ===
            (re.compile(r'^copy(\s+this)?\.?$', re.IGNORECASE), 
             ActionType.CLIPBOARD_COPY, "text_editing", {"operation": "copy"}, False, "done"),
            (re.compile(r'^cut(\s+(this|that|it))?\.?$', re.IGNORECASE), 
             ActionType.CLIPBOARD_CUT, "text_editing", {"operation": "cut"}, False, "done"),
            (re.compile(r'^paste\.?$', re.IGNORECASE), 
             ActionType.CLIPBOARD_PASTE, "text_editing", {"operation": "paste"}, False, "done"),
            
            # === TEXT EDITING (additional) ===
            # "select all"
            (re.compile(r'^select\s+all\.?$', re.IGNORECASE), 
             ActionType.CLIPBOARD_COPY, "text_editing", {"operation": "select_all"}, False, "done"),
            # "undo"
            (re.compile(r'^undo\.?$', re.IGNORECASE), 
             ActionType.CLIPBOARD_COPY, "text_editing", {"operation": "undo"}, False, "done"),
            # "redo"
            (re.compile(r'^redo\.?$', re.IGNORECASE), 
             ActionType.CLIPBOARD_COPY, "text_editing", {"operation": "redo"}, False, "done"),
            # "backspace", "back space"
            (re.compile(r'^(back\s*space|backspace)\.?$', re.IGNORECASE), 
             ActionType.CLIPBOARD_COPY, "text_editing", {"operation": "backspace"}, False, "done"),
            # "delete"
            (re.compile(r'^delete\.?$', re.IGNORECASE), 
             ActionType.CLIPBOARD_COPY, "text_editing", {"operation": "delete"}, False, "done"),
            # "clear line", "delete line"
            (re.compile(r'^(clear|delete)\s+line\.?$', re.IGNORECASE), 
             ActionType.CLIPBOARD_COPY, "text_editing", {"operation": "__CLEAR_DELETE_MATCH__", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "force delete"
            (re.compile(r'^force\s+delete\.?$', re.IGNORECASE), 
             ActionType.CLIPBOARD_COPY, "text_editing", {"operation": "force_delete"}, False, "done"),
            
            # === REWRITE/REWORD (paste back) ===
            # "rewrite this", "reword this", "can you reword this" - tool handles copy & paste based on text
            # Note: tool_args will be updated with original text in detect()
            # needs_copy_first=False because the tool handles copying internally
            (re.compile(r'\b(can\s+you\s+|could\s+you\s+|please\s+)?(rewrite|re-word)\s+(this|that|it)\.?$', re.IGNORECASE), 
             ActionType.CLIPBOARD_REWRITE, "rework_clipboard", {"text": "__ORIGINAL_TEXT__"}, False, "done"),
            (re.compile(r'^(can\s+you\s+|could\s+you\s+|please\s+)?(rewrite|re-write)\s+(this|that|it)\.?$', re.IGNORECASE), 
             ActionType.CLIPBOARD_REWRITE, "rework_clipboard", {"text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "reword this to be more professional", "can you reword that more formally"
            (re.compile(r'\b(can\s+you\s+|could\s+you\s+|please\s+)?(rewrite|re-write)\s+(this|that|it)\s+(to\s+be|to\s+make|more|less|with|using|in\s+a|into|for)\b', re.IGNORECASE), 
             ActionType.CLIPBOARD_REWRITE, "rework_clipboard", {"text": "__ORIGINAL_TEXT__"}, False, "done"),
            (re.compile(r'\b(can\s+you\s+|could\s+you\s+|please\s+)?(reword|re-word)\s+(this|that|it)\.?$', re.IGNORECASE), 
             ActionType.CLIPBOARD_REWORD, "rework_clipboard", {"text": "__ORIGINAL_TEXT__"}, False, "done"),
            (re.compile(r'^(can\s+you\s+|could\s+you\s+|please\s+)?(reword|re-word)\s+(this|that|it)\.?$', re.IGNORECASE), 
             ActionType.CLIPBOARD_REWORD, "rework_clipboard", {"text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "reword this to be more professional", "can you reword that more formally"
            (re.compile(r'\b(can\s+you\s+|could\s+you\s+|please\s+)?(reword|re-word)\s+(this|that|it)\s+(to\s+be|to\s+make|more|less|with|using|in\s+a|into|for)\b', re.IGNORECASE), 
             ActionType.CLIPBOARD_REWORD, "rework_clipboard", {"text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "rewrite the clipboard", "reword clipboard", "reword from clipboard"
            (re.compile(r'\b(rewrite|re-write)\b.*\bclipboard\b', re.IGNORECASE), 
             ActionType.CLIPBOARD_REWRITE, "rework_clipboard", {"text": "__ORIGINAL_TEXT__"}, False, "done"),
            (re.compile(r'\b(reword|re-word)\b.*\b(from\s+)?clipboard\b', re.IGNORECASE), 
             ActionType.CLIPBOARD_REWORD, "rework_clipboard", {"text": "__ORIGINAL_TEXT__"}, False, "done"),
            
            # === EXPLAIN ===
            # "explain this", "explain that", "can you explain this" - tool handles copy internally
            # needs_copy_first=False because clipboard_action handles copy for "this" context
            #
            # IMPORTANT: Must NOT match conversational uses like:
            #   "Explain this concept" → LLM ("this" modifies a noun, not a clipboard reference)
            #   "Can you explain what this error means?" → LLM
            #   "Please explain why this approach doesn't work" → LLM
            #   "Can you explain how it works?" → LLM ("it" is a pronoun, not clipboard)
            # Guard: Only match standalone "this/that/it" as direct objects (end of sentence/phrase),
            # not followed by nouns that make them descriptive.
            (re.compile(r'^(can\s+you\s+|could\s+you\s+|please\s+)?explain\s+(this|that|it)\.?$', re.IGNORECASE), 
             ActionType.CLIPBOARD_EXPLAIN, "clipboard_action", {"action": "explain", "text": "__ORIGINAL_TEXT__"}, False, "llm_response"),
            (re.compile(r'\b(can\s+you\s+|could\s+you\s+|please\s+)?explain\s+(this|that|it)\.?$', re.IGNORECASE), 
             ActionType.CLIPBOARD_EXPLAIN, "clipboard_action", {"action": "explain", "text": "__ORIGINAL_TEXT__"}, False, "llm_response"),
            # "explain the clipboard", "explain what's in the clipboard", "explain what is in the clipboard"
            (re.compile(r'\bexplain\b.*\b(what\'?s?\s+(in|on)|what\s+is\s+in)\s+the\s+clipboard\b', re.IGNORECASE), 
             ActionType.CLIPBOARD_EXPLAIN, "clipboard_action", {"action": "explain", "text": "__ORIGINAL_TEXT__"}, False, "llm_response"),
            (re.compile(r'\bexplain\b.*\bclipboard\b', re.IGNORECASE), 
             ActionType.CLIPBOARD_EXPLAIN, "clipboard_action", {"action": "explain", "text": "__ORIGINAL_TEXT__"}, False, "llm_response"),
            
            # === ELABORATE ===
            # "elaborate on this", "elaborate this", "can you elaborate on this" - tool handles copy internally
            # Guard: same as explain — only match standalone "this/that/it" objects, not
            # "elaborate on this theory" or "elaborate on your reasoning"
            (re.compile(r'^(can\s+you\s+|could\s+you\s+|please\s+)?elaborate\s+(on\s+)?(this|that|it)\.?$', re.IGNORECASE), 
             ActionType.CLIPBOARD_ELABORATE, "clipboard_action", {"action": "elaborate", "text": "__ORIGINAL_TEXT__"}, False, "llm_response"),
            (re.compile(r'\b(can\s+you\s+|could\s+you\s+|please\s+)?elaborate\s+(on\s+)?(this|that|it)\.?$', re.IGNORECASE), 
             ActionType.CLIPBOARD_ELABORATE, "clipboard_action", {"action": "elaborate", "text": "__ORIGINAL_TEXT__"}, False, "llm_response"),
            # "elaborate on the clipboard", "elaborate clipboard", "elaborate on what's in the clipboard"
            (re.compile(r'\belaborate\b.*\b(what\'?s?\s+(in|on)|what\s+is\s+in)\s+the\s+clipboard\b', re.IGNORECASE), 
             ActionType.CLIPBOARD_ELABORATE, "clipboard_action", {"action": "elaborate", "text": "__ORIGINAL_TEXT__"}, False, "llm_response"),
            (re.compile(r'\belaborate\b.*\bclipboard\b', re.IGNORECASE), 
             ActionType.CLIPBOARD_ELABORATE, "clipboard_action", {"action": "elaborate", "text": "__ORIGINAL_TEXT__"}, False, "llm_response"),

            # === DIRECT SCREENSHOT CAPTURE (no analysis - just send it) ===
            # "give me a screenshot", "give me a screenshot of screen 1", "send me a screenshot"
            (re.compile(r'\b(give|send|show)\s+(me\s+)?a?\s*screenshot\b', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "all", "direct_send": True}, False, "done"),
            # "take a screenshot" (standalone - no "send" or "what you see" required)
            (re.compile(r'^\s*(?:can\s+you\s+|could\s+you\s+|please\s+)?take\s+a\s+(screenshot|picture)\.?$', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "all", "direct_send": True}, False, "done"),
            # "take a screenshot and send it", "take a picture and send it to me"
            (re.compile(r'\btake\s+a\s+(screenshot|picture)\b.*\b(send|give)\b', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "all", "direct_send": True}, False, "done"),
            # "screenshot of screen 1/2/3", "screenshot screen 1"
            (re.compile(r'\bscreenshot\s+(of\s+)?screen\s+\d+\b', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "all", "direct_send": True}, False, "done"),
            # "take a picture of screen 1/2/3 and send it"
            (re.compile(r'\btake\s+a\s+(picture|screenshot)\s+(of\s+)?screen\s+\d+\b.*\b(send|give)\b', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "all", "direct_send": True}, False, "done"),
            
            # === SCREENSHOT ANALYSIS ===
            # "can you see my screen", "can you see what's on my screen", "can you see the screen"
            (re.compile(r'\bcan\s+you\s+see\b.*?(my\s+)?(screen|display|monitor|screens)\b', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "all"}, False, "llm_response"),
            # "look at my screen", "see my screen", "analyze my screen"
            (re.compile(r'\b(look\s+at|see|analyze|check|examine)\b.*?(my\s+)?(screen|display|monitor|screens)\b', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "all"}, False, "llm_response"),
            # "look at this window", "analyze this window", "see this window"
            (re.compile(r'\b(look\s+at|see|analyze|check|examine)\b.*\b(this|that|the)\s+window\b', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "window"}, False, "llm_response"),
            # "what do you see", "what's on the screen", "describe the screen"
            (re.compile(r'\b(what\s+do\s+you\s+see|what\'?s?\s+on\s+(the\s+)?screen|describe\s+(the\s+)?screen|what\'?s?\s+on\s+my\s+screen)\b', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "full"}, False, "llm_response"),
            # "take a screenshot and tell me what you see", "take a screenshot ... what you see"
            (re.compile(r'\btake\s+a\s+(screenshot|picture)\b.*\b(tell\s+me\s+)?what\s+you\s+see\b', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "all"}, False, "llm_response"),
            # "why is this not working", "what's wrong with this", "why isn't this loading"
            (re.compile(r'\b(why\s+is\s+(this|that|it)\s+not\s+working|what\'?s?\s+wrong\s+with\s+(this|that|it)|why\s+isn\'?t\s+(this|that|it)\s+loading)\b', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "full"}, False, "llm_response"),
            # "read this screen", "what does this say", "read what's on the screen"
            (re.compile(r'\b(read\s+(this|that|the)\s+screen|what\s+does\s+(this|that|it)\s+say|read\s+what\'?s?\s+on\s+(the\s+)?screen)\b', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "full"}, False, "llm_response"),
            
            # === VISION: CLICK/INTERACT WITH SCREEN ELEMENTS ===
            # "click the Submit button", "click on the search box", "press the OK button"
            (re.compile(r'\b(click|press|tap)\s+(on\s+)?(the\s+)?(.+?)\s+(button|link|icon|tab|menu|option|checkbox|toggle)\b', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "current_mouse_screen"}, False, "llm_response"),
            # "hover over the menu", "move mouse to the Save button"
            (re.compile(r'\b(hover\s+over|move\s+(?:(?:the|my)\s+)?(?:mouse|mask|cursor)\s+(?:to|over))\s+(the\s+)?(.+?)\s+(button|link|icon|tab|menu|element|logo)\b', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "current_mouse_screen"}, False, "llm_response"),
            # "move mouse to the end of the word/text/line/search", "move cursor to the beginning of the text"
            # Text-position commands that need vision to locate the position on screen
            (re.compile(r'\b(?:move|put)\s+(?:(?:the|my)\s+)?(?:mouse|mask|cursor|pointer)\s+(?:to|at)\s+(?:the\s+)?(?:end|beginning|start|middle)\s+(?:of\s+)?(?:the\s+)?(?:word|text|line|sentence|search|query|input|paragraph|url|address)', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "current_mouse_screen"}, False, "llm_response"),
            # "move mouse to the search bar", "move cursor to the address bar", "move mouse to the text field"
            (re.compile(r'\b(?:move|put)\s+(?:(?:the|my)\s+)?(?:mouse|mask|cursor|pointer)\s+(?:to|at)\s+(?:the\s+)?(?:search|address|url|nav|navigation|title|tool|status|menu|task|side|scroll)\s*(?:bar|field|box|area|pane|panel)', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "current_mouse_screen"}, False, "llm_response"),
            # Broad catch-all: "move mouse to [something]" that isn't a directional command
            # This catches any "move mouse to X" where X is a visual element/position needing screenshot analysis
            # MUST come AFTER all specific mouse_movement directional patterns (center, top, left, etc.)
            # Strategy: exclude when the remaining text after "to" is directional words optionally followed
            # by filler like "of my screen", "of the screen", "of the third screen", "please", etc.
            # "center of my screen" → directional + filler → NO MATCH (mouse_movement handles it)
            # "center of the third screen" → directional + ordinal screen → NO MATCH
            # "center of the picture" → has non-directional target → MATCH (visual target)
            # "center" / "top right" / "the left" → only directional words → NO MATCH
            (re.compile(r'\b(?:move|put)\s+(?:(?:the|my)\s+)?(?:mouse|mask|cursor|pointer)\s+(?:to|over|towards)\s+(?!(?:the\s+)?(?:(?:center|top|bottom|left|right|middle|far|up|down|screen)(?:\s+(?:center|top|bottom|left|right|middle|far|up|down|screen|\d+))*)(?:\s+(?:of\s+)?(?:the\s+|my\s+)?(?:(?:first|second|third|fourth|fifth)\s+)?(?:screen|display|monitor|desktop))?(?:\s*(?:please|now))?\s*[\.\,\?\!]?\s*$).{3,}', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "current_mouse_screen"}, False, "llm_response"),
            # "double-click the file", "double click the icon"
            (re.compile(r'\bdouble[- ]?click\s+(on\s+)?(the\s+)?(.+?)\s*(button|link|icon|file|folder)?\b', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "current_mouse_screen"}, False, "llm_response"),
            # "right-click the desktop", "right click on the file"
            (re.compile(r'\bright[- ]?click\s+(on\s+)?(the\s+)?(.+?)(?:\?|\.|$)', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "current_mouse_screen"}, False, "llm_response"),
            
            # === VISION: INTERACT WITH NAMED/ORDINAL SCREEN ELEMENTS ===
            # "go into the third video", "go into that folder"
            # Guard: Must specify a visual element (folder, video, link, tab, etc.)
            # NOT "go into more detail" or "go into detail about"
            (re.compile(r'\bgo\s+into\s+(the\s+)?(\w+\s+)?(video|folder|file|link|tab|image|result|item|icon|button|app|window|email|message|chat|post)\b', re.IGNORECASE),
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "current_mouse_screen"}, False, "llm_response"),
            # "open the third video", "open that folder on the screen" (NOT "open Chrome" which is smart_open)
            # Guard: Must have "the" or demonstrative article, and a visual element noun
            # NOT "How would you open a file in Python?" (conversational question)
            (re.compile(r'^\s*(?:can\s+you\s+|could\s+you\s+|please\s+)?open\s+(the\s+)?(\w+\s+)?(video|folder|file|link|tab|image|result|item|icon|button|app|window|email|message|chat|post)\b', re.IGNORECASE),
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "current_mouse_screen"}, False, "llm_response"),
            # "click it", "click that", "click on that one", "click the one I said"
            (re.compile(r'\bclick\s+(on\s+)?(it|that|that\s+one|there|here|the\s+one)\b', re.IGNORECASE),
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "current_mouse_screen"}, False, "llm_response"),

            # === VISION: FIND/LOCATE ELEMENTS ===
            # "where is the Submit button", "find the search box", "locate the settings icon"
            (re.compile(r'\b(where\s+is|find|locate)\s+(the\s+)?(.+?)\s+(button|link|icon|tab|menu|field|box|input|element)\b', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "current_mouse_screen"}, False, "llm_response"),
            # "find the word X on screen", "search for the text X"
            (re.compile(r'\b(find|search\s+for|look\s+for)\s+(the\s+)?(word|text|phrase)\s+', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "current_mouse_screen"}, False, "llm_response"),
            # "where is the Wi-Fi icon", "find the battery icon"
            (re.compile(r'\b(where\s+is|find|locate)\s+(the\s+)?(wi-?fi|wifi|bluetooth|battery|volume|sound|network|clock)\b', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "current_mouse_screen"}, False, "llm_response"),
            
            # === VISION: READ ERRORS/NOTIFICATIONS ===
            # "what error is showing", "read the error message", "what went wrong"
            (re.compile(r'\b(what\s+error|read\s+the\s+error|what\s+went\s+wrong|what\'?s?\s+the\s+error)\b', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "full"}, False, "llm_response"),
            # "what notification", "read the notification", "what just popped up"
            (re.compile(r'\b(what\s+notification|read\s+the\s+(notification|alert)|what\s+(just\s+)?popped\s+up|what\s+(just\s+)?appeared)\b', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "full"}, False, "llm_response"),
            
            # === VISION: APP/STATE IDENTIFICATION ===
            # "what app is open", "which window is active", "what program is running"
            (re.compile(r'\b(what\s+app|which\s+app|what\s+application|which\s+window|what\s+program)\b.*\b(is\s+)?(open|active|running|focused)?\b', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "full"}, False, "llm_response"),
            # "is the toggle on", "is it loading", "is the button disabled"
            (re.compile(r'\bis\s+(the\s+)?(toggle|switch|checkbox|button|element)\s+(on|off|enabled|disabled|active|loading)\b', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "current_mouse_screen"}, False, "llm_response"),
            (re.compile(r'\bis\s+it\s+(loading|spinning|processing|buffering|done|ready|finished)\b', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "current_mouse_screen"}, False, "llm_response"),
            
            # === VISION: COUNT/COMPARE ===
            # "how many tabs are open", "count the icons"
            (re.compile(r'\b(how\s+many|count\s+the)\s+(tabs?|windows?|icons?|buttons?|items?|elements?|files?|notifications?|messages?|emails?)\b', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "full"}, False, "llm_response"),
            # "what changed", "what's different", "compare the screens"
            # Guard: "compare" must be followed by screen/display context, not general comparison
            (re.compile(r'\b(what\s+changed|what\'?s?\s+different|did\s+(anything|something)\s+change)\b', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "full"}, False, "llm_response"),
            (re.compile(r'\bcompare\s+(the\s+)?(screens?|displays?|monitors?|windows?|images?|pictures?|photos?|side\s+by\s+side)\b', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "full"}, False, "llm_response"),
            
            # === VISION: SCROLL/DRAG ===
            # "scroll down to the footer", "scroll to Settings"
            # Guard: Must end at a clear UI target, not "scroll down to see more details" (conversational)
            (re.compile(r'\bscroll\s+(down|up)\s+to\s+(the\s+)?(footer|bottom|top|menu|section|panel|tab|button|link|header|sidebar|navigation)\b', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "current_mouse_screen"}, False, "llm_response"),
            (re.compile(r'\bscroll\s+to\s+(the\s+)?(footer|bottom|top|menu|section|panel|tab|button|link|header|sidebar|navigation|settings?)\b', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "current_mouse_screen"}, False, "llm_response"),
            # "drag the file to the trash", "drag X to Y"
            (re.compile(r'\bdrag\s+(the\s+)?(.+?)\s+(to|into|onto)\s+(the\s+)?(.+?)(?:\?|\.|$)', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "current_mouse_screen"}, False, "llm_response"),
            
            # === VISION: FORM/MENU INTERACTION ===
            # "fill in the form", "type hello in the search box"
            (re.compile(r'\b(fill\s+(in\s+)?(the\s+)?form|fill\s+out\s+(the\s+)?form)\b', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "current_mouse_screen"}, False, "llm_response"),
            (re.compile(r'\b(type|enter)\s+[\'"]?(\w+)[\'"]?\s+(in|into)\s+(the\s+)?(.+?)\s*(field|box|input|search|address|url|text|login|password|email|username|form|bar|area)\b', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "current_mouse_screen"}, False, "llm_response"),
            # "open the File menu", "go to Settings > General"
            (re.compile(r'\b(open\s+the)\s+(.+?)\s+(menu|dropdown|submenu)\b', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "current_mouse_screen"}, False, "llm_response"),
            # "what's on my other screen", "show me screen 2"
            (re.compile(r'\b(what\'?s?\s+on)\s+(my\s+)?(other|second|third)\s+(screen|monitor|display)\b', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "all"}, False, "llm_response"),
            # "what am I looking at"
            (re.compile(r'\bwhat\s+am\s+i\s+looking\s+at\b', re.IGNORECASE), 
             ActionType.SCREENSHOT_ANALYZE, "screenshot_analyzer", {"prompt": "__ORIGINAL_TEXT__", "region": "current_mouse_screen"}, False, "llm_response"),
            
            # === MERMAID / DIAGRAM VIEWER ===
            (re.compile(
                r'\b(?:open|show|launch)\b(?:\s+(?:the|a))?\s+'
                r'(?:mermaid(?:\s*js)?\s*(?:diagram\s*)?viewer|diagram\s*viewer|mermaid\s*editor)\b',
                re.IGNORECASE),
             ActionType.OPEN_WINDOW, "open_page", {"page": "diagram viewer"}, False, "done"),

            # === TICKET BOARD (deep-link via create_ticket open_board) ===
            (re.compile(
                r'^\s*(?:can\s+you\s+|could\s+you\s+|please\s+)?'
                r'(?:open|show|go\s+to|launch|bring\s+up)\s+(?:the\s+)?'
                r'(?:(local|jira|trello)\s+)?(.+?)\s+(?:ticket\s+)?board\b',
                re.IGNORECASE),
             ActionType.OPEN_WINDOW, "create_ticket",
             {"action": "open_board", "text": "__ORIGINAL_TEXT__", "board_name": "__BOARD_NAME_MATCH__", "source_provider": "__BOARD_SOURCE_MATCH__"}, False, "done"),

            # === AGENT CONVERSATIONS ===
            (re.compile(r'\b(clear|reset|wipe)\b.*\b(chat|history|conversation)\b', re.IGNORECASE), 
             ActionType.CLEAR_CHAT, "clear_agent_conversation", {"confirm": True}, False, "done"),
            (re.compile(
                r'^\s*(?:can\s+you\s+|could\s+you\s+|would\s+you\s+|please\s+)?'
                r'(?:(?:start|begin|create)\s+(?:a\s+)?(?:new|fresh)|(?:new|fresh))\s+'
                r'(?:agent(?:\s+conversation)?|chat|conversation)(?:\s+please)?\s*[.?!]?\s*$',
                re.IGNORECASE),
             ActionType.NEW_CHAT, "new_agent_conversation", {}, False, "done"),
            (re.compile(r'^(start\s+)?over\.?$', re.IGNORECASE), 
             ActionType.NEW_CHAT, "new_agent_conversation", {}, False, "done"),

            # === WORKFLOW CONTINUATION (must be explicit and short) ===
            # Prevents "Can you continue?" from being treated as generic conversation
            # when there is a waiting workflow run available.
            (re.compile(r'^(can\s+you\s+|could\s+you\s+|please\s+)?continue\.?$', re.IGNORECASE),
             ActionType.WORKFLOW_CONTINUE, "continue_workflow", {"user_input": ""}, False, "llm_response"),
            (re.compile(r'^(go\s+ahead|proceed|yes\s+proceed|looks\s+good(\s*,\s*continue)?|continue\s+please)\.?$', re.IGNORECASE),
             ActionType.WORKFLOW_CONTINUE, "continue_workflow", {"user_input": ""}, False, "llm_response"),
            
            # === EXIT ===
            (re.compile(r'^(?:(exit|quit)(?:\s+(?:the\s+)?(app|application|decisions))?|close\s+(?:the\s+)?(app|application|decisions))\.?$', re.IGNORECASE),
             ActionType.EXIT_APP, "exit_app", {"text": "__ORIGINAL_TEXT__"}, False, "llm_response"),
            
            # === OPEN WINDOW/APP (fast detection for common apps) ===
            # Before generic "bring up X" so sites are not treated as desktop apps.
            (re.compile(r'\b(?:open|bring\s+up)\s+gmail\.?$', re.IGNORECASE), 
             ActionType.OPEN_WINDOW, "open_window", {"app_name": "gmail", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            (re.compile(r'\b(?:open|bring\s+up)\s+my\s+gmail\.?$', re.IGNORECASE), 
             ActionType.OPEN_WINDOW, "open_window", {"app_name": "gmail", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            (re.compile(r'\b(?:open|bring\s+up)\s+youtube\.?$', re.IGNORECASE), 
             ActionType.OPEN_WINDOW, "open_window", {"app_name": "youtube", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            (re.compile(r'\b(?:open|bring\s+up)\s+(?:the\s+)?google(?:\.com)?\.?$', re.IGNORECASE), 
             ActionType.OPEN_WINDOW, "open_window", {"app_name": "google", "text": "__ORIGINAL_TEXT__"}, False, "done"),

            # === FOCUS / SWITCH APP (smart_open — always-on in tool retrieval) ===
            # Polite phrasing must not hit conversational_patterns ("can you ...") without these rows.
            # Note: no bare "switch to X" here — collides with mode_control ("switch to continuous", "switch to PTT").
            # "bring up" only for a short app/site name. Product surfaces are handled above.
            (re.compile(
                r'^\s*(?:can\s+you\s+|could\s+you\s+|would\s+you\s+|please\s+)?'
                r'(?:focus\s+(?:on\s+)?|activate\s+)'
                r'(.+?)(?:\s+please)?\s*[.?!]?\s*$',
                re.IGNORECASE),
             ActionType.OPEN_WINDOW, "smart_open",
             {"target": "__FOCUS_APP_NAME__", "text": "__FOCUS_APP_NAME__"}, False, "done"),
            (re.compile(
                r'^\s*(?:can\s+you\s+|could\s+you\s+|would\s+you\s+|please\s+)?'
                r'(?:switch|go|return)(?:\s+back)?\s+to\s+(?:the\s+)?'
                r'(brave(?:\s+browser)?|google\s+chrome|chrome|safari|firefox|cursor|codex|'
                r'terminal|finder|spotify|slack|notes|mail|messages)'
                r'(?:\s+please)?\s*[.?!]?\s*$',
                re.IGNORECASE),
             ActionType.OPEN_WINDOW, "smart_open",
             {"target": "__FOCUS_APP_NAME__", "text": "__FOCUS_APP_NAME__"}, False, "done"),
            (re.compile(
                r'^\s*(?:can\s+you\s+|could\s+you\s+|would\s+you\s+|please\s+)?'
                r'bring\s+up\s+(?:the\s+|a\s+|my\s+)?'
                r'(?!website\b|window\b|page\b|section\b|boards?\b|projects?\b|it\b|that\b)'
                r'([A-Za-z][\w.+-]{0,24}(?:\s+[A-Za-z][\w.+-]{0,24}){0,2})'
                r'(?:\s+please)?\s*[.?!]?\s*$',
                re.IGNORECASE),
             ActionType.OPEN_WINDOW, "smart_open",
             {"target": "__FOCUS_APP_NAME__", "text": "__FOCUS_APP_NAME__"}, False, "done"),
           
            # Twitter/X - extract app name from text
            (re.compile(r'\bopen\s+(twitter|x)\.?$', re.IGNORECASE), 
             ActionType.OPEN_WINDOW, "open_window", {"text": "__ORIGINAL_TEXT__"}, False, "done"),
            
            # === ORACLE/GLOBE CONTROL ===
            # Change oracle/globe forward - match "change oracle", "change globe", "next oracle", "next globe"
            (re.compile(r'\b(change|next)\s+(oracle|globe)\b', re.IGNORECASE), 
             ActionType.CHANGE_ORACLE, "oracle_globe", {"text": "__ORIGINAL_TEXT__"}, False, "done"),
            # Change oracle/globe backward - match "change previous oracle", "previous globe", "go back globe"
            (re.compile(r'\b(change\s+previous|previous|go\s+back)\s+(oracle|globe)\b', re.IGNORECASE), 
             ActionType.CHANGE_ORACLE, "oracle_globe", {"text": "__ORIGINAL_TEXT__"}, False, "done"),
            
            # === MOUSE ACTIONS (must come BEFORE mouse movement to avoid false matches) ===
            # "click", "click mouse", "left click"
            (re.compile(r'^(left\s+)?click(\s+mouse)?\.?$', re.IGNORECASE), 
             ActionType.MOUSE_ACTION, "mouse_actions", {"action": "click", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "right click", "right-click" - MUST come before mouse movement patterns
            (re.compile(r'\bright\s*[-]?click(\s+mouse)?\.?$', re.IGNORECASE), 
             ActionType.MOUSE_ACTION, "mouse_actions", {"action": "right_click", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "double click", "double-click"
            (re.compile(r'\bdouble\s*[-]?click(\s+mouse)?\.?$', re.IGNORECASE), 
             ActionType.MOUSE_ACTION, "mouse_actions", {"action": "double_click", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "scroll up", "scroll down"
            (re.compile(r'\bscroll\s+(up|down)\.?$', re.IGNORECASE), 
             ActionType.MOUSE_ACTION, "mouse_actions", {"action": "__SCROLL_MATCH__", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            
            # === WINDOW / APP → SCREEN (must beat mouse_movement "screen N" patterns) ===
            # Utterances that name a window/app must use real display-index geometry via
            # window_management → set_window_bounds, never mouse center guesses.
            (re.compile(
                r'\b(?:move|send|put|place)\s+(?:the\s+|my\s+)?'
                r'(?:window|app|application|terminal|codex|codecs|chrome|safari|finder|spotify|'
                r'notes|calculator|textedit|brave|slack|code|cursor|iterm|warp)\b'
                r'.{0,40}\b(?:to\s+|on\s+|onto\s+)?(?:the\s+)?'
                r'(?:(?:first|second|third|fourth|fifth|left|right|center|centre|primary)\s+)?'
                r'(?:screen|monitor|display)\b',
                re.IGNORECASE),
             ActionType.WINDOW_MOVE_TO_SCREEN, "window_management",
             {"action": "move_to_screen", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            (re.compile(
                r'\b(?:move|send|put|place)\s+'
                r'(?:(?:the|my)\s+)?'
                r'(?!(?:mouse|mask|mass|miles|mice|moss|cursor|pointer|the|my)\b)'
                r'([A-Za-z][\w.-]{2,40})'
                r'(?:\s+(?:window|app|application))?\s+'
                r'(?:to|on|onto)\s+(?:the\s+)?'
                r'(?:(?:first|second|third|fourth|fifth|\d+|one|two|three|four|five|left|right)\s+)?'
                r'(?:screen|monitor|display)\b',
                re.IGNORECASE),
             ActionType.WINDOW_MOVE_TO_SCREEN, "window_management",
             {"action": "move_to_screen", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            (re.compile(
                r'\b(?:move|send|put|place)\s+(?:the\s+|my\s+)?'
                r'(?:window|app|application)\s+'
                r'(?:to|on|onto)\s+(?:the\s+)?'
                r'(?:screen|monitor|display)\s*'
                r'(\d+|one|two|three|four|five|first|second|third|fourth|fifth)\b',
                re.IGNORECASE),
             ActionType.WINDOW_MOVE_TO_SCREEN, "window_management",
             {"action": "move_to_screen", "text": "__ORIGINAL_TEXT__"}, False, "done"),

            # === MOUSE MOVEMENT ===
            # "move mouse to screen X", "move to screen 1/2/3", "screen 1/2/3" - MUST come before "center" pattern
            # Guard: do NOT match when a window/app is the move subject (window_move_to_screen above).
            (re.compile(r'\b(move\s+)?(mouse\s+)?(to\s+)?screen\s+(\d+|one|two|three|four|five|six|seven|eight|nine|ten)\b', re.IGNORECASE), 
             ActionType.MOUSE_MOVEMENT, "mouse_movement", {"action": "move_to_screen", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "move to the third screen", "the second screen", "first monitor" - ordinal patterns
            (re.compile(r'\b(?:move\s+)?(?:(?:the|my)\s+)?(?:mouse|mask|mass|miles|mice|moss)\s+(?:to\s+)?(?:the\s+)?(?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth)\s+(?:screen|monitor|display)\b', re.IGNORECASE), 
             ActionType.MOUSE_MOVEMENT, "mouse_movement", {"action": "move_to_screen", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            (re.compile(r'\b(?:move|go)\s+(?:to\s+)?(?:the\s+)?(?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth)\s+(?:screen|monitor|display)\b', re.IGNORECASE), 
             ActionType.MOUSE_MOVEMENT, "mouse_movement", {"action": "move_to_screen", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "move mouse center", "move mouse to center", "center mouse"
            # "move mouse to the center of my screen", "can you move the mouse to the center"
            # Also handles STT artifacts like "move, move my mouse to the center"
            (re.compile(r'\b(?:can\s+you\s+)?move[\s,]+(?:the\s+|my\s+)?(?:mouse|mask\s+)?(?:to\s+)?(?:the\s+)?center\b', re.IGNORECASE), 
             ActionType.MOUSE_MOVEMENT, "mouse_movement", {"action": "move_center", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            (re.compile(r'\b(mouse|mask|mass|miles|mice|moss)\s+(?:to\s+)?(?:the\s+)?center\b', re.IGNORECASE), 
             ActionType.MOUSE_MOVEMENT, "mouse_movement", {"action": "move_center", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # Corner positions - REQUIRE "move" or "mouse" to be present (no accidental matches)
            # Handles STT errors (e.g., "mass" for "mouse", "miles" for "mouse")
            # "move mouse top right", "move to top right", "move the mouse to the top right"
            # EXPLICIT: Must have "move" or "mouse/mass/miles/mice/moss" 
            # FIXED: Made space after mouse optional and separate from the alternation
            (re.compile(r'\bmove\s+(the\s+)?(mouse|mask|mass|miles|mice|moss)(\s+)?(to\s+)?(the\s+)?top\s+right\b', re.IGNORECASE), 
             ActionType.MOUSE_MOVEMENT, "mouse_movement", {"action": "move_top_right", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            (re.compile(r'\b(mouse|mask|mass|miles|mice|moss)\s+(to\s+)?(the\s+)?top\s+right\b', re.IGNORECASE), 
             ActionType.MOUSE_MOVEMENT, "mouse_movement", {"action": "move_top_right", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "move mouse top left", "move to top left", "move the mouse to the top left"
            (re.compile(r'\bmove\s+(the\s+)?(mouse|mask|mass|miles|mice|moss)(\s+)?(to\s+)?(the\s+)?top\s+left\b', re.IGNORECASE), 
             ActionType.MOUSE_MOVEMENT, "mouse_movement", {"action": "move_top_left", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            (re.compile(r'\b(mouse|mask|mass|miles|mice|moss)\s+(to\s+)?(the\s+)?top\s+left\b', re.IGNORECASE), 
             ActionType.MOUSE_MOVEMENT, "mouse_movement", {"action": "move_top_left", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "move mouse bottom right", "move to bottom right", "move the mouse to the bottom right"
            (re.compile(r'\bmove\s+(the\s+)?(mouse|mask|mass|miles|mice|moss)(\s+)?(to\s+)?(the\s+)?bottom\s+right\b', re.IGNORECASE), 
             ActionType.MOUSE_MOVEMENT, "mouse_movement", {"action": "move_bottom_right", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            (re.compile(r'\b(mouse|mask|mass|miles|mice|moss)\s+(to\s+)?(the\s+)?bottom\s+right\b', re.IGNORECASE), 
             ActionType.MOUSE_MOVEMENT, "mouse_movement", {"action": "move_bottom_right", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "move mouse bottom left", "move to bottom left", "move the mouse to the bottom left"
            (re.compile(r'\bmove\s+(the\s+)?(mouse|mask|mass|miles|mice|moss)(\s+)?(to\s+)?(the\s+)?bottom\s+left\b', re.IGNORECASE), 
             ActionType.MOUSE_MOVEMENT, "mouse_movement", {"action": "move_bottom_left", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            (re.compile(r'\b(mouse|mask|mass|miles|mice|moss)\s+(to\s+)?(the\s+)?bottom\s+left\b', re.IGNORECASE), 
             ActionType.MOUSE_MOVEMENT, "mouse_movement", {"action": "move_bottom_left", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # Center-aligned positions - REQUIRE "move" or "mouse"
            # "move mouse top center", "move mouse to top center"
            (re.compile(r'\bmove\s+(the\s+)?(mouse\s+)?(to\s+)?(the\s+)?top\s+center\b', re.IGNORECASE), 
             ActionType.MOUSE_MOVEMENT, "mouse_movement", {"action": "move_top_center", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "move mouse bottom center", "move mouse to bottom center"
            (re.compile(r'\bmove\s+(the\s+)?(mouse\s+)?(to\s+)?(the\s+)?bottom\s+center\b', re.IGNORECASE), 
             ActionType.MOUSE_MOVEMENT, "mouse_movement", {"action": "move_bottom_center", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "move mouse left center", "move mouse to left center"
            (re.compile(r'\bmove\s+(the\s+)?(mouse\s+)?(to\s+)?(the\s+)?left\s+center\b', re.IGNORECASE), 
             ActionType.MOUSE_MOVEMENT, "mouse_movement", {"action": "move_left_center", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "move mouse right center", "move mouse to right center"
            (re.compile(r'\bmove\s+(the\s+)?(mouse\s+)?(to\s+)?(the\s+)?right\s+center\b', re.IGNORECASE), 
             ActionType.MOUSE_MOVEMENT, "mouse_movement", {"action": "move_right_center", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "move mouse middle left", "move mouse to middle left" - REQUIRE "move" or "mouse"
            (re.compile(r'\bmove\s+(the\s+)?(mouse\s+)?(to\s+)?(the\s+)?middle\s+left\b', re.IGNORECASE), 
             ActionType.MOUSE_MOVEMENT, "mouse_movement", {"action": "move_middle_left", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            (re.compile(r'\b(mouse|mask|mass|miles|mice|moss)\s+(to\s+)?(the\s+)?middle\s+left\b', re.IGNORECASE), 
             ActionType.MOUSE_MOVEMENT, "mouse_movement", {"action": "move_middle_left", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "move mouse middle right", "move mouse to middle right" - REQUIRE "move" or "mouse"
            (re.compile(r'\bmove\s+(the\s+)?(mouse\s+)?(to\s+)?(the\s+)?middle\s+right\b', re.IGNORECASE), 
             ActionType.MOUSE_MOVEMENT, "mouse_movement", {"action": "move_middle_right", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            (re.compile(r'\b(mouse|mask|mass|miles|mice|moss)\s+(to\s+)?(the\s+)?middle\s+right\b', re.IGNORECASE), 
             ActionType.MOUSE_MOVEMENT, "mouse_movement", {"action": "move_middle_right", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "move mouse top", "move mouse to top" - REQUIRE "move" or "mouse"
            # Use negative lookahead (?!\s+(left|right|center)) to avoid matching "top left", "top right"
            (re.compile(r'\bmove\s+(the\s+)?(mouse\s+)?(to\s+)?(the\s+)?top(?!\s+(left|right|center))\b', re.IGNORECASE), 
             ActionType.MOUSE_MOVEMENT, "mouse_movement", {"action": "move_top", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            (re.compile(r'\b(mouse|mask|mass|miles|mice|moss)\s+(to\s+)?(the\s+)?top(?!\s+(left|right|center))\b', re.IGNORECASE), 
             ActionType.MOUSE_MOVEMENT, "mouse_movement", {"action": "move_top", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "move mouse bottom", "move mouse to bottom" - REQUIRE "move" or "mouse"
            # Use negative lookahead (?!\s+(left|right|center)) to avoid matching "bottom left", "bottom right"
            (re.compile(r'\bmove\s+(the\s+)?(mouse\s+)?(to\s+)?(the\s+)?bottom(?!\s+(left|right|center))\b', re.IGNORECASE), 
             ActionType.MOUSE_MOVEMENT, "mouse_movement", {"action": "move_bottom", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            (re.compile(r'\b(mouse|mask|mass|miles|mice|moss)\s+(to\s+)?(the\s+)?bottom(?!\s+(left|right|center))\b', re.IGNORECASE), 
             ActionType.MOUSE_MOVEMENT, "mouse_movement", {"action": "move_bottom", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "move mouse far right", "move mouse to far right" - REQUIRE "move" or "mouse"
            (re.compile(r'\bmove\s+(the\s+)?(mouse\s+)?(to\s+)?(the\s+)?far\s+right\b', re.IGNORECASE), 
             ActionType.MOUSE_MOVEMENT, "mouse_movement", {"action": "move_right", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "move mouse far left", "move mouse to far left" - REQUIRE "move" or "mouse"
            (re.compile(r'\bmove\s+(the\s+)?(mouse\s+)?(to\s+)?(the\s+)?far\s+left\b', re.IGNORECASE), 
             ActionType.MOUSE_MOVEMENT, "mouse_movement", {"action": "move_left", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "move mouse left edge", "move mouse to right edge" - REQUIRE "move" or "mouse"
            (re.compile(r'\bmove\s+(the\s+)?(mouse\s+)?(to\s+)?(the\s+)?(left|right)\s*(edge|side)\b', re.IGNORECASE), 
             ActionType.MOUSE_MOVEMENT, "mouse_movement", {"action": "move", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "move mouse up", "move mouse down" - REQUIRE "move" or "mouse"
            # Use negative lookahead to prevent matching when followed by other direction words
            (re.compile(r'\bmove\s+(the\s+)?mouse\s+(up|down)(?!\s+(left|right|center|top|bottom|middle))\b', re.IGNORECASE), 
             ActionType.MOUSE_MOVEMENT, "mouse_movement", {"action": "move", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            (re.compile(r'\b(mouse|mask|mass|miles|mice|moss)\s+(up|down)(?!\s+(left|right|center|top|bottom|middle))\b', re.IGNORECASE), 
             ActionType.MOUSE_MOVEMENT, "mouse_movement", {"action": "move", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "move mouse left", "move mouse right" - REQUIRE "move" or "mouse", NOT followed by "click" or other direction words
            # CRITICAL: This must come LAST (after all corner patterns) to avoid matching "left" in "top left" or "right" in "top right"
            # The negative lookahead only checks what comes AFTER, not BEFORE, so we rely on pattern order and a safeguard check
            (re.compile(r'\bmove\s+(the\s+)?mouse\s+(to\s+)?(the\s+)?(left|right)(?!\s*(click|center|edge|side|top|bottom|middle))\b', re.IGNORECASE), 
             ActionType.MOUSE_MOVEMENT, "mouse_movement", {"action": "move", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            (re.compile(r'\b(mouse|mask|mass|miles|mice|moss)\s+(to\s+)?(the\s+)?(left|right)(?!\s*(click|center|edge|side|top|bottom|middle))\b', re.IGNORECASE), 
             ActionType.MOUSE_MOVEMENT, "mouse_movement", {"action": "move", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            
            # === KEYBOARD SHORTCUTS ===
            # "new tab", "open new tab"
            (re.compile(r'\b(new|open\s+new)\s+tab\.?$', re.IGNORECASE), 
             ActionType.KEYBOARD_SHORTCUT, "keyboard_shortcut", {"shortcut": "new_tab", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "close tab", "close window"
            (re.compile(r'\bclose\s+(tab|window)\.?$', re.IGNORECASE), 
             ActionType.KEYBOARD_SHORTCUT, "keyboard_shortcut", {"shortcut": "close", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "next tab", "previous tab"
            (re.compile(r'\b(next|previous)\s+tab\.?$', re.IGNORECASE), 
             ActionType.KEYBOARD_SHORTCUT, "keyboard_shortcut", {"shortcut": "__TAB_MATCH__", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "open spotlight", "spotlight"
            (re.compile(r'\b(open\s+)?spotlight\.?$', re.IGNORECASE), 
             ActionType.KEYBOARD_SHORTCUT, "keyboard_shortcut", {"shortcut": "spotlight", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "swap window", "swap windows", "next window", "other window", "cycle window", "switch window"
            (re.compile(r'\b(swap|next|other|cycle|switch)\s+window(s)?\.?$', re.IGNORECASE), 
             ActionType.KEYBOARD_SHORTCUT, "keyboard_shortcut", {"shortcut": "swap_window", "text": "__ORIGINAL_TEXT__"}, False, "done"),

            # A named browser action must focus that browser before sending the shortcut,
            # then return the user to the app they were working in.
            (re.compile(
                _polite
                + r'(?:reload|refresh)(?:\s+(?:the\s+)?(?:current\s+)?(?:page|tab))?'
                r'(?:\s+(?:in|on))?\s+(?:the\s+)?'
                r'(brave(?:\s+browser)?|google\s+chrome|chrome|safari|firefox)'
                r'(?:\s+please)?\s*[.?!]?\s*$',
                re.IGNORECASE,
            ),
             ActionType.MEDIA_CONTROL, "media_control",
             {"action": "refresh", "target_app": "__TARGET_APP_MATCH__", "restore_focus": True},
             False, "done"),
            
            # === MEDIA CONTROL ===
            # "play", "pause", "stop"
            (re.compile(r'^(play|pause|stop)\.?$', re.IGNORECASE), 
             ActionType.MEDIA_CONTROL, "media_control", {"action": "__MATCH_GROUP__", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "volume up", "volume down", "mute"
            (re.compile(r'\b(volume\s+(up|down)|mute)\.?$', re.IGNORECASE), 
             ActionType.MEDIA_CONTROL, "media_control", {"action": "__VOLUME_MATCH__", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "next track", "previous track"
            (re.compile(r'\b(next|previous)\s+track\.?$', re.IGNORECASE), 
             ActionType.MEDIA_CONTROL, "media_control", {"action": "__MATCH_GROUP__", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "refresh", "reload"
            (re.compile(r'^(refresh|reload)\.?$', re.IGNORECASE), 
             ActionType.MEDIA_CONTROL, "media_control", {"action": "refresh", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            
            # === CARET MOVEMENT ===
            # "up", "down", "left", "right" (arrow keys)
            (re.compile(r'^(up|down|left|right)\.?$', re.IGNORECASE), 
             ActionType.CARET_MOVEMENT, "caret_movement", {"direction": "__MATCH_GROUP__", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "page up", "page down"
            (re.compile(r'^page\s+(up|down)\.?$', re.IGNORECASE), 
             ActionType.CARET_MOVEMENT, "caret_movement", {"direction": "__PAGE_MATCH__", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "home", "end"
            (re.compile(r'^(home|end)\.?$', re.IGNORECASE), 
             ActionType.CARET_MOVEMENT, "caret_movement", {"direction": "__MATCH_GROUP__", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "delete forward"
            (re.compile(r'^delete\s+forward\.?$', re.IGNORECASE), 
             ActionType.CARET_MOVEMENT, "caret_movement", {"direction": "delete_forward", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            
            # === SPECIAL KEYS ===
            # "space", "spacebar", "space bar", "press the space bar"
            (re.compile(r'^(?:press\s+(?:the\s+)?)?(space\s*bar|spacebar|space)\.?$', re.IGNORECASE), 
             ActionType.SPECIAL_KEY, "special_key", {"key": "space", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "enter", "enter this", "press enter"
            (re.compile(r'^(press\s+)?(enter\s+this|enter)\.?$', re.IGNORECASE), 
             ActionType.SPECIAL_KEY, "special_key", {"key": "enter", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "tab", "press tab"
            (re.compile(r'^(press\s+)?tab\.?$', re.IGNORECASE), 
             ActionType.SPECIAL_KEY, "special_key", {"key": "tab", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "escape", "esc", "cancel", "press escape"
            (re.compile(r'^(press\s+)?(escape|esc|cancel)\.?$', re.IGNORECASE), 
             ActionType.SPECIAL_KEY, "special_key", {"key": "escape", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "alt", "press alt"
            (re.compile(r'^(press\s+)?alt\.?$', re.IGNORECASE), 
             ActionType.SPECIAL_KEY, "special_key", {"key": "alt", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "control", "ctrl", "press control"
            (re.compile(r'^(press\s+)?(control|ctrl)\.?$', re.IGNORECASE), 
             ActionType.SPECIAL_KEY, "special_key", {"key": "control", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "command", "cmd", "press command"
            (re.compile(r'^(press\s+)?(command|cmd)\.?$', re.IGNORECASE), 
             ActionType.SPECIAL_KEY, "special_key", {"key": "command", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            
            # === FUNCTION KEYS ===
            # "press F1" through "press F12"
            (re.compile(r'^press\s+f(\d{1,2})\.?$', re.IGNORECASE), 
             ActionType.FUNCTION_KEY, "function_key", {"key": "__FKEY_MATCH__", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "F1" through "F12" (standalone)
            (re.compile(r'^f(\d{1,2})\.?$', re.IGNORECASE), 
             ActionType.FUNCTION_KEY, "function_key", {"key": "__FKEY_MATCH__", "text": "__ORIGINAL_TEXT__"}, False, "done"),
            
            # === SAVE AUDIO ===
            # Explicit clipboard narration requests, including polite wording,
            # format, destination, and "entire clipboard" variants.
            (re.compile(
                r'^(?:(?:can|could|would)\s+you\s+)?save\s+(?:the\s+)?(?:entire\s+)?clipboard\s+'
                r'(?:to|as)\s+(?:an?\s+)?audio(?:\s+file)?'
                r'(?:\s+as\s+(?:an?\s+)?(?:mp3|wav))?'
                r'(?:\s+(?:in|into|to)\s+(?:my\s+)?(?:downloads?|desktop)(?:\s+folder)?)?[?.]?$',
                re.IGNORECASE,
            ),
             ActionType.SAVE_AUDIO, "save_audio", {"text": "__ORIGINAL_TEXT__"}, False, "done"),
            # "save this as audio", "save as audio"
            (re.compile(r'\bsave\s+(this\s+)?as\s+audio\.?$', re.IGNORECASE), 
             ActionType.SAVE_AUDIO, "save_audio", {"text": "__ORIGINAL_TEXT__"}, False, "done"),
        ]
        
        # Conversational indicators (should NOT trigger tools)
        self.conversational_patterns = [
            re.compile(r'\b(what|how|why|when|where|who)\b.*\?', re.IGNORECASE),
            re.compile(r'^(tell me|can you|could you|would you)\b', re.IGNORECASE),
            re.compile(r'\b(story|joke|explain\s+how|explain\s+why)\b', re.IGNORECASE),
            re.compile(r'\b(think|opinion|believe|feel)\b.*\b(about|of)\b', re.IGNORECASE),
            re.compile(r'^(what|how|why|who)\s+(is|are|was|were|do|does|did)\b', re.IGNORECASE),
        ]
        
        # Context reference patterns (needs chat history)
        # Guard: Must not catch commands like "next tab", "next track", "next window"
        self.context_reference_patterns = [
            re.compile(r'\b(that|it|this)\b.*\b(list|content|text|result|answer)\b', re.IGNORECASE),
            re.compile(r'\b(what do you think|what about|how about)\b', re.IGNORECASE),
            re.compile(r'^(and|also|now|then)\b', re.IGNORECASE),
            # "next" only needs context if NOT followed by tab/track/window/screen/monitor
            re.compile(r'^next\b(?!\s*(tab|track|window|screen|monitor|page|item|song|chapter|step))', re.IGNORECASE),
        ]

    def _extract_document_input_path(self, text: str) -> Optional[str]:
        """Extract an explicit markdown-like source path from the request."""
        path_patterns = [
            r'(?P<path>(?:~/|/)?(?:[\w.\- ]+/)*[\w.\- ]+\.(?:md|markdown|txt|docx?|rtf))',
            r'(?P<path>`[^`]+\.(?:md|markdown|txt|docx?|rtf)`)',
            r'(?P<path>"[^"]+\.(?:md|markdown|txt|docx?|rtf)")',
            r"(?P<path>'[^']+\.(?:md|markdown|txt|docx?|rtf)')",
        ]
        for pattern in path_patterns:
            match = re.search(pattern, text, re.IGNORECASE)
            if not match:
                continue
            raw_path = match.group("path").strip().strip("`\"'")
            raw_path = re.sub(
                r'^(?:convert|turn|export|save|make|create)\s+',
                '',
                raw_path,
                flags=re.IGNORECASE,
            )
            if raw_path:
                return raw_path
        return None

    def _extract_recent_document_file(self) -> Optional[str]:
        """Return the latest dropped document file if available."""
        try:
            import json
            storage_file = os.path.join(
                os.path.expanduser("~"),
                ".decisions",
                "dropped_files",
                "current_files.json",
            )
            if not os.path.exists(storage_file):
                return None

            with open(storage_file, "r") as f:
                data = json.load(f)

            doc_extensions = {".md", ".markdown", ".txt", ".docx", ".rtf"}

            def _is_doc_like(path: str) -> bool:
                return os.path.splitext(path)[1].lower() in doc_extensions

            candidates = data.get("document_files", [])
            if not candidates:
                candidates = data.get("files", [])
            candidates = [p for p in candidates if os.path.isfile(p) and _is_doc_like(p)]
            if not candidates:
                return None

            file_timestamps = data.get("file_timestamps", {})
            candidates.sort(key=lambda p: file_timestamps.get(p, 0), reverse=True)
            return candidates[0]
        except Exception as e:
            logger.debug("FastActionDetector: Could not read recent dropped document file: %s", e)
            return None
    
    @staticmethod
    def _detect_media_playback_action(text: str) -> Optional[DetectedAction]:
        """Recognize natural spoken/typed Spotify, Apple Music, and volume controls."""
        raw = " ".join(str(text or "").split())
        if not raw or len(raw) > 140:
            return None
        low = raw.lower()
        # Never hijack workflow/recording/action/code commands
        if re.search(
            r"\b(?:workflow|build|server|recording|action|timer|thread|ticket|deploy|test|dev|development|script|code|video|movie|game|youtube|netflix)\b",
            low,
        ):
            return None

        target_app = "Spotify" if "spotify" in low else ("Music" if "apple music" in low else "")
        filler = r"(?:(?:okay|ok|hey|oracle|so|well|please|uh|um|it'?s\s+not\s+playing|that'?s\s+not\s+playing)[,.!?]*\s+)*"
        req = r"(?:(?:can|could|would)\s+you\s+)?(?:please\s+)?"
        music_obj = r"(?:(?:the|my|some)\s+)?(?:spotify|apple\s+music|music|song|track|audio|playback)"
        tail = r"(?:\s+(?:on\s+)?(?:my\s+)?(?:mac|macbook|computer|machine|laptop|spotify|apple\s+music))?(?:\s+(?:right\s+now|now|please|for\s+me))*[.!?]*$"

        # 1. Exact / max / min / half volume commands (system, Spotify, Apple Music, or agent voice)
        has_volume_word = bool(
            re.search(r"\b(?:volume|sound|audio|loud(?:er|ness|est)?|quiet(?:er)?|softer|mute|unmute|spotify|apple\s+music|music)\b", low)
        )
        if has_volume_word:
            from distr.core.agent.tools.media.media_control import _extract_volume_level, _extract_volume_target

            vol_target = _extract_volume_target("", target_app, raw)
            # "What's my volume?" / "Check the volume"
            if re.search(rf"^{filler}{req}(?:what(?:'s|\s+is)\s+(?:the\s+|my\s+)?(?:current\s+)?(?:mac\s+|machine\s+|computer\s+|spotify\s+|music\s+)?volume(?:\s+at)?|check\s+(?:the\s+|my\s+)?volume){tail}", low):
                return DetectedAction(
                    action_type=ActionType.MEDIA_CONTROL,
                    tool_name="media_control",
                    tool_args={"action": "get_volume", "text": raw, **({"volume_target": vol_target} if vol_target != "music_auto" else {})},
                    needs_copy_first=False,
                    response_type="done",
                    confidence=0.97,
                    original_text=raw,
                )

            # "Unmute ..." vs "Mute ..."
            if re.fullmatch(rf"^{filler}{req}unmute(?:\s+(?:the\s+|my\s+)?(?:mac|macbook|computer|machine|system|audio|sound|volume|music|spotify|apple\s+music))?{tail}", low):
                args: dict[str, Any] = {"action": "unmute", "text": raw}
                if vol_target != "music_auto":
                    args["volume_target"] = vol_target
                return DetectedAction(
                    action_type=ActionType.MEDIA_CONTROL,
                    tool_name="media_control",
                    tool_args=args,
                    needs_copy_first=False,
                    response_type="done",
                    confidence=0.98,
                    original_text=raw,
                )
            if re.fullmatch(rf"^{filler}{req}mute(?:\s+(?:the\s+|my\s+)?(?:mac|macbook|computer|machine|system|audio|sound|volume|music|spotify|apple\s+music))?{tail}", low):
                args = {"action": "mute", "text": raw}
                if vol_target != "music_auto":
                    args["volume_target"] = vol_target
                return DetectedAction(
                    action_type=ActionType.MEDIA_CONTROL,
                    tool_name="media_control",
                    tool_args=args,
                    needs_copy_first=False,
                    response_type="done",
                    confidence=0.98,
                    original_text=raw,
                )

            # Explicit volume level / max / min / half (e.g., "Can you make the volume max out?",
            # "Can you increase the volume so that it's max on my Mac?", "Set Spotify volume to 40%",
            # "Turn the music down to 30%", "Max out the volume", "Half volume")
            level = _extract_volume_level(low)
            if level is not None and re.search(
                r"\b(?:volume|sound|audio|music|spotify|apple\s+music|loudest)\b",
                low,
            ):
                if re.search(
                    r"\b(?:set|make|turn|put|crank|increase|raise|boost|lower|decrease|drop|bring|max|maximum|full|half|min|minimum|volume)\b",
                    low,
                ):
                    args = {"action": "set_volume", "level": level, "text": raw}
                    if vol_target != "music_auto":
                        args["volume_target"] = vol_target
                    if target_app:
                        args["target_app"] = target_app
                    return DetectedAction(
                        action_type=ActionType.MEDIA_CONTROL,
                        tool_name="media_control",
                        tool_args=args,
                        needs_copy_first=False,
                        response_type="done",
                        confidence=0.98,
                        original_text=raw,
                    )

            # Relative volume up/down with Mac / computer / machine / music / Spotify
            vol_subject = r"(?:(?:the|my|your)\s+)?(?:(?:mac|macbook|computer|machine|laptop|system|spotify|apple\s+music|music|voice|speech)\s+)?(?:volume|sound|audio|music|spotify|apple\s+music|it)"
            if re.fullmatch(
                rf"^{filler}{req}(?:(?:turn|crank|bump|put)\s+{vol_subject}\s+up|(?:turn|bump)\s+up\s+{vol_subject}|(?:increase|raise|boost)\s+{vol_subject}|make\s+(?:the\s+|my\s+)?(?:volume|music|spotify|sound|it)\s+louder|volume\s+up|louder){tail}",
                low,
            ):
                args = {"action": "volume_up", "text": raw}
                if vol_target != "music_auto":
                    args["volume_target"] = vol_target
                if target_app:
                    args["target_app"] = target_app
                return DetectedAction(
                    action_type=ActionType.MEDIA_CONTROL,
                    tool_name="media_control",
                    tool_args=args,
                    needs_copy_first=False,
                    response_type="done",
                    confidence=0.97,
                    original_text=raw,
                )
            if re.fullmatch(
                rf"^{filler}{req}(?:(?:turn|drop|bring|put)\s+{vol_subject}\s+down|(?:turn|bring)\s+down\s+{vol_subject}|(?:decrease|lower|reduce)\s+{vol_subject}|make\s+(?:the\s+|my\s+)?(?:volume|music|spotify|sound|it)\s+(?:quieter|softer|lower)|volume\s+down|quieter|softer){tail}",
                low,
            ):
                args = {"action": "volume_down", "text": raw}
                if vol_target != "music_auto":
                    args["volume_target"] = vol_target
                if target_app:
                    args["target_app"] = target_app
                return DetectedAction(
                    action_type=ActionType.MEDIA_CONTROL,
                    tool_name="media_control",
                    tool_args=args,
                    needs_copy_first=False,
                    response_type="done",
                    confidence=0.97,
                    original_text=raw,
                )

        patterns: tuple[tuple[str, str], ...] = (
            # "What song is playing?" / "What's playing on Spotify?"
            ("now_playing", rf"^{filler}{req}(?:what(?:'s|\s+is)\s+(?:currently\s+)?playing|what\s+(?:song|track)\s+is\s+(?:this|playing)){tail}"),
            # "Can you pause the music?", "Pause Spotify", "Pause"
            ("pause", rf"^{filler}{req}(?:pause(?:\s*,\s*pause)*)(?:\s+{music_obj})?{tail}"),
            # "Stop the music", "Stop Spotify", "Turn off Spotify", "Stop playing music"
            ("stop", rf"^{filler}{req}(?:stop(?:\s+playing)?|turn\s+off)\s+{music_obj}{tail}"),
            # "Play Spotify", "It's not playing. Play Spotify.", "Can you play, play, play Spotify?", "Resume music"
            ("play", rf"^{filler}{req}(?:(?:play|resume|unpause|start)(?:\s*,\s*(?:play|resume|unpause|start))*)\s+{music_obj}{tail}"),
            # "Resume", "Unpause"
            ("play", rf"^{filler}{req}(?:resume|unpause){tail}"),
            # "Next song", "Skip this track", "Skip song on Spotify"
            ("next_track", rf"^{filler}{req}(?:(?:next|skip)(?:\s+(?:this|the))?\s+(?:song|track)|skip\s+(?:this|it)|next\s+on\s+spotify){tail}"),
            # "Previous song", "Last track", "Go back a song"
            ("previous_track", rf"^{filler}{req}(?:(?:previous|last)\s+(?:song|track)|go\s+back\s+(?:a\s+)?(?:song|track)){tail}"),
        )
        for action_name, pat in patterns:
            if re.fullmatch(pat, low):
                args = {"action": action_name, "text": raw}
                if target_app:
                    args["target_app"] = target_app
                return DetectedAction(
                    action_type=ActionType.MEDIA_CONTROL,
                    tool_name="media_control",
                    tool_args=args,
                    needs_copy_first=False,
                    response_type="done",
                    confidence=0.97,
                    original_text=raw,
                )
        return None

    @staticmethod
    def _detect_machine_control_action(text: str) -> Optional[DetectedAction]:
        """Recognize clear Mac hardware/OS commands (brightness, dark mode, battery, disk, lock/sleep)."""
        raw = " ".join(str(text or "").split())
        if not raw or len(raw) > 120:
            return None
        low = raw.lower()
        if re.search(r"\b(?:workflow|ticket|thread|git|code|repo|website|web\s*ui|css|theme\s+file)\b", low):
            return None

        filler = r"(?:(?:okay|ok|hey|oracle|please)[,.!?]*\s+)*"
        req = r"(?:(?:can|could|would)\s+you\s+)?(?:please\s+)?"
        tail = r"(?:\s+(?:on\s+)?(?:my\s+)?(?:mac|macbook|computer|machine|laptop))?(?:\s+(?:right\s+now|now|please|for\s+me))*[.!?]*$"

        from distr.core.agent.tools.system.machine_control import _extract_level

        # Brightness
        if re.search(r"\b(?:brightness|dim\s+the\s+screen|brighten\s+the\s+screen|screen\s+(?:brighter|dimmer))\b", low):
            if re.search(r"\b(?:what(?:'s|\s+is)|check|current)\b", low):
                act, lvl = "get_brightness", None
            else:
                lvl = _extract_level(low)
                if lvl is not None:
                    act = "set_brightness"
                elif re.search(r"\b(?:down|dim|dimmer|darker|lower|decrease)\b", low):
                    act = "brightness_down"
                else:
                    act = "brightness_up"
            args: dict[str, Any] = {"action": act, "text": raw}
            if lvl is not None:
                args["level"] = lvl
            return DetectedAction(
                action_type=ActionType.MACHINE_CONTROL,
                tool_name="machine_control",
                tool_args=args,
                needs_copy_first=False,
                response_type="done",
                confidence=0.96,
                original_text=raw,
            )

        # Dark / Light mode
        if re.fullmatch(rf"^{filler}{req}(?:turn\s+on|enable|switch\s+to)\s+dark\s+mode{tail}", low):
            return DetectedAction(ActionType.MACHINE_CONTROL, "machine_control", {"action": "dark_mode_on", "text": raw}, False, "done", 0.97, raw)
        if re.fullmatch(rf"^{filler}{req}(?:(?:turn\s+off|disable)\s+dark\s+mode|(?:turn\s+on|enable|switch\s+to)\s+light\s+mode){tail}", low):
            return DetectedAction(ActionType.MACHINE_CONTROL, "machine_control", {"action": "dark_mode_off", "text": raw}, False, "done", 0.97, raw)
        if re.fullmatch(rf"^{filler}{req}toggle\s+dark\s+mode{tail}", low):
            return DetectedAction(ActionType.MACHINE_CONTROL, "machine_control", {"action": "dark_mode_toggle", "text": raw}, False, "done", 0.97, raw)

        # Battery / disk space
        if re.fullmatch(rf"^{filler}{req}(?:what(?:'s|\s+is)\s+(?:my\s+|the\s+)?battery(?:\s+(?:at|level|percentage|status))?|how\s+much\s+battery(?:\s+do\s+i\s+have(?:\s+left)?)?|check\s+(?:my\s+|the\s+)?battery){tail}", low):
            return DetectedAction(ActionType.MACHINE_CONTROL, "machine_control", {"action": "battery", "text": raw}, False, "done", 0.96, raw)
        if re.fullmatch(rf"^{filler}{req}(?:how\s+much\s+(?:disk\s+space|storage|free\s+space)(?:\s+(?:do\s+i\s+have(?:\s+left)?|is\s+left))?|check\s+(?:my\s+)?(?:disk\s+space|storage)){tail}", low):
            return DetectedAction(ActionType.MACHINE_CONTROL, "machine_control", {"action": "disk_space", "text": raw}, False, "done", 0.95, raw)
        if re.fullmatch(rf"^{filler}{req}(?:check\s+(?:my\s+)?(?:wi-?fi)|is\s+(?:my\s+)?wi-?fi\s+on){tail}", low):
            return DetectedAction(ActionType.MACHINE_CONTROL, "machine_control", {"action": "wifi_status", "text": raw}, False, "done", 0.95, raw)
        if re.fullmatch(rf"^{filler}{req}(?:turn\s+on|enable)\s+(?:my\s+)?wi-?fi{tail}", low):
            return DetectedAction(ActionType.MACHINE_CONTROL, "machine_control", {"action": "wifi_on", "text": raw}, False, "done", 0.96, raw)
        if re.fullmatch(rf"^{filler}{req}(?:turn\s+off|disable)\s+(?:my\s+)?wi-?fi{tail}", low):
            return DetectedAction(ActionType.MACHINE_CONTROL, "machine_control", {"action": "wifi_off", "text": raw}, False, "done", 0.96, raw)

        # Lock screen / Sleep display
        if re.fullmatch(rf"^{filler}{req}lock\s+(?:my\s+|the\s+)?(?:screen|mac|macbook|computer|machine){tail}", low):
            return DetectedAction(ActionType.MACHINE_CONTROL, "machine_control", {"action": "lock_screen", "text": raw}, False, "done", 0.97, raw)
        if re.fullmatch(rf"^{filler}{req}(?:put\s+(?:the\s+|my\s+)?(?:display|screen)\s+to\s+sleep|sleep\s+(?:the\s+|my\s+)?(?:display|screen)|turn\s+off\s+(?:the\s+|my\s+)?(?:display|screen)){tail}", low):
            return DetectedAction(ActionType.MACHINE_CONTROL, "machine_control", {"action": "sleep_display", "text": raw}, False, "done", 0.96, raw)

        return None

    def _detect_type_and_enter_action(self, text: str) -> Optional[DetectedAction]:
        """Handle atomic 'type/dictate <text|from clipboard|last dictation> and press enter'."""
        raw = (text or "").strip()
        if not raw:
            return None
        lead = r"^\s*(?:(?:can|could|would)\s+you\s+|please\s+)?"
        enter_tail = r"(?:,?\s*(?:and\s+(?:then\s+)?|then\s+)(?:(?:press|hit|tap)\s+(?:the\s+)?(?:enter|return)(?:\s+key)?|enter))\s*[.!?]*$"

        if re.match(
            rf"{lead}(?:type|dictate)(?:\s+out)?\s+from\s+(?:the\s+|my\s+)?clipboard{enter_tail}",
            raw,
            re.IGNORECASE,
        ):
            return DetectedAction(
                action_type=ActionType.TYPE_TEXT,
                tool_name="type_text",
                tool_args={"source": "clipboard", "press_enter": True},
                needs_copy_first=False,
                response_type="done",
                confidence=0.97,
                original_text=raw,
            )

        if re.match(
            rf"{lead}(?:paste|type|insert)[\s,.:;-]+(?:(?:the|my|at)[\s,.:;-]+)?(?:last|latest|previous|lost)[\s,.:;-]+dictation{enter_tail}",
            raw,
            re.IGNORECASE,
        ):
            return DetectedAction(
                action_type=ActionType.TYPE_TEXT,
                tool_name="type_text",
                tool_args={"source": "last_dictation", "press_enter": True},
                needs_copy_first=False,
                response_type="done",
                confidence=0.97,
                original_text=raw,
            )

        for quote_pat in (
            rf'{lead}(?:type|dictate)(?:\s+out)?\s+["\u201c]([^"\u201d\n]+)["\u201d]{enter_tail}',
            rf"{lead}(?:type|dictate)(?:\s+out)?\s+'([^'\n]+)'{enter_tail}",
        ):
            match = re.match(quote_pat, raw, re.IGNORECASE)
            if match and match.group(1).strip():
                return DetectedAction(
                    action_type=ActionType.TYPE_TEXT,
                    tool_name="type_text",
                    tool_args={"text": match.group(1), "press_enter": True},
                    needs_copy_first=False,
                    response_type="done",
                    confidence=0.97,
                    original_text=raw,
                )

        unquoted_match = re.match(
            rf"{lead}(?:type|dictate)(?:\s+out)?\s+"
            r"(?!of\b|your\b|a\s|an\s|the\s+\w{4,}|from\s+(?:the\s+|my\s+)?clipboard\b)"
            rf"(.+?){enter_tail}",
            raw,
            re.IGNORECASE,
        )
        if unquoted_match:
            payload = unquoted_match.group(1).strip()
            if (
                payload
                and len(payload) <= 60
                and not re.search(rf"\b(?:and|then)\s+(?:{_IMPERATIVE_ACTION_VERBS})\b", payload, re.IGNORECASE)
            ):
                return DetectedAction(
                    action_type=ActionType.TYPE_TEXT,
                    tool_name="type_text",
                    tool_args={"text": payload, "press_enter": True},
                    needs_copy_first=False,
                    response_type="done",
                    confidence=0.95,
                    original_text=raw,
                )

        return None

    def detect(self, text: str, has_recent_clipboard_context: bool = False) -> DetectedAction:
        """
        Detect action from user input text.
        
        Args:
            text: User's spoken/typed input
            has_recent_clipboard_context: Whether clipboard content is in recent chat history
            
        Returns:
            DetectedAction with tool info or UNKNOWN if LLM needed
        """
        text = text.strip()
        text_lower = text.lower()
        
        logger.debug(f"FastActionDetector: Analyzing '{text}'")

        if requested_input_mode(text):
            return DetectedAction(
                action_type=ActionType.CHANGE_MODE,
                tool_name="mode_control",
                tool_args={"text": text},
                needs_copy_first=False,
                response_type="done",
                confidence=0.98,
                original_text=text,
            )

        from distr.core.agent.tool_intents import is_non_imperative_or_meta_utterance

        # REFLECTIVE / HYPOTHETICAL / META-TALK GUARD:
        # Never hijack personal reflection, hypotheticals ("if I ask you to..."),
        # negations ("don't actually search the web"), or complaints about prior
        # turns with deterministic auto-execution. Let the LLM understand intent.
        if is_non_imperative_or_meta_utterance(text):
            logger.info("FastActionDetector: Non-imperative/meta utterance, routing to LLM: '%s'", text[:80])
            return DetectedAction(
                action_type=ActionType.UNKNOWN,
                tool_name="",
                tool_args={},
                needs_copy_first=False,
                response_type="llm_response",
                confidence=0.0,
                original_text=text,
            )

        type_and_enter = self._detect_type_and_enter_action(text)
        if type_and_enter is not None:
            return type_and_enter

        if has_multiple_imperative_actions(text):
            logger.info("FastActionDetector: Multi-action request detected, routing to LLM: '%s'", text[:80])
            return DetectedAction(
                action_type=ActionType.UNKNOWN,
                tool_name="",
                tool_args={},
                needs_copy_first=False,
                response_type="llm_response",
                confidence=0.0,
                original_text=text,
            )

        media_action = self._detect_media_playback_action(text)
        if media_action is not None:
            return media_action

        machine_action = self._detect_machine_control_action(text)
        if machine_action is not None:
            return machine_action

        # Long multi-sentence monologues (3+ sentences or >35 words) are almost never
        # single-reflex fast commands unless explicitly typing/dictating, targeting Cursor,
        # or starting immediately with a direct screenshot command.
        sentence_count = len([s for s in re.split(r"[.!?]+", text) if s.strip()])
        is_explicit_dictate = bool(re.match(r"^\s*(?:please\s+)?(?:type|dictate|write\s+out)\b", text_lower))
        is_explicit_cursor = bool(re.search(r"\b(?:can\s+you\s+)?tell\s+cursor\b", text_lower))
        is_leading_screenshot = bool(
            re.match(
                r"^\s*(?:(?:okay|ok|hey|please)[,!\s]+)*(?:(?:can|could|would)\s+you\s+)?(?:please\s+)?"
                r"(?:take\s+a\s+screenshot|(?:give|send|show)\s+(?:me\s+)?a?\s*screenshot)\b",
                text_lower,
            )
        )
        if (
            (sentence_count >= 3 or len(text.split()) > 35)
            and not is_explicit_dictate
            and not is_explicit_cursor
            and not is_leading_screenshot
        ):
            logger.info("FastActionDetector: Long/multi-sentence utterance (%d words, %d sentences), routing to LLM", len(text.split()), sentence_count)
            return DetectedAction(
                action_type=ActionType.UNKNOWN,
                tool_name="",
                tool_args={},
                needs_copy_first=False,
                response_type="llm_response",
                confidence=0.0,
                original_text=text,
            )

        if self.PROJECT_LIFECYCLE_PATTERN.search(text):
            return DetectedAction(
                action_type=ActionType.PROJECT_LIFECYCLE,
                tool_name="start_project",
                tool_args={"text": text},
                needs_copy_first=False,
                response_type="done",
                confidence=0.98,
                original_text=text,
            )
        
        # COMPOUND SENTENCE CHECK: If the text contains multiple sentences/clauses
        # and mixes conversational content with commands, route to LLM so it can
        # handle both parts (e.g. "What's your favorite color? And also take a screenshot")
        # Bug 2026-10-22: long instructions that hand work to a Development thread
        # ("put it in the decisions thread ... create an MD file in my downloads")
        # fast-matched file_operations(list downloads). Let the LLM route them.
        try:
            from distr.core.workflow.oracle_thread_handoff import mentions_development_thread
            _dev_thread = mentions_development_thread(text)
        except Exception:
            _dev_thread = False
        if _dev_thread or self._is_compound_with_conversation(text_lower):
            logger.info(f"FastActionDetector: Compound sentence with conversational content, routing to LLM: '{text[:80]}'")
            return DetectedAction(
                action_type=ActionType.UNKNOWN,
                tool_name="",
                tool_args={},
                needs_copy_first=False,
                response_type="llm_response",
                confidence=0.0,
                original_text=text
            )
        
        # CRITICAL: Check for specific commands FIRST before conversational/context checks
        # This ensures these commands are always detected, even if they contain conversational words
        cursor_ticket_pattern = re.compile(r'\b(can\s+you\s+)?tell\s+cursor\b', re.IGNORECASE)
        # Analysis patterns: "see my screen", "look at my screen", "analyze the screen"
        # (never match first-person habit statements like "I look at my screen for hours")
        screenshot_analysis_pattern = re.compile(
            r'\b(can\s+you\s+)?(see|look\s+at|analyze|check|examine)\b.*?(my\s+)?(screen|display|monitor|screens)\b',
            re.IGNORECASE,
        )
        first_person_screen_habit = re.compile(
            r'\bi\s+(?:often\s+|sometimes\s+|usually\s+|always\s+)?(?:look\s+at|stare\s+at|see)\s+(?:my|the)\s+(?:screen|display|monitor)\b',
            re.IGNORECASE,
        )
        # Direct send patterns: "give me a screenshot", "send me a screenshot", "screenshot of screen 1"
        screenshot_direct_pattern = re.compile(
            r'\b(give|send|show)\s+(me\s+)?a?\s*screenshot\b|\bscreenshot\s+(of\s+)?screen\s+\d+\b|(?<!me to )\btake\s+a\s+(screenshot|picture)\b',
            re.IGNORECASE,
        )
        # "why is this not working" / "what's wrong with this" / "why isn't this loading" — visual debugging
        screenshot_debug_pattern = re.compile(r'\b(why\s+is\s+(this|that|it)\s+not\s+working|what\'?s?\s+wrong\s+with\s+(this|that|it)|why\s+isn\'?t\s+(this|that|it)\s+loading)\b', re.IGNORECASE)
        # "what do you see", "what's on the screen", "describe the screen"
        screenshot_question_pattern = re.compile(r'\b(what\s+do\s+you\s+see|what\'?s?\s+on\s+(the\s+)?screen|describe\s+(the\s+)?screen|what\'?s?\s+on\s+my\s+screen)\b', re.IGNORECASE)
        
        # Mouse-to-element patterns: "move mouse to the end of...", "move cursor to the X button", etc.
        # These need vision (screenshot_analyzer) and must skip conversational/context checks
        mouse_to_element_pattern = re.compile(r'\b(move|put)\s+(?:(?:the|my)\s+)?(?:mouse|mask|cursor|pointer)\s+(?:to|over|towards)\b', re.IGNORECASE)
        # Anchored imperative web_search fast-path ONLY:
        # Only match short, direct imperative search commands at the start of the utterance
        # and extract the clean search query (never dump a full conversational paragraph into Google).
        web_research_pattern = re.compile(
            r"^\s*(?:(?:okay|ok|hey|oracle|please)[,.!?\s]+)*"
            r"(?:(?:can|could|would)\s+you\s+)?(?:please\s+)?(?:go\s+)?"
            r"(?:"
            r"search\s+(?:the\s+)?web(?:\s+for)?|"
            r"google(?:\s+for)?|"
            r"look\s+up|"
            r"find\s+online(?:\s+for)?|"
            r"do\s+some\s+research\s+(?:on|about)|"
            r"research(?:\s+this|\s+that|\s+on)?"
            r")\s+(.+?)\s*[.!?]*$",
            re.IGNORECASE,
        )
        local_research_exclusion = re.compile(
            r'\b(in|from|on)\s+(this|the)\s+(codebase|repo|repository|project|folder|files?)\b',
            re.IGNORECASE,
        )
        
        if cursor_ticket_pattern.search(text):
            # This is a cursor ticket command - skip conversational/context checks and go straight to pattern matching
            logger.debug(f"FastActionDetector: Detected 'tell cursor' command, skipping conversational/context checks")
        elif screenshot_direct_pattern.search(text):
            # Direct screenshot request — execute immediately even when extra context follows.
            logger.info(f"FastActionDetector: Detected DIRECT screenshot command: '{text}'")
            return self._screenshot_fast_action(text)
        elif screenshot_analysis_pattern.search(text) and not first_person_screen_habit.search(text):
            # This is a screenshot analysis command - skip conversational/context checks and go straight to pattern matching
            logger.debug(f"FastActionDetector: Detected screenshot analysis command, skipping conversational/context checks")
        elif screenshot_debug_pattern.search(text):
            # "why is this not working" type visual debugging - skip conversational checks
            logger.debug(f"FastActionDetector: Detected screenshot debug command, skipping conversational/context checks")
        elif screenshot_question_pattern.search(text):
            # "what do you see" type screenshot question - skip conversational checks
            logger.debug(f"FastActionDetector: Detected screenshot question command, skipping conversational/context checks")
        elif mouse_to_element_pattern.search(text):
            # Mouse movement to a specific element/position - skip conversational/context checks
            logger.debug(f"FastActionDetector: Detected mouse-to-element command, skipping conversational/context checks")
        elif (
            len(text.split()) <= 18
            and (web_match := web_research_pattern.match(text)) is not None
            and not local_research_exclusion.search(text)
            and web_match.group(1).strip()
        ):
            clean_query = web_match.group(1).strip()
            logger.info("FastActionDetector: Detected direct web search command, query=%r", clean_query[:80])
            return DetectedAction(
                action_type=ActionType.WEB_SEARCH,
                tool_name="web_search",
                tool_args={"query": clean_query},
                needs_copy_first=False,
                response_type="llm_response",
                confidence=0.95,
                original_text=text,
            )
        else:
            # Check for conversational patterns first
            if self._is_conversational(text):
                logger.info(f"FastActionDetector: Detected conversational query: '{text}'")
                return DetectedAction(
                    action_type=ActionType.CONVERSATIONAL,
                    tool_name="",
                    tool_args={},
                    needs_copy_first=False,
                    response_type="llm_response",
                    confidence=0.8,
                    original_text=text
                )
            
            # Check for context references that need LLM
            if self._needs_context(text) and not has_recent_clipboard_context:
                logger.info(f"FastActionDetector: Needs context, routing to LLM: '{text}'")
                return DetectedAction(
                    action_type=ActionType.UNKNOWN,
                    tool_name="",
                    tool_args={},
                    needs_copy_first=False,
                    response_type="llm_response",
                    confidence=0.5,
                    original_text=text
                )
        
        # Try to match action patterns
        for pattern, action_type, tool_name, tool_args, needs_copy, response_type in self.action_patterns:
            match = pattern.search(text)
            if match:
                # CRITICAL SAFEGUARD: If this is a simple "left" or "right" mouse movement pattern,
                # and "top" or "bottom" appear in the text, skip it (corner patterns should have matched first)
                # This prevents "move mouse top left" from matching as "move mouse left"
                if tool_name == "mouse_movement":
                    text_lower = text.lower()
                    # Window/app subjects must never become mouse_movement — prefer
                    # window_move_to_screen / window_management (screen-index geometry).
                    if re.search(
                        r'\b(?:move|send|put|place)\b.{0,60}\b(?:window|app|application|terminal|codex|codecs|chrome|safari|finder|spotify)\b',
                        text_lower,
                    ) and re.search(r'\b(?:screen|monitor|display)\b', text_lower):
                        logger.debug(
                            "FastAction: Skipping mouse_movement — window/app move-to-screen intent in '%s'",
                            text[:60],
                        )
                        continue
                    if tool_args.get("action") == "move":
                        # Check if "left" or "right" appears in the matched text and "top" or "bottom" appear in the full text
                        matched_text = match.group(0).lower()

                        # If the match contains "left" or "right" AND the full text contains "top" or "bottom", skip it
                        if (("left" in matched_text or "right" in matched_text) and
                            ("top" in text_lower or "bottom" in text_lower)):
                            logger.debug(f"FastAction: Skipping simple left/right match - 'top' or 'bottom' found in text '{text[:50]}...' (corner pattern should match instead)")
                            continue  # Skip this match, continue to next pattern
                
                # Copy and customize tool_args
                final_args = tool_args.copy()
                
                # Replace __ORIGINAL_TEXT__ placeholder with actual text
                # This is needed for tools like rework_clipboard and summarize_clipboard
                # that use the text to determine behavior (e.g., "this" vs "clipboard")
                for key, value in final_args.items():
                    if value == "__ORIGINAL_TEXT__":
                        final_args[key] = text
                    elif value == "__MATCH_GROUP__":
                        # Extract matched group - use first group or full match
                        if match.groups():
                            final_args[key] = match.group(1).lower()
                        else:
                            final_args[key] = match.group(0).lower()
                    elif value == "__MATCH_GROUP_LAST__":
                        # Extract matched group - use last group (for patterns like "run action X" where we want X)
                        if match.groups():
                            # Use the last group (highest index)
                            final_args[key] = (
                                match.group(len(match.groups()))
                                .lower()
                                .rstrip("?.!,;:")
                                .strip()
                            )
                        else:
                            final_args[key] = match.group(0).lower().rstrip("?.!,;:").strip()
                    elif value == "__MATCH_GROUP_PRESERVE_CASE__":
                        # Extract matched group — preserve original casing (for type_text/dictate)
                        if match.groups():
                            final_args[key] = match.group(1)
                        else:
                            final_args[key] = match.group(0)
                    elif value == "__SCROLL_MATCH__":
                        # Map "up" -> "scroll_up", "down" -> "scroll_down"
                        if match.groups():
                            direction = match.group(1).lower()
                            final_args[key] = f"scroll_{direction}"
                    elif value == "__TAB_MATCH__":
                        # Map "next" -> "next_tab", "previous" -> "previous_tab"
                        if match.groups():
                            direction = match.group(1).lower()
                            final_args[key] = f"{direction}_tab"
                    elif value == "__VOLUME_MATCH__":
                        # Map "volume up" -> "volume_up", "volume down" -> "volume_down", "mute" -> "mute"
                        if match.groups():
                            vol_match = match.group(1).lower()
                            if "up" in vol_match:
                                final_args[key] = "volume_up"
                            elif "down" in vol_match:
                                final_args[key] = "volume_down"
                            elif "mute" in vol_match:
                                final_args[key] = "mute"
                    elif value == "__TARGET_APP_MATCH__":
                        if match.groups():
                            final_args[key] = match.group(1)
                    elif value == "__PAGE_MATCH__":
                        # Map "up" -> "page_up", "down" -> "page_down"
                        if match.groups():
                            direction = match.group(1).lower()
                            final_args[key] = f"page_{direction}"
                    elif value == "__FKEY_MATCH__":
                        # Map "1" -> "F1", "12" -> "F12"
                        if match.groups():
                            fnum = match.group(1)
                            final_args[key] = f"F{fnum}"
                    elif value == "__CLEAR_DELETE_MATCH__":
                        # Map "clear" -> "clear_line", "delete" -> "delete_line"
                        if match.groups():
                            action = match.group(1).lower()
                            final_args[key] = f"{action}_line"
                    elif value == "__EXTRACT_PATH__":
                        # Extract folder path from text (e.g., "my downloads", "my desktop")
                        # Look for folder references in the text - check multiple patterns
                        folder_patterns = [
                            # "take a look at what's in my downloads", "look at what's in downloads"
                            (r'\b(what\'?s?\s+in|what\s+is\s+in)\s+(my\s+)?(desktop|documents|downloads|pictures|music|videos|folder|directory)\b', 3),
                            # "my downloads", "my desktop"
                            (r'\bmy\s+(desktop|documents|downloads|pictures|music|videos)\b', 1),
                            # "downloads folder", "desktop folder"
                            (r'\b(desktop|documents|downloads|pictures|music|videos)\s+folder\b', 1),
                            # "files in my downloads", "files in downloads"
                            (r'\bfiles?\s+(in|on)\s+(my\s+)?(desktop|documents|downloads|pictures|music|videos|folder|directory)\b', 3),
                        ]
                        extracted_path = None
                        for pattern, group_idx in folder_patterns:
                            folder_match = re.search(pattern, text, re.IGNORECASE)
                            if folder_match and folder_match.groups():
                                folder_name = folder_match.group(group_idx) if group_idx <= len(folder_match.groups()) else folder_match.group(-1)
                                # Check if "my" appears before the folder name in the text
                                folder_pos = text.lower().find(folder_name.lower())
                                if folder_pos > 0:
                                    before_text = text.lower()[:folder_pos]
                                    if 'my' in before_text:
                                        extracted_path = f"my {folder_name}"
                                    else:
                                        extracted_path = folder_name
                                else:
                                    extracted_path = folder_name
                                break
                        
                        # If no folder found, try to extract from the full match context
                        if not extracted_path:
                            # Look for common folder names
                            common_folders = ['desktop', 'documents', 'downloads', 'pictures', 'music', 'videos']
                            for folder in common_folders:
                                if folder in text.lower():
                                    # Check if "my" precedes it
                                    folder_idx = text.lower().find(folder)
                                    if folder_idx > 0:
                                        before_text = text.lower()[:folder_idx]
                                        if 'my' in before_text:
                                            extracted_path = f"my {folder}"
                                        else:
                                            extracted_path = folder
                                    else:
                                        extracted_path = folder
                                    break
                        
                        # Default to "Downloads" if nothing found
                        final_args[key] = extracted_path or "my Downloads"
                    elif value == "__EXTRACT_TARGET_FORMAT__":
                        # Extract target format from text (e.g., "mp3", "wav", "flac", "text")
                        # Look for format after "to" in conversion patterns
                        format_patterns = [
                            r'\bto\s+(mp3|wav|flac|m4a|ogg|opus|aac|wma|text)\b',
                            r'\bconvert\s+.*?\s+to\s+(mp3|wav|flac|m4a|ogg|opus|aac|wma|text)\b',
                        ]
                        extracted_format = None
                        for pattern in format_patterns:
                            format_match = re.search(pattern, text, re.IGNORECASE)
                            if format_match and format_match.groups():
                                extracted_format = format_match.group(1).lower()
                                break
                        
                        # Default to "mp3" if nothing found (most common conversion)
                        final_args[key] = extracted_format or "mp3"
                    elif value == "__EXTRACT_DOC_FORMAT__":
                        # Extract document format: pdf, docx, word → docx
                        doc_format_match = re.search(r'\b(pdf|docx|word)\b', text, re.IGNORECASE)
                        fmt = doc_format_match.group(1).lower() if doc_format_match else "pdf"
                        if fmt == "word":
                            fmt = "docx"
                        final_args[key] = fmt
                    elif value == "__EXTRACT_DOCUMENT_PATH__":
                        final_args[key] = self._extract_document_input_path(text)
                    elif value == "__FOCUS_APP_NAME__":
                        # Captured app/window name from focus/switch/bring patterns; strip trailing punctuation.
                        raw = (match.group(1) or "").strip()
                        final_args[key] = raw.rstrip("?.!,;:").strip()
                    elif value == "__BOARD_SOURCE_MATCH__":
                        if match.groups() and match.group(1):
                            final_args[key] = match.group(1).lower()
                        else:
                            final_args[key] = ""
                    elif value == "__BOARD_NAME_MATCH__":
                        name = ""
                        if match.groups():
                            if len(match.groups()) >= 2 and match.group(2):
                                name = match.group(2)
                            elif match.group(1) and (match.group(1) or "").lower() not in ("local", "jira", "trello"):
                                name = match.group(1)
                        final_args[key] = (name or "").strip().rstrip("?.!,;:").strip()
                    elif value == "__INTERNAL_PAGE_MATCH__":
                        from distr.core.agent.tools.chat.open_page import resolve_open_page_key

                        resolved = resolve_open_page_key(text)
                        page = resolved or (match.group(1) or "").strip().lower()
                        final_args[key] = {
                            "automation": "automations",
                            "terminal": "terminals",
                            "report": "reports",
                            "web ui": "chat",
                            "web interface": "chat",
                            "webui": "chat",
                        }.get(page, page)
                
                logger.info(f"FastActionDetector: MATCHED '{text}' -> {action_type.value} (tool: {tool_name}, copy_first: {needs_copy})")
                
                # If this is a mouse-to-element screenshot_analyze match AND the sidecar
                # is running, let the LLM handle it — it can use find_element/move_to_element
                # which are faster and more accurate than vision analysis.
                if action_type == ActionType.SCREENSHOT_ANALYZE and tool_name == "screenshot_analyzer":
                    # Mouse-target requests are complex multi-step interactions.
                    # Do NOT hard-force fast action here — let the LLM planner decide
                    # whether to use screenshot_analyzer / find_element / move_to_element
                    # so it can recover gracefully from STT noise ("mouse" vs "mask")
                    # and avoid brittle center-move fallbacks.
                    _mouse_target_patterns = (
                        r'\b(?:move|put|hover)\s+(?:(?:the|my)\s+)?(?:mouse|mask|cursor|pointer)\s+(?:to|over|towards)\b',
                        r'\b(?:click|press|tap|double[- ]?click|right[- ]?click)\s+(?:on\s+)?(?:the\s+)?',
                    )
                    import re as _re
                    is_mouse_target = any(_re.search(p, text, _re.IGNORECASE) for p in _mouse_target_patterns)
                    # Pure "move mouse to screen N" is mouse_movement, not a visual target.
                    is_screen_move = bool(_re.search(
                        r'\b(?:mouse|mask|cursor|pointer)\b.{0,40}\b(?:screen|monitor|display)\b',
                        text,
                        _re.IGNORECASE,
                    ))
                    if is_mouse_target and not is_screen_move:
                        logger.info(
                            "FastActionDetector: mouse target detected — deferring to LLM planner: '%s'",
                            text[:80],
                        )
                        return DetectedAction(
                            action_type=ActionType.UNKNOWN,
                            tool_name="",
                            tool_args={},
                            needs_copy_first=False,
                            response_type="llm_response",
                            confidence=0.0,
                            original_text=text,
                        )
                    if is_mouse_target and is_screen_move:
                        # Let later mouse_movement patterns handle screen-index moves.
                        continue

                if action_type == ActionType.DOCUMENT_CONVERT:
                    explicit_input_path = self._extract_document_input_path(text)
                    if explicit_input_path:
                        final_args["input_path"] = explicit_input_path
                    else:
                        recent_input_path = self._extract_recent_document_file()
                        if recent_input_path:
                            final_args["input_path"] = recent_input_path
                        else:
                            logger.info(
                                "FastActionDetector: document convert missing explicit input path — deferring to LLM planner: '%s'",
                                text[:120],
                            )
                            return DetectedAction(
                                action_type=ActionType.UNKNOWN,
                                tool_name="",
                                tool_args={},
                                needs_copy_first=False,
                                response_type="llm_response",
                                confidence=0.0,
                                original_text=text,
                            )

                return DetectedAction(
                    action_type=action_type,
                    tool_name=tool_name,
                    tool_args=final_args,
                    needs_copy_first=needs_copy,
                    response_type=response_type,
                    confidence=0.95,
                    original_text=text
                )
        
        # No pattern matched - let LLM decide
        logger.debug(f"FastActionDetector: No pattern matched for '{text}', routing to LLM")
        return DetectedAction(
            action_type=ActionType.UNKNOWN,
            tool_name="",
            tool_args={},
            needs_copy_first=False,
            response_type="llm_response",
            confidence=0.0,
            original_text=text
        )
    
    def _screenshot_fast_action(self, text: str) -> DetectedAction:
        """Route obvious screenshot requests straight to screenshot_analyzer."""
        direct_send = bool(
            re.search(r"\b(give|send|show)\s+(me\s+)?a?\s*screenshot\b", text, re.IGNORECASE)
        )
        tool_args = {"prompt": text, "region": "all"}
        if direct_send:
            tool_args["direct_send"] = True
        return DetectedAction(
            action_type=ActionType.SCREENSHOT_ANALYZE,
            tool_name="screenshot_analyzer",
            tool_args=tool_args,
            needs_copy_first=False,
            response_type="done" if direct_send else "llm_response",
            confidence=0.95,
            original_text=text,
        )

    def _is_compound_with_conversation(self, text_lower: str) -> bool:
        """Detect compound sentences that mix conversational questions with action commands.
        
        E.g. "What's your favorite color? And also take a screenshot and tell me what you see"
        These should go to the LLM which can handle both parts, not be fast-actioned.
        """
        # Split on sentence boundaries (., ?, !) and conjunctions (and also, but also, also)
        parts = re.split(r'[.?!]+\s*|\band\s+also\b|\bbut\s+also\b|\balso\s+', text_lower)
        parts = [p.strip() for p in parts if p.strip() and len(p.strip()) > 3]
        
        if len(parts) < 2:
            return False
        
        # Check if at least one part looks conversational (question words without action verbs)
        question_indicators = re.compile(
            r'\b(what\'?s?|who\'?s?|where|when|why|how|is\s+there|are\s+there|do\s+you|can\s+you\s+tell\s+me|tell\s+me\s+about'
            r'|no[,.]?\s+you\s+didn|that\'?s?\s+not|you\s+didn\'?t|that\s+was\s+wrong|try\s+again|not\s+what\s+i)\b'
        )
        action_indicators = re.compile(
            r'\b(screenshot|screen|take\s+a|look\s+at|analyze|copy|paste|move\s+mouse|click|open|run|play|execute)\b'
        )
        
        has_conversational = False
        has_action = False
        action_count = 0
        for part in parts:
            if question_indicators.search(part) and not action_indicators.search(part):
                has_conversational = True
            if action_indicators.search(part):
                has_action = True
                action_count += 1
        
        # Route to LLM if: mixed conversational+action, OR multiple separate actions
        return (has_conversational and has_action) or action_count >= 2
    
    def _is_conversational(self, text: str) -> bool:
        """Check if text is a conversational query (not an action command)."""
        # Very short inputs are likely commands
        if len(text.split()) <= 2:
            return False

        # Questions about the assistant's identity/capabilities must reach the LLM as a normal
        # user turn — not the generic r'^(can you|…)' conversational shortcut (otherwise the
        # model often emits bogus tool_calls and the UI shows nothing useful).
        _assistant_meta = re.compile(
            r"\b(?:"
            r"what\s+do\s+you\s+do|who\s+are\s+you|what\s+can\s+you\s+do|what\s+are\s+your\s+capabilities|"
            r"how\s+can\s+you\s+help|tell\s+me\s+about\s+yourself|tell\s+me\s+what\s+you\s+do|"
            r"can\s+you\s+tell\s+me\s+what\s+you\s+do|help\s+me\s+with\s+you"
            r")\b",
            re.IGNORECASE,
        )
        if _assistant_meta.search(text):
            return False
        
        # Exclude action commands from being marked as conversational
        action_command_patterns = [
            r'\b(run|play|execute)\b.*\baction\b',
            r'\b(stop|cancel|abort)\s+(?:the\s+|this\s+|that\s+|current\s+)?action\b',
            r'\baction\b.*\b(run|play|execute)\b',
            r'\b(create|make|save|new)\b.*\baction\b',
            r'\b(start|begin|stop|end|finish)\b.*\brecording\b',
            r'\brecord\s+(?:an?\s+|new\s+)?action\b',
            # Screenshot commands
            r'\b(can\s+you\s+)?(see|look\s+at|analyze|check|examine)\b.*?(my\s+)?(screen|display|monitor|screens)\b',
            r'\b(what\s+do\s+you\s+see|what\'?s?\s+on\s+(the\s+)?screen|describe\s+(the\s+)?screen|what\'?s?\s+on\s+my\s+screen)\b',
            # Visual debugging - "why is this not working"
            r'\b(why\s+is\s+(this|that|it)\s+not\s+working|what\'?s?\s+wrong\s+with\s+(this|that|it)|why\s+isn\'?t\s+(this|that|it)\s+loading)\b',
        ]
        for pattern in action_command_patterns:
            if re.compile(pattern, re.IGNORECASE).search(text):
                return False  # This is an action command, not conversational
            
        # Check for question indicators without action verbs
        for pattern in self.conversational_patterns:
            if pattern.search(text):
                # But exclude if it also contains action verbs / tool-related words.
                # This list must be comprehensive — a missing verb here causes
                # the fast action detector to swallow tool commands as "conversational".
                action_verbs = [
                    # UI / input
                    'copy', 'cut', 'paste', 'read', 'explain', 'elaborate',
                    'summarize', 'rewrite', 'reword', 'create', 'clear', 'exit',
                    'run', 'play', 'execute', 'start', 'stop', 'recording',
                    # Window / app focus (otherwise "Can you focus Brave?" is swallowed as conversational)
                    'focus', 'switch', 'bring', 'activate', 'launch',
                    'see', 'look', 'analyze', 'check', 'examine', 'screen', 'display', 'monitor',
                    'move', 'click', 'hover', 'drag', 'scroll', 'mouse', 'cursor', 'mask',
                    # File / document operations
                    'convert', 'delete', 'remove', 'rename', 'open', 'save', 'close',
                    'list files', 'show files', 'file', 'folder', 'directory',
                    'pdf', 'docx', 'document',
                    # Web / search
                    'search', 'fetch', 'download', 'upload', 'send', 'browse',
                    # Git
                    'git', 'commit', 'push', 'pull',
                    # Code
                    'code', 'script', 'index',
                    # Media
                    'transcribe', 'record', 'screenshot', 'capture', 'reload', 'refresh',
                    # Misc tools
                    'snippet', 'telegram', 'generate', 'export', 'import',
                    'automate', 'workflow', 'project', 'ticket board', 'ticket',
                    'continue', 'proceed', 'go ahead',
                    # Clipboard — any mention means the user wants clipboard content processed
                    'clipboard', 'clip board',
                ]
                if not any(verb in text.lower() for verb in action_verbs):
                    return True
        
        return False
    
    def _needs_context(self, text: str) -> bool:
        """Check if text references previous context."""
        for pattern in self.context_reference_patterns:
            if pattern.search(text):
                return True
        return False


# Singleton instance for reuse
_detector_instance: Optional[FastActionDetector] = None


def get_detector() -> FastActionDetector:
    """Get or create the singleton detector instance."""
    global _detector_instance
    if _detector_instance is None:
        _detector_instance = FastActionDetector()
    return _detector_instance


def detect_fast_action(text: str, has_recent_clipboard_context: bool = False) -> DetectedAction:
    """
    Convenience function to detect action from text.
    
    Args:
        text: User input text
        has_recent_clipboard_context: Whether clipboard is in recent history
        
    Returns:
        DetectedAction result
    """
    return get_detector().detect(text, has_recent_clipboard_context)


def is_direct_action_playback(text: str) -> bool:
    """Return whether text is an explicit recorded-action playback command."""
    detected = detect_fast_action(text)
    return (
        detected.action_type == ActionType.ACTION_PLAY
        and detected.confidence >= 0.9
    )
