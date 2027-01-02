"""
Dynamic tool loader — instantiates all LangChain tools from the TOOL_REGISTRY.

All tool imports are deferred to instantiation time via importlib to avoid
circular imports and keep the module lightweight.
"""

import importlib
import logging
import threading
from typing import List, Optional

from distr.core.agent.tools.base import BaseActionTool
from distr.core.agent.tools.registry import get_tool_registry

logger = logging.getLogger(__name__)

# Module-level tool instance cache — populated by warm_tool_cache(),
# keyed by tool.name (the string name attribute on each BaseTool instance).
_tool_cache: dict[str, "BaseActionTool"] = {}
_cache_lock: threading.Lock = threading.Lock()


def get_cached_tool(name: str):
    """Return a cached tool instance by name, or None if unavailable / missing."""
    reg = get_tool_registry()
    rec = reg.get_record(name)
    if rec is not None:
        return rec.tool if rec.available else None
    with _cache_lock:
        return _tool_cache.get(name)


def get_warmed_tools_list():
    """Tools to bind to the LLM when the cache is warm (respects registry availability)."""
    reg = get_tool_registry()
    if reg.count() > 0:
        return reg.get_all()
    with _cache_lock:
        return list(_tool_cache.values())


def list_all_cached_tool_instances():
    """Snapshot every warmed instance (including unavailable), e.g. for indexing."""
    with _cache_lock:
        return list(_tool_cache.values())


def register_runtime_tool(tool, source: str, *, replace: bool = False) -> None:
    """Register a tool created after startup and refresh retrieval.

    This is the one mutation boundary for agent-built tools. MCP keeps its own
    lifecycle adapter because it must reconcile whole remote servers.
    """
    reg = get_tool_registry()
    existing = reg.get_record(tool.name)
    if existing is not None:
        if not replace:
            raise ValueError(f"Tool {tool.name!r} is already registered")
        reg.unregister(tool.name)
    reg.register(tool, source)
    with _cache_lock:
        _tool_cache[tool.name] = tool
    try:
        from distr.core.agent.tool_retriever import schedule_tool_index_rebuild

        schedule_tool_index_rebuild(reg.get_all())
    except Exception:
        logger.debug("Could not refresh tool retrieval after runtime registration", exc_info=True)


def _get_tool_definitions(
    chat_manager=None,
    llm_service=None,
    tts_service=None,
    llm_model=None,
    event_queue=None,
    command_queue=None,
    confirmation_results_dict=None,
) -> list:
    """Return the canonical list of (tool_name, kwargs) tuples.

    Shared by both ``load_tools`` and ``warm_tool_cache`` so the tool set
    is defined in exactly one place.
    """
    defs = [
        # Smart Open - Handles URLs, applications, and files intelligently
        ("SmartOpenTool", dict(chat_manager=chat_manager)),
        # Navigation and Window Management
        ("OpenWindowTool", dict(chat_manager=chat_manager)),
        ("OpenFileMenuTool", dict(chat_manager=chat_manager)),
        ("OracleControlTool", dict(chat_manager=chat_manager, event_queue=event_queue)),
        ("ModeControlTool", dict(chat_manager=chat_manager, event_queue=event_queue)),
        ("ShortcutTool", dict(chat_manager=chat_manager)),
        ("WindowManagementTool", {}),
        # Text Editing
        ("TextEditingTool", dict(chat_manager=chat_manager)),
        # Caret Movement
        ("CaretMovementTool", dict(chat_manager=chat_manager)),
        # Mouse Control
        ("MouseMovementTool", dict(chat_manager=chat_manager)),
        ("MouseActionsTool", dict(chat_manager=chat_manager)),
        ("ComputerUseContextTool", {}),
        ("ComputerUseTool", dict(chat_manager=chat_manager)),
        # Media Control
        ("MediaControlTool", dict(chat_manager=chat_manager)),
        # Function Keys
        ("FunctionKeyTool", dict(chat_manager=chat_manager)),
        # Special Keys
        ("SpecialKeyTool", dict(chat_manager=chat_manager)),
        # Clipboard Actions
        ("ClipboardActionTool", dict(chat_manager=chat_manager, llm_service=llm_service)),
        # Save Audio
        ("SaveAudioTool", dict(tts_service=tts_service, chat_manager=chat_manager)),
        # Exit Application
        ("ExitAppTool", dict(llm_service=llm_service, event_queue=event_queue)),
        ("RestartAppTool", dict(llm_service=llm_service, event_queue=event_queue)),
        # Rework Clipboard
        ("ReworkClipboardTool", dict(llm_model=llm_model or "qwen4")),
        # Summarize Clipboard
        ("SummarizeClipboardTool", dict(llm_model=llm_model or "qwen4", llm_service=llm_service)),
        # Skills tools
        ("FindSkillTool", {}),
        ("PushSkillTool", {}),
        # Create Action
        ("CreateActionTool", dict(event_queue=event_queue)),
        # Project status, scheduled automations, and visual QA baselines
        # (Retired Workflow Builder tools pruned from active agent loading; classes remain in TOOL_REGISTRY for legacy callers.)
        ("GetProjectStatusTool", {}),
        ("ScheduledActionTool", {}),
        ("VisualBaselineTool", {}),
        # Play Action
        ("PlayActionTool", dict(event_queue=event_queue)),
        ("ListActionsTool", {}),
        # Stop Action
        ("StopActionTool", dict(event_queue=event_queue)),
        # Start Recording
        ("StartRecordingTool", dict(event_queue=event_queue)),
        # Stop Recording
        ("StopRecordingTool", dict(event_queue=event_queue)),
        # Oracle Globe Control
        ("OracleGlobeTool", dict(chat_manager=chat_manager, event_queue=event_queue)),
        # New Chat
        ("NewChatTool", dict(chat_manager=chat_manager)),
        # Live task progress checklist (Antigravity-style step chunking)
        ("UpdateStepsTool", dict(chat_manager=chat_manager)),
        ("DispatchWorkstreamsTool", dict(chat_manager=chat_manager)),
        # Open Page (web UI navigation)
        ("OpenPageTool", dict(chat_manager=chat_manager)),
        # Select / open a thread in the web UI sidebar (2026-10-22 selthread)
        ("SelectThreadTool", {}),
        ("OpenThreadTool", {}),
        # Multi-agent: talk to another agent; workspace tools gated per agent capability set
        ("MessageAgentTool", dict(event_queue=event_queue)),
        ("DelegateToDevelopmentTool", {}),
        ("CalendarBlocksTool", dict(event_queue=event_queue, command_queue=command_queue, confirmation_results_dict=confirmation_results_dict)),
        ("SnippetsTool", dict(event_queue=event_queue, command_queue=command_queue, confirmation_results_dict=confirmation_results_dict)),
        ("DevelopmentOverviewTool", {}),
        ("ChatBrowserTool", dict(event_queue=event_queue, command_queue=command_queue, confirmation_results_dict=confirmation_results_dict)),
        ("ReadConversationTool", {}),
        # Mermaid diagram viewer
        ("ShowMermaidDiagramTool", dict(chat_manager=chat_manager)),
        # yt-dlp downloads with progress UI
        ("YtdlpDownloadTool", dict(chat_manager=chat_manager)),
        # Clear Chat
        ("ClearChatTool", dict(chat_manager=chat_manager)),
        # Web Search
        ("WebSearchTool", dict(llm_service=llm_service)),
        # Web Fetch
        ("WebFetchTool", dict(llm_service=llm_service)),
        # Git Operations
        ("GitOperationsTool", {}),
        # Screenshot Analyzer
        ("ScreenshotAnalyzerTool", dict(llm_service=llm_service)),
        # Vision Analyzer
        ("VisionAnalyzerTool", dict(llm_service=llm_service)),
        # Open File
        ("OpenFileTool", {}),
        # Execute Code
        ("ExecuteCodeTool", dict(event_queue=event_queue, command_queue=command_queue, confirmation_results_dict=confirmation_results_dict)),
        # Create Cursor handoff (explicit Cursor requests, plus DEBUG DecisionsAI self tickets)
        ("CreateCursorTicketTool", dict(llm_service=llm_service, llm_model=llm_model or "qwen4", chat_manager=chat_manager)),
        # Ticket Board Ticket (primary ticket tool)
        ("KanbanTicketTool", dict(chat_manager=chat_manager, llm_service=llm_service, event_queue=event_queue)),
        # Playwright Browser Automation
        ("PlaywrightTool", dict(event_queue=event_queue, command_queue=command_queue, confirmation_results_dict=confirmation_results_dict)),
        # Pi Agent — AI coding agent for project tasks
        ("PiAgentTool", dict(event_queue=event_queue, chat_manager=chat_manager)),
        # Terminal Overview — query project terminal state
        ("TerminalOverviewTool", dict(event_queue=event_queue, chat_manager=chat_manager)),
        ("DevelopmentControlTool", {}),
        ("PlanningTool", {}),
        # Laya submissions — route text to a project thread and dispatch an agent turn
        ("LayaSubmitTool", {}),
        ("LayaSubmissionStatusTool", {}),
        # Document Extractor
        ("DocumentExtractorTool", {}),
        # System Information & Machine Controls
        ("SystemInfoTool", dict(chat_manager=chat_manager)),
        ("MachineControlTool", {}),
        ("AvatarSizeTool", dict(chat_manager=chat_manager, event_queue=event_queue)),
        ("VoicePlayerTool", dict(chat_manager=chat_manager, event_queue=event_queue)),
        ("BenchmarkModelsTool", {}),
        ("ManageModelPolicyTool", {}),
        ("OrchestratorQualificationTool", {}),
        ("DeveloperContextTool", {}),
        ("SelfReviewTool", {}),
        ("EcosystemScanTool", {}),
        ("BoardNotesTool", {}),
        ("CodexThreadContextTool", {}),
        ("IdeThreadTool", {}),
        ("ProactiveOrchestratorTool", {}),
        ("WorkOpsTool", {}),
        ("InitiativeAttentionTool", {}),
        ("ClientMailProposalTool", {}),
        ("MemorySearchTool", {}),
        ("MemoryReadTool", {}),
        (
            "MemoryAddTool",
            dict(
                event_queue=event_queue,
                command_queue=command_queue,
                confirmation_results_dict=confirmation_results_dict,
            ),
        ),
        (
            "MemoryEditTool",
            dict(
                event_queue=event_queue,
                command_queue=command_queue,
                confirmation_results_dict=confirmation_results_dict,
            ),
        ),
        ("ImageGeneratorTool", dict(llm_service=llm_service, event_queue=event_queue)),
        ("VideoGeneratorTool", {}),
        # Wake Up
        ("WakeUpTool", {}),
        # Speak on Desktop (remote intercom from Telegram)
        ("SpeakOnDesktopTool", dict(event_queue=event_queue)),
        # Send Message to Telegram
        ("SendMessageToTelegramTool", dict(event_queue=event_queue)),
        # Send File to Telegram
        ("SendFileToTelegramTool", dict(chat_manager=chat_manager, event_queue=event_queue)),
        # Send Voice Note to Telegram
        ("SendVoiceNoteToTelegramTool", dict(event_queue=event_queue)),
        # WhatsApp read, media, draft, and approval-gated send toolkit
        ("WhatsAppToolkitTool", {}),
        # PDF Page Extractor
        ("PDFPageExtractorTool", {}),
        # Audio Transcriber
        ("AudioTranscriberTool", dict(chat_manager=chat_manager)),
        # Video Transcriber
        ("VideoTranscriberTool", {}),
        # Authorized URL Media Downloader, Audio Stripper & Transcriber
        ("MediaIntakeTool", {}),
        # Mobile Cutroom Preview & Telegram Approval Card
        ("CutroomMobilePreviewTool", {}),
        # Transcription Doctor
        ("TranscriptionDoctorTool", {}),
        # File Converter
        ("FileConverterTool", dict(chat_manager=chat_manager)),
        # Type Text
        ("TypeTextTool", dict(chat_manager=chat_manager, llm_service=llm_service)),
        # Basejump Callable Screen Actuator (Orchestrator Hands via cross-process RPC)
        ("BaseJumpActTool", dict(chat_manager=chat_manager, event_queue=event_queue, command_queue=command_queue, confirmation_results_dict=confirmation_results_dict)),
        # Basejump Flight Plan Lifecycle Controller (Start / Status / Pause / Resume / Stop)
        ("BaseJumpFlightTool", dict(chat_manager=chat_manager, event_queue=event_queue, command_queue=command_queue, confirmation_results_dict=confirmation_results_dict)),
        # File Operations
        ("FileOperationsTool", dict(event_queue=event_queue, command_queue=command_queue, confirmation_results_dict=confirmation_results_dict)),
        # Index Folder
        ("IndexFolderTool", dict(chat_manager=chat_manager, event_queue=event_queue, command_queue=command_queue, confirmation_results_dict=confirmation_results_dict)),
        # Convert Document (MD → PDF/DOCX/Google Doc)
        ("ConvertDocumentTool", dict(chat_manager=chat_manager)),
        # Spreadsheet Surgeon (Excel/CSV formula & highlight editor)
        ("SpreadsheetSurgeonTool", {}),
        # Mobile Life Utilities (.vcf vCard, .ics Calendar Invite, Receipt Expense Ledger)
        ("MobileLifeTool", {}),
        # Google Workspace
        ("GoogleWorkspaceTool", {}),
        ("TensologyWorkspaceTool", {}),
        ("DelegatedWorkflowTool", {}),
        # Markdown to Google Doc
        ("MarkdownToGoogleDocTool", {}),
        # Upload DOC/DOCX to Google Doc
        ("UploadDocToGoogleTool", {}),
        # Project Management Tools
        ("ListProjectsTool", dict(event_queue=event_queue)),
        ("GetProjectDetailsTool", dict(event_queue=event_queue)),
        ("SwitchProjectTool", dict(event_queue=event_queue)),
        ("QueryCurrentProjectTool", dict(event_queue=event_queue)),
        ("DeactivateProjectTool", dict(event_queue=event_queue)),
        ("CreateProjectFromFolderTool", dict(event_queue=event_queue)),
        ("AddFilesToProjectTool", dict(event_queue=event_queue)),
        ("CreateProjectTicketTool", dict(event_queue=event_queue)),
        ("CreateTicketAndOpenProjectTool", dict(event_queue=event_queue)),
        ("SelfUpdateViaCursorTool", dict(event_queue=event_queue)),
        ("OpenProjectTool", dict(event_queue=event_queue)),
        ("StartProjectTool", dict(event_queue=event_queue)),
        ("OpenAndStartProjectTool", dict(event_queue=event_queue)),
        # Deterministic tool compiler. Callback is wired by the active LLM session.
        ("BuildToolTool", dict(chat_manager=chat_manager)),
        # Meta-tool: CallDomainTool (KV-cache frozen prefix domain dispatcher)
        ("CallDomainTool", {}),
        # Meta-tool: RequestToolTool (callback wired separately in core_mixin.py)
        ("RequestToolTool", {}),
    ]

    return defs


def warm_tool_cache(
    chat_manager=None,
    llm_service=None,
    tts_service=None,
    llm_model=None,
    event_queue=None,
    command_queue=None,
    confirmation_results_dict=None,
) -> None:
    """Instantiate all tools once and populate ``_tool_cache``.

    Called at startup so that retrieval-based loading can reuse cached
    instances instead of re-instantiating tools on every LLM call.

    After all tools are cached the embedding index is built in a
    background thread via ``build_index_async``.

    The ``RequestToolTool`` callback is NOT wired here — that is done
    in ``core_mixin.py`` (task 8.3).
    """
    tool_definitions = _get_tool_definitions(
        chat_manager=chat_manager,
        llm_service=llm_service,
        tts_service=tts_service,
        llm_model=llm_model,
        event_queue=event_queue,
        command_queue=command_queue,
        confirmation_results_dict=confirmation_results_dict,
    )

    reg = get_tool_registry()
    reg.unregister_by_source("native")

    with _cache_lock:
        _tool_cache.clear()
        _failed_tools: list = []
        for tool_name, kwargs in tool_definitions:
            try:
                tool_class = _get_tool_class(tool_name)
                tool = tool_class(**kwargs)
                try:
                    reg.register(tool, "native")
                except ValueError as ve:
                    logger.error(
                        "Duplicate tool name after instantiate %s → %r: %s",
                        tool_name,
                        tool.name,
                        ve,
                    )
                    _failed_tools.append(tool_name)
                    continue
                _tool_cache[tool.name] = tool
                logger.debug("Cached %s: %s", tool_name, tool.name)
            except Exception as e:
                _failed_tools.append(tool_name)
                logger.error("FAILED to cache %s: %s", tool_name, e, exc_info=True)
                # Continue — missing tool is excluded from cache; LLM will not see it

        # Accessibility tree tools (sidecar-powered, optional)
        _accessibility_tools = [
            ("GetWindowTreeTool",  ("input.accessibility_tree", "GetWindowTreeTool"),  {}),
            ("FindElementTool",    ("input.accessibility_tree", "FindElementTool"),    {}),
            ("MoveToElementTool",  ("input.accessibility_tree", "MoveToElementTool"),  {}),
            ("ClickElementTool",   ("input.accessibility_tree", "ClickElementTool"),   {}),
            ("GetDesktopSnapshotTool", ("input.accessibility_tree", "GetDesktopSnapshotTool"), {}),
            ("ListWindowsTool",    ("input.window_ops", "ListWindowsTool"),            {}),
            ("FocusWindowTool",    ("input.window_ops", "FocusWindowTool"),            {}),
            ("LaunchAppTool",      ("input.window_ops", "LaunchAppTool"),              {}),
            ("SetWindowBoundsTool", ("input.window_ops", "SetWindowBoundsTool"),       {}),
        ]
        for tool_name, (submodule, class_name), kwargs in _accessibility_tools:
            try:
                mod = importlib.import_module(f"{_BASE_PACKAGE}.{submodule}")
                cls = getattr(mod, class_name)
                tool = cls(**kwargs)
                try:
                    reg.register(tool, "native")
                except ValueError as ve:
                    logger.error(
                        "Duplicate tool name (accessibility %s) → %r: %s",
                        tool_name,
                        tool.name,
                        ve,
                    )
                    continue
                _tool_cache[tool.name] = tool
                logger.debug("Cached accessibility tool: %s", tool_name)
            except Exception as e:
                logger.debug("Skipped %s (sidecar not available): %s", tool_name, e)

        # Extended sidecar tools (python executor, drag, scroll, wait)
        # Note: ScreenAnalyzeTool removed — screenshot_analyzer handles all screen vision tasks
        # and integrates with the mouse/click pipeline for coordinate-based actions.
        _sidecar_extended_tools = [
            ("RunPythonTool",        ("input.sidecar_tools", "RunPythonTool"),        {}),
            ("DragToTool",           ("input.sidecar_tools", "DragToTool"),           {}),
            ("ScrollTool",           ("input.sidecar_tools", "ScrollTool"),           {}),
            ("WaitForElementTool",   ("input.sidecar_tools", "WaitForElementTool"),   {}),
        ]
        for tool_name, (submodule, class_name), kwargs in _sidecar_extended_tools:
            try:
                mod = importlib.import_module(f"{_BASE_PACKAGE}.{submodule}")
                cls = getattr(mod, class_name)
                tool = cls(**kwargs)
                try:
                    reg.register(tool, "native")
                except ValueError as ve:
                    logger.error(
                        "Duplicate tool name (sidecar %s) → %r: %s",
                        tool_name,
                        tool.name,
                        ve,
                    )
                    continue
                _tool_cache[tool.name] = tool
                logger.debug("Cached sidecar tool: %s", tool_name)
            except Exception as e:
                logger.debug("Skipped %s (sidecar not available): %s", tool_name, e)

        # Durable agent-built tools are ordinary registry entries after loading.
        try:
            from distr.core.agent.tools.artifacts import load_artifact_tools

            for tool in load_artifact_tools(chat_manager=chat_manager):
                source = f"artifact:{tool.name}"
                try:
                    reg.register(tool, source)
                    _tool_cache[tool.name] = tool
                except ValueError as exc:
                    logger.warning("Skipped duplicate tool artifact %r: %s", tool.name, exc)
        except Exception:
            logger.warning("Could not load deterministic tool artifacts", exc_info=True)

        tools_for_index = list(_tool_cache.values())

    # Trigger background embedding index build
    from distr.core.agent.tool_retriever import build_index_async
    build_index_async(tools_for_index)
    try:
        from distr.core.agent.tools.sidecar_tool_watch import prime_sidecar_tool_availability

        prime_sidecar_tool_availability()
    except Exception:
        logger.debug("prime_sidecar_tool_availability skipped", exc_info=True)
    if _failed_tools:
        logger.warning(
            "warm_tool_cache: %d tool(s) failed to initialise and will be UNAVAILABLE: %s",
            len(_failed_tools),
            ", ".join(_failed_tools),
        )
    logger.info("warm_tool_cache complete — %d tools cached, %d failed, index build started",
                len(_tool_cache), len(_failed_tools))


def ensure_tool_cache_warmed_if_empty(
    chat_manager=None,
    llm_service=None,
    tts_service=None,
    llm_model=None,
    event_queue=None,
    command_queue=None,
    confirmation_results_dict=None,
) -> None:
    """Warm the global tool cache once if it is still empty.

    Headless paths (e.g. isolated workflow \"Run step\") may construct a
    :class:`~distr.core.workflow_agent.WorkflowAgent` before the main agent
    startup has called :func:`warm_tool_cache`. Without this, :func:`load_tools`
    stays on the cold path and may expose fewer tools than a normal session.
    """
    with _cache_lock:
        if _tool_cache:
            return
    warm_tool_cache(
        chat_manager=chat_manager,
        llm_service=llm_service,
        tts_service=tts_service,
        llm_model=llm_model,
        event_queue=event_queue,
        command_queue=command_queue,
        confirmation_results_dict=confirmation_results_dict,
    )
    try:
        from distr.core.mcp.runtime import init_mcp_stack

        init_mcp_stack()
    except Exception:
        logger.debug(
            "init_mcp_stack from ensure_tool_cache_warmed_if_empty failed",
            exc_info=True,
        )


# Registry: (module_path, class_name) for each tool
# module_path is relative to distr.core.agent.tools
TOOL_REGISTRY = {
    # input/
    "SmartOpenTool":           ("input.navigation", "SmartOpenTool"),
    "OpenWindowTool":          ("input.navigation", "OpenWindowTool"),
    "OpenFileMenuTool":        ("input.navigation", "OpenFileMenuTool"),
    "OracleControlTool":       ("input.navigation", "OracleControlTool"),
    "ModeControlTool":         ("input.navigation", "ModeControlTool"),
    "ShortcutTool":            ("input.navigation", "ShortcutTool"),
    "WindowManagementTool":    ("input.window_management", "WindowManagementTool"),
    "TextEditingTool":         ("input.text_editing", "TextEditingTool"),
    "CaretMovementTool":       ("input.caret_movement", "CaretMovementTool"),
    "MouseMovementTool":       ("input.mouse_movement", "MouseMovementTool"),
    "MouseActionsTool":        ("input.mouse_actions", "MouseActionsTool"),
    "ComputerUseContextTool":  ("input.computer_use_context", "ComputerUseContextTool"),
    "ComputerUseTool":         ("input.computer_use", "ComputerUseTool"),
    "FunctionKeyTool":         ("input.function_keys", "FunctionKeyTool"),
    "SpecialKeyTool":          ("input.special_keys", "SpecialKeyTool"),
    "TypeTextTool":            ("input.type_text", "TypeTextTool"),
    "BaseJumpActTool":         ("input.base_jump_act", "BaseJumpActTool"),
    "BaseJumpFlightTool":      ("input.base_jump_flight", "BaseJumpFlightTool"),
    # clipboard/
    "ClipboardActionTool":     ("clipboard.clipboard_actions", "ClipboardActionTool"),
    "ReworkClipboardTool":     ("clipboard.rework_clipboard", "ReworkClipboardTool"),
    "SummarizeClipboardTool":  ("clipboard.summarize_clipboard", "SummarizeClipboardTool"),
    # media/
    "MediaControlTool":        ("media.media_control", "MediaControlTool"),
    "SaveAudioTool":           ("media.save_audio", "SaveAudioTool"),
    "AudioTranscriberTool":    ("media.audio_transcriber", "AudioTranscriberTool"),
    "VideoTranscriberTool":    ("media.video_transcriber", "VideoTranscriberTool"),
    "MediaIntakeTool":         ("media.media_intake_tool", "MediaIntakeTool"),
    "CutroomMobilePreviewTool": ("media.cutroom_mobile_tool", "CutroomMobilePreviewTool"),
    "TranscriptionDoctorTool": ("media.transcription_doctor", "TranscriptionDoctorTool"),
    "FileConverterTool":       ("media.file_converter", "FileConverterTool"),
    # files/
    "FileOperationsTool":      ("files.file_operations", "FileOperationsTool"),
    "OpenFileTool":            ("files.open_file", "OpenFileTool"),
    "DocumentExtractorTool":   ("files.document_extractor", "DocumentExtractorTool"),
    "PDFPageExtractorTool":    ("files.pdf_page_extractor", "PDFPageExtractorTool"),
    "IndexFolderTool":         ("files.index_folder", "IndexFolderTool"),
    "ConvertDocumentTool":     ("files.convert_document", "ConvertDocumentTool"),
    "SpreadsheetSurgeonTool":  ("files.spreadsheet_surgeon", "SpreadsheetSurgeonTool"),
    "MobileLifeTool":          ("integrations.mobile_life_tool", "MobileLifeTool"),
    # vision/
    "ScreenshotAnalyzerTool":  ("vision.screenshot_analyzer", "ScreenshotAnalyzerTool"),
    "VisionAnalyzerTool":      ("vision.vision_analyzer", "VisionAnalyzerTool"),
    "ImageGeneratorTool":      ("vision.image_generator", "ImageGeneratorTool"),
    "VideoGeneratorTool":      ("vision.video_generator", "VideoGeneratorTool"),
    # web/
    "WebSearchTool":           ("web.web_search", "WebSearchTool"),
    "WebFetchTool":            ("web.web_fetch", "WebFetchTool"),
    # actions/
    "CreateActionTool":        ("actions.create_action", "CreateActionTool"),
    # workflow automation tools
    "ListWorkflowsTool":          ("step_runner.workflow_tools", "ListWorkflowsTool"),
    "GetWorkflowTool":            ("step_runner.workflow_tools", "GetWorkflowTool"),
    "RunWorkflowTool":            ("step_runner.workflow_tools", "RunWorkflowTool"),
    "CancelWorkflowRunTool":      ("step_runner.workflow_tools", "CancelWorkflowRunTool"),
    "GetActiveWorkflowRunsTool":  ("step_runner.workflow_tools", "GetActiveWorkflowRunsTool"),
    "GetProjectStatusTool":       ("step_runner.workflow_tools", "GetProjectStatusTool"),
    "ScheduledActionTool":        ("step_runner.workflow_tools", "ScheduledActionTool"),
    "VisualBaselineTool":         ("step_runner.workflow_tools", "VisualBaselineTool"),
    "AddWorkflowStepTool":        ("step_runner.workflow_tools", "AddWorkflowStepTool"),
    "UpdateWorkflowStepTool":     ("step_runner.workflow_tools", "UpdateWorkflowStepTool"),
    "GenerateWorkflowTool":       ("step_runner.workflow_tools", "GenerateWorkflowTool"),
    "SpawnTicketWorkflowTool":    ("step_runner.workflow_tools", "SpawnTicketWorkflowTool"),
    "CreateStepRunnerTool":       ("step_runner.workflow_tools", "CreateStepRunnerTool"),
    "ResetWorkflowTool":          ("step_runner.workflow_tools", "ResetWorkflowTool"),
    "ClearWorkflowHistoryTool":   ("step_runner.workflow_tools", "ClearWorkflowHistoryTool"),
    "ContinueWorkflowTool":       ("step_runner.workflow_tools", "ContinueWorkflowTool"),
    "StartRecordingTool":      ("actions.start_recording", "StartRecordingTool"),
    "StopRecordingTool":       ("actions.stop_recording", "StopRecordingTool"),
    "PlayActionTool":          ("actions.play_action", "PlayActionTool"),
    "StopActionTool":          ("actions.stop_action", "StopActionTool"),
    "ListActionsTool":         ("actions.list_actions", "ListActionsTool"),
    "FindSkillTool":          ("skills.find_skill", "FindSkillTool"),
    "PushSkillTool":          ("skills.push_skill", "PushSkillTool"),
    # chat/
    "NewChatTool":             ("chat.new_chat", "NewChatTool"),
    "UpdateStepsTool":         ("chat.update_steps", "UpdateStepsTool"),
    "DispatchWorkstreamsTool": ("chat.dispatch_workstreams", "DispatchWorkstreamsTool"),
    "ClearChatTool":           ("chat.clear_chat", "ClearChatTool"),
    "OracleGlobeTool":         ("chat.oracle_globe", "OracleGlobeTool"),
    "OpenPageTool":            ("chat.open_page", "OpenPageTool"),
    "SelectThreadTool":        ("chat.select_thread", "SelectThreadTool"),
    "OpenThreadTool":          ("chat.select_thread", "OpenThreadTool"),
    "MessageAgentTool":        ("system.agent_workspace_tools", "MessageAgentTool"),
    "DelegateToDevelopmentTool": ("system.agent_workspace_tools", "DelegateToDevelopmentTool"),
    "CalendarBlocksTool":      ("system.agent_workspace_tools", "CalendarBlocksTool"),
    "SnippetsTool":            ("system.agent_workspace_tools", "SnippetsTool"),
    "DevelopmentOverviewTool": ("system.agent_workspace_tools", "DevelopmentOverviewTool"),
    "ChatBrowserTool":         ("system.agent_workspace_tools", "ChatBrowserTool"),
    "ReadConversationTool":    ("chat.read_conversation", "ReadConversationTool"),
    "ShowMermaidDiagramTool":  ("chat.show_mermaid_diagram", "ShowMermaidDiagramTool"),
    "YtdlpDownloadTool":       ("integrations.ytdlp_download", "YtdlpDownloadTool"),
    "TensologyWorkspaceTool":  ("integrations.tensology_workspace", "TensologyWorkspaceTool"),
    # system/
    "SystemInfoTool":          ("system.system_info", "SystemInfoTool"),
    "MachineControlTool":      ("system.machine_control", "MachineControlTool"),
    "BenchmarkModelsTool":     ("system.benchmark_models", "BenchmarkModelsTool"),
    "ManageModelPolicyTool":   ("system.manage_model_policy", "ManageModelPolicyTool"),
    "OrchestratorQualificationTool": ("system.orchestrator_qualification", "OrchestratorQualificationTool"),
    "DeveloperContextTool":    ("system.developer_context", "DeveloperContextTool"),
    "EcosystemScanTool":       ("system.ecosystem_scan", "EcosystemScanTool"),
    "BoardNotesTool":          ("system.board_notes", "BoardNotesTool"),
    "CodexThreadContextTool":  ("system.codex_thread_context", "CodexThreadContextTool"),
    "IdeThreadTool":           ("system.ide_thread", "IdeThreadTool"),
    "ProactiveOrchestratorTool": ("system.proactive_orchestrator", "ProactiveOrchestratorTool"),
    "WorkOpsTool": ("system.work_ops_tool", "WorkOpsTool"),
    "InitiativeAttentionTool": ("system.initiative_attention_tool", "InitiativeAttentionTool"),
    "ClientMailProposalTool": ("system.client_mail_proposal", "ClientMailProposalTool"),
    "SelfReviewTool":         ("system.self_review", "SelfReviewTool"),
    "MemorySearchTool":        ("system.memory_tools", "MemorySearchTool"),
    "MemoryReadTool":          ("system.memory_tools", "MemoryReadTool"),
    "MemoryAddTool":           ("system.memory_tools", "MemoryAddTool"),
    "MemoryEditTool":          ("system.memory_tools", "MemoryEditTool"),
    "InstallMCPServerTool":    ("system.self_improvement_tools", "InstallMCPServerTool"),
    "InstallSkillTool":        ("system.self_improvement_tools", "InstallSkillTool"),
    "AvatarSizeTool":          ("system.voice_visuals", "AvatarSizeTool"),
    "VoicePlayerTool":         ("system.voice_visuals", "VoicePlayerTool"),
    "ExitAppTool":             ("system.exit_app", "ExitAppTool"),
    "RestartAppTool":          ("system.restart_app", "RestartAppTool"),
    "WakeUpTool":              ("system.wake_up", "WakeUpTool"),
    "SpeakOnDesktopTool":      ("system.speak_on_desktop", "SpeakOnDesktopTool"),
    "ExecuteCodeTool":         ("system.execute_code", "ExecuteCodeTool"),
    "ListProjectsTool":        ("system.project_tools", "ListProjectsTool"),
    "GetProjectDetailsTool":   ("system.project_tools", "GetProjectDetailsTool"),
    "SwitchProjectTool":       ("system.project_tools", "SwitchProjectTool"),
    "QueryCurrentProjectTool": ("system.project_tools", "QueryCurrentProjectTool"),
    "DeactivateProjectTool":   ("system.project_tools", "DeactivateProjectTool"),
    "CreateProjectFromFolderTool": ("system.project_tools", "CreateProjectFromFolderTool"),
    "AddFilesToProjectTool":   ("system.project_tools", "AddFilesToProjectTool"),
    "CreateProjectTicketTool": ("system.project_tools", "CreateProjectTicketTool"),
    "CreateTicketAndOpenProjectTool": ("system.project_tools", "CreateTicketAndOpenProjectTool"),
    "SelfUpdateViaCursorTool": ("system.project_tools", "SelfUpdateViaCursorTool"),
    "OpenProjectTool":         ("system.project_tools", "OpenProjectTool"),
    "StartProjectTool":        ("system.project_tools", "StartProjectTool"),
    "OpenAndStartProjectTool": ("system.project_tools", "OpenAndStartProjectTool"),
    # integrations/
    "GoogleWorkspaceTool":     ("integrations.google_workspace_tool", "GoogleWorkspaceTool"),
    "DelegatedWorkflowTool": ("integrations.delegated_workflow", "DelegatedWorkflowTool"),
    "MarkdownToGoogleDocTool": ("integrations.markdown_to_google_doc", "MarkdownToGoogleDocTool"),
    "UploadDocToGoogleTool":   ("integrations.upload_doc_to_google", "UploadDocToGoogleTool"),
    "SendMessageToTelegramTool": ("integrations.send_message_to_telegram", "SendMessageToTelegramTool"),
    "SendFileToTelegramTool":  ("integrations.send_file_to_telegram", "SendFileToTelegramTool"),
    "SendVoiceNoteToTelegramTool": ("integrations.send_voice_note_to_telegram", "SendVoiceNoteToTelegramTool"),
    "WhatsAppToolkitTool": ("integrations.whatsapp_toolkit", "WhatsAppToolkitTool"),
    "GitOperationsTool":       ("integrations.git_operations", "GitOperationsTool"),
    "CreateCursorTicketTool":  ("integrations.create_cursor_ticket", "CreateCursorTicketTool"),
    "KanbanTicketTool":        ("integrations.kanban_ticket", "KanbanTicketTool"),
    "PlaywrightTool":          ("integrations.playwright_tool", "PlaywrightTool"),
    "PiAgentTool":             ("integrations.pi_agent", "PiAgentTool"),
    # meta/
    "BuildToolTool":           ("artifacts", "BuildToolTool"),
    "CallDomainTool":          ("call_domain_tool", "CallDomainTool"),
    "RequestToolTool":         ("request_tool", "RequestToolTool"),
    "TerminalOverviewTool":     ("integrations.terminal_overview", "TerminalOverviewTool"),
    "DevelopmentControlTool":   ("integrations.development_control", "DevelopmentControlTool"),
    "PlanningTool":             ("system.planning_tool", "PlanningTool"),
    "LayaSubmitTool":           ("integrations.laya_submit", "LayaSubmitTool"),
    "LayaSubmissionStatusTool": ("integrations.laya_submit", "LayaSubmissionStatusTool"),
}

_BASE_PACKAGE = "distr.core.agent.tools"

# Use-case descriptions for semantic retrieval — one sentence per tool.
# Keys match TOOL_REGISTRY class names; values are verb-phrase sentences
# describing what the tool does and when to use it.
TOOL_DESCRIPTIONS: dict[str, str] = {
    # input/
    "SmartOpenTool": "Open a URL in the browser, launch a desktop application by name, or open a file with its default app. Use for: open Chrome, open Spotify, open a website, launch an app.",
    "OpenWindowTool": "Switch focus to an already-running application window. Use for: switch to Chrome, bring up Finder, focus on VS Code.",
    "OpenFileMenuTool": "Open the File menu in the currently active application window.",
    "OracleControlTool": "Show, hide, minimize, or restore the Oracle assistant overlay on the desktop.",
    "ModeControlTool": "Switch the assistant between different interaction modes such as voice, chat, or silent.",
    "ShortcutTool": "Execute a keyboard shortcut like Cmd+S, Ctrl+Z, or any multi-key combination in the active app.",
    "WindowManagementTool": "Minimize, restore, maximize, fullscreen, focus, hide, or close the live frontmost or named window; move it to a named display or macOS Space; switch desktops/Spaces.",
    "TextEditingTool": "Perform text editing operations such as copy, paste, cut, select all, undo, redo, or delete.",
    "CaretMovementTool": "Move the text cursor using arrow keys, page up/down, home, or end in the active editor.",
    "MouseMovementTool": "Move the mouse pointer to a specific position, screen corner, or relative direction on the desktop.",
    "MouseActionsTool": "Perform mouse clicks (left, right, double) and scroll up or down at the current cursor position.",
    "ComputerUseContextTool": "Read or clear shared computer-use context (latest observation, located target, and last executed action) to coordinate step-by-step UI automation.",
    "ComputerUseTool": "Autonomously complete a multi-step desktop task (move/focus windows, open apps, type into documents, click UI). Prefers OS window ops over mouse; falls back to screenshot-action-verify for visual targets.",
    "FunctionKeyTool": "Press a function key from F1 through F12 in the active application.",
    "SpecialKeyTool": "Press any keyboard key: Enter, Space, Tab, Escape, arrows, F1-F24, letters, numbers, modifiers, and more.",
    "TypeTextTool": "Type out text character by character into the currently focused input field or editor.",
    "BaseJumpActTool": (
        "Act on or visually annotate live macOS apps and browser windows on screen (click, draw arrows/boxes/circles, "
        "highlight UI controls, type/fill fields, select browser tabs, focus windows, scroll, verify screen state) "
        "using Basejump's non-cursor-stealing background input, accessibility+vision target resolver, and mandatory verification."
    ),
    "BaseJumpFlightTool": (
        "Start, check, pause, resume, or stop a Basejump Flight Plan for desktop supervision. "
        "Use only for explicit Base Jump or Flight Plan requests. "
        "Do not use for work-status questions such as what's in flight, what's running, or what's in progress."
    ),
    # input/accessibility_tree
    "GetWindowTreeTool": "Get the accessibility tree of the frontmost window to inspect UI elements, buttons, text fields, and their hierarchy.",
    "GetDesktopSnapshotTool": "Refresh a compact ambient desktop summary (frontmost app and window title). Prefer this over screenshots for 'what am I looking at'; use get_window_tree for targeting.",
    "ListWindowsTool": "List visible desktop windows with pid, process name, title, and bounds. Use before focusing or snapping a named app such as Terminal.",
    "FocusWindowTool": "Bring a named window to the foreground by pid, process_name, or title. Prefer this over clicking the title bar.",
    "LaunchAppTool": "Launch an application by name (Terminal, TextEdit, Google Chrome) via the sidecar.",
    "SetWindowBoundsTool": "Move or snap a window with OS APIs: snap left/right/center/maximize on any display, or set x,y,w,h. Identify the window by pid or process_name.",
    "FindElementTool": "Find a specific UI element in the accessibility tree by role, title, or description.",
    "MoveToElementTool": "Move the mouse cursor to a specific UI element identified by its accessibility tree ID.",
    "ClickElementTool": "Click a specific UI element identified by its accessibility tree ID.",
    # clipboard/
    "ClipboardActionTool": "Explain, elaborate on, or read aloud the currently selected text or clipboard contents using the LLM.",
    "ReworkClipboardTool": "Rewrite and improve the selected text or clipboard contents using an LLM and paste the result back.",
    "SummarizeClipboardTool": "Summarize the selected text or clipboard contents using an LLM and optionally paste or read the summary.",
    # media/
    "MediaControlTool": "Control media playback and audio volume: play, pause, stop, next track, previous track, what is playing, set exact or max Mac system volume or Spotify/Apple Music volume (0-100%), turn volume up or down, mute, unmute, check volume, or refresh a browser page.",
    "SaveAudioTool": "Render text (the 'content' argument) or clipboard contents to speech in the selected agent's voice and save it as an MP3 or WAV audio file on Desktop or Downloads. Use for 'create an audio file on my desktop' / 'save this as audio'.",
    "AudioTranscriberTool": "Transcribe audio files like MP3, M4A, or WAV to text using AssemblyAI or Whisper.",
    "VideoTranscriberTool": "Extract audio from a video file and transcribe it to text with speaker diarization support.",
    "MediaIntakeTool": (
        "Download a public or authorized HTTP(S) media URL (YouTube, podcast, social video) to Downloads, "
        "strip audio to MP3/M4A/WAV, or transcribe it locally."
    ),
    "CutroomMobilePreviewTool": (
        "Compress a local Cutroom render into a <=18 MB 720p faststart preview for Telegram and build "
        "a review card with single-use inline export/revision buttons."
    ),
    "TranscriptionDoctorTool": (
        "Check speech-to-text setup: saved Settings choice, ffmpeg, file backends. "
        "Returns a short voice-safe summary then REFERENCE: technical lines — speak only the part above REFERENCE."
    ),
    "FileConverterTool": "Convert files between formats including audio, video-to-audio, image format conversion, and audio-to-text transcription.",
    # files/
    "FileOperationsTool": "Find files by name within one folder or mounted volume, or list, create, write, read, delete single files only (not folders), copy, and move files. Find returns paths without opening files; bulk/recursive delete is disabled.",
    "OpenFileTool": "Find a file by name across common folders using fuzzy matching and open it with the default application.",
    "DocumentExtractorTool": "Extract and read text content from PDFs, Word documents, Excel spreadsheets, ZIP/RAR archives, and plain text files.",
    "PDFPageExtractorTool": "Find a PDF by name and extract text from a specific page number.",
    "IndexFolderTool": "Index a dropped folder into the RAG system for semantic search and querying of its contents.",
    "ConvertDocumentTool": "Convert a Markdown file to PDF, DOCX, or Google Doc with proper formatting, tables, and Mermaid diagrams.",
    "SpreadsheetSurgeonTool": "Edit a local .xlsx or .csv spreadsheet (add computed formula columns, highlight rows below a threshold) and save the updated workbook.",
    "MobileLifeTool": "Create tappable .vcf contact cards, .ics calendar invites, or append parsed receipts to ~/Documents/DecisionsExpenses.xlsx.",
    # vision/
    "ScreenshotAnalyzerTool": "Capture a screenshot of the desktop or a specific screen. THREE MODES: 1) Analysis — capture and analyze with vision LLM. 2) Direct send — capture and send to Telegram. 3) Capture-only — capture and return file path for chaining to other tools (save to folder, attach to ticket, send to pi agent, send to Telegram). Use for: take a screenshot, what do you see, screenshot and save, screenshot and attach to ticket, screenshot and send to pi, push to CLI.",
    "VisionAnalyzerTool": "Analyze a dropped or specified image file using a vision-enabled LLM to describe its contents.",
    "ImageGeneratorTool": "Generate an image from a text description using an image generation LLM and save it to disk.",
    "VideoGeneratorTool": "Generate a short video clip from a text prompt via Pixazo and save it to disk.",
    # web/
    "WebSearchTool": "Search the web, Google, or the internet for current information, news, facts, or answers.",
    "WebFetchTool": "Fetch, read, or extract the text content of a web page given its URL.",
    # actions/
    "CreateActionTool": "Record a new reusable macro action that can be replayed later to automate repetitive tasks.",
    # workflow builder (AutoWorkflow) tools
    "ListWorkflowsTool": "List all saved workflows with optional filtering by status or search term.",
    "GetWorkflowTool": (
        "Retrieve full workflow details: steps, per-step config, run history, and wait/pause/approval "
        "settings for each step. Use workflow_id from list_workflows or REFERENCE. Prefer this over "
        "request_tool when the user asks whether steps pause, wait for confirmation, or what a workflow does."
    ),
    "RunWorkflowTool": "Start a new run of a workflow, executing its steps in order.",
    "CancelWorkflowRunTool": "Cancel an in-progress workflow run by its run ID.",
    "GetActiveWorkflowRunsTool": "List active workflow runs with run IDs, statuses, and current step names so the agent can recover workflow context before continue or status actions.",
    "GetProjectStatusTool": (
        "Get the current status, recent activity, and health summary of a project, "
        "or an all-projects summary of running, failed, and queued work when no project is named. "
        "Use for 'what's in flight', 'what's running', 'what's in progress', and 'what's on the go'."
    ),
    "ScheduledActionTool": "Create, preview, list, cancel, disable, enable, or reschedule simple scheduled desktop actions.",
    "VisualBaselineTool": "Create, list, or retrieve Orchestrator visual baseline sets and reference screens for UI quality validation.",
    "AddWorkflowStepTool": "Add a new step to an existing workflow at a specified position.",
    "UpdateWorkflowStepTool": "Update the configuration of an existing workflow step.",
    "GenerateWorkflowTool": "Auto-generate a complete workflow from a natural language description of the desired process.",
    "SpawnTicketWorkflowTool": "Create and start a ticket workflow from a loop preset when none exists yet.",
    "CreateStepRunnerTool": "Create a workflow or step-runner automation from a natural language instruction.",
    "ResetWorkflowTool": "Reset a workflow to its initial state, clearing all step statuses and run data.",
    "ClearWorkflowHistoryTool": "Clear the run history of a workflow while keeping its step definitions intact.",
    "ContinueWorkflowTool": "Resume a paused or waiting workflow run, optionally providing user input.",
    "StartRecordingTool": "Start recording user interactions to create a replayable macro action.",
    "StopRecordingTool": "Stop the current macro recording session and save the recorded action.",
    "PlayActionTool": "Run a saved custom action by name, or play back a recorded action.",
    "StopActionTool": "Stop a currently playing macro action mid-execution.",
    "ListActionsTool": "List my custom actions, including saved and recorded actions I can run.",
    "FindSkillTool": "Search and find skills by capability, or list all skills. Use when: find a skill for X, suggest a skill, what skills do we have, is there a skill for Docker/testing/security. No query = list all; with query = relevance-scored search.",
    "PushSkillTool": "Push a skill to a project's CLI (pi default). Copies SKILL.md to .pi/skills/. Pass instructions with the user's how-to-use wording (USER_INTENT.md); ask one question if they have not said how they want to use it. Same flow as Skills UI push.",
    # chat/
    "NewChatTool": "Start a new conversation, new chat, or fresh chat session.",
    "UpdateStepsTool": "Create or update the live step-by-step progress checklist for multi-step work in the active chat or thread.",
    "DispatchWorkstreamsTool": "Split a large multi-part request into 2 to 6 parallel Development threads and track every workstream live in the parent checklist.",
    "ClearChatTool": "Clear, wipe, or delete all messages from the current chat conversation.",
    "OracleGlobeTool": "Control the Oracle globe overlay appearance, animations, and visual state on the desktop.",
    "OpenPageTool": "Open a specific page in the DecisionsAI app: chat, settings, preferences, actions, skills, projects, workflows, docs, activity log, audio, models, skins, or about. For the generic ticket board page only. To open a specific local/Jira/Trello board, use create_ticket action=open_board instead.",
    "SelectThreadTool": "Select and highlight a thread (latest, id, or title words) in the web UI left sidebar, Development by default or Chat; opens it in the browser if no tab is open. Use for 'select the latest thread', 'select thread 1798'.",
    "OpenThreadTool": "Open a thread page (latest, id, or title words) in the default browser, Development by default or Chat. Use for 'open my most recent thread' or when the web UI is not open.",
    "MessageAgentTool": "Send a message to another Decisions agent by name and get its reply (ask, tell, check with, delegate to another agent).",
    "DelegateToDevelopmentTool": "Delegate a coding, debugging, or multi-step implementation task into a durable Development thread (orchestrate mode by default).",
    "CalendarBlocksTool": "List, create, update or delete time blocks on the Decisions Calendar (/calendar).",
    "SnippetsTool": "List, read, create, update or delete the user's text snippets.",
    "ChatBrowserTool": "Drive a real signed-in Chrome: open a website or URL, read or extract the page, screenshot, click or type (with approval).",
    "DevelopmentOverviewTool": "Read-only overview of Development: projects, recent threads, work items, lanes and timers.",
    "ShowMermaidDiagramTool": "Open the Mermaid diagram viewer. With mermaid_code: render that diagram. With empty mermaid_code: open the viewer (last diagram or blank editor). Use open_page page='diagram viewer' when the user only asks to open the viewer.",
    "YtdlpDownloadTool": "Download YouTube or video URLs with yt-dlp and open Download Manager for live progress, speed, and ETA. Use when user asks to download videos or save YouTube links.",
    # system/
    "SystemInfoTool": "Retrieve DecisionsAI configuration: active LLM providers and models, TTS voice, STT engine, audio devices, and listening mode.",
    "MachineControlTool": "Control and check the local Mac/machine: screen brightness (up, down, exact percent, max), dark mode or light mode, battery level, CPU, memory, disk space, Wi-Fi on/off/status, lock screen, sleep display, and macOS System Settings panes.",
    "AvatarSizeTool": "Resize the Oracle avatar on the desktop (bigger, smaller, or exact pixel size).",
    "VoicePlayerTool": "Turn the speaking voice player pill on or off, resize it, or lock/unlock its proportion to the avatar.",
    "BenchmarkModelsTool": "Answer questions about the latest and best AI models using the curated multi-source benchmark cache, including rankings, pricing, latency, speed, and context window.",
    "ManageModelPolicyTool": "Preview or apply editable global and per-workflow provider/model routing, including Auto live-catalog selection and pinned step assignments.",
    "OrchestratorQualificationTool": "Report orchestrator production readiness, autonomy evidence, acceptance scenarios, and capability-specific provider/model certification.",
    "DeveloperContextTool": "Inspect the active developer workflow context: current project, board, tickets, workflow runs, and skill recommendations before ticket/workflow/delegation decisions.",
    "EcosystemScanTool": "Scan all boards and projects for health issues: unscoped tickets, missing folders, empty current lanes, and workflow/board name index.",
    "BoardNotesTool": "Read, create, edit, append to, or delete ticket board scratchpad notes in the kanban board area (not MEMORY.md). Actions: list, create, update, append, delete.",
    "CodexThreadContextTool": "Load a matching local Codex conversation transcript for project context, ticket creation, plans, skill handoffs, or follow-up replies instead of asking the user to paste the thread.",
    "IdeThreadTool": "List, read, check status, prompt, or amend Codex and Cursor IDE threads (transcripts, bridge sessions, CLI follow-ups).",
    "ProactiveOrchestratorTool": (
        "Scan Gmail, Slack, WhatsApp, Telegram, Trello, Jira, and board-derived work signals, "
        "build daily plans from connected work intelligence, prioritize important items, match them to projects and recent Codex/Cursor context, "
        "and dispatch approved work to Codex, Cursor, Pi, or the configured project backend."
    ),
    "WorkOpsTool": (
        "Operate the work loop: intake Jira/email batches onto the Ticket Board, run tickets via project CLI or workflow, "
        "check lifecycle status, show humanized client drafts, and approve client sends. "
        "Telegram remains Send/Revise/Leave. Prefer this over inventing a chat-stream CLI."
    ),
    "ClientMailProposalTool": (
        "Check whether an email or client ticket is already a proposal, or turn it into one: finds the mail read only, "
        "investigates, files one curated proposal in Incoming and Telegram, and waits for approval. Never sends to a client."
    ),
    "SelfReviewTool": (
        "Review yourself when the user says 'review yourself' or asks how you can improve: reads the previous day's "
        "logs, sessions, lane changes, timers, proposals and deliveries, detects recurring mistakes, writes a dated "
        "report with ranked value ideas, and files the top findings as advice proposals. Debug mode only; never edits code."
    ),
    "InitiativeAttentionTool": (
        "Durably ignore or un-ignore a client or project, set a focus, or link an email address/account to a project; "
        "lists what is set aside and which clients are still waiting."
    ),
    "MemorySearchTool": "Search distilled long-term MEMORY.md sections for facts and preferences using keyword relevance.",
    "MemoryReadTool": "Read line ranges from cross-chat AGENT.md, USER.md, MEMORY.md, or EVENTS.md persistent files.",
    "MemoryAddTool": "Append a new section to MEMORY.md or USER.md with confirmation when file-change prompts are enabled.",
    "MemoryEditTool": "Append or replace sections in USER.md or AGENT.md, or append-only to MEMORY.md; cannot replace MEMORY.md.",
    "InstallMCPServerTool": "Queue adding a new MCP server entry for user approval; after approve, merges into mcp_config.json with duplicate-name checks.",
    "InstallSkillTool": "Queue cloning an https Git skill repo into bundled DecisionsAI skills for user approval; requires git at approve time and SKILL.md at repo root.",
    "ExitAppTool": "Quit and close the DecisionsAI desktop application.",
    "RestartAppTool": "Restart the DecisionsAI desktop application to apply updates or recover from errors.",
    "WakeUpTool": "Wake the computer from sleep or activate the display when the screen is off.",
    "SpeakOnDesktopTool": "Speak a text message aloud on the desktop using text-to-speech, used as a remote intercom from Telegram.",
    "ExecuteCodeTool": "Write and run Python or shell code, scripts, or commands to perform tasks, calculations, or automation.",
    "ListProjectsTool": "List all registered projects with their names, paths, and active status.",
    "GetProjectDetailsTool": "Get detailed information about a specific project including its files, settings, and configuration.",
    "SwitchProjectTool": "Switch the active project context to a different registered project.",
    "QueryCurrentProjectTool": "Query information about the currently active project and its configuration.",
    "DeactivateProjectTool": "Deactivate the currently active project, returning to the default context.",
    "CreateProjectFromFolderTool": "Register a new project from an existing folder on disk.",
    "AddFilesToProjectTool": "Add files or directories to an existing project's tracked file set.",
    "CreateProjectTicketTool": "Create a legacy .tickets work item in the active project ONLY for explicit work instructions. Never use for listing Jira/Trello/Kanban tickets (use create_ticket).",
    "CreateTicketAndOpenProjectTool": "Create a .tickets work item from the user instruction and open the active project in Cursor/VS Code in one action.",
    "SelfUpdateViaCursorTool": "Developer-only guarded utility for autonomous project bug fixing through Cursor: checks active project path, .env presence, DEBUG=True, and cursor CLI; then creates a self-update ticket and opens the project.",
    "OpenProjectTool": "Open a project's folder in the system file manager or IDE.",
    "StartProjectTool": "Start a project by running its configured start command or script.",
    "OpenAndStartProjectTool": "Open a project folder and immediately run its start command in one step.",
    # integrations/
    "GoogleWorkspaceTool": (
        "Interact with Google Workspace: Gmail, Google Calendar (create_calendar_event with recurrence and reminders, "
        "update_calendar_event, update_calendar_events_batch, delete_calendar_event with delete_series, delete_calendar_events_batch, "
        "delete_calendar_events_matching for bulk filtered deletes with optional dry_run, "
        "create_calendar_events_batch, get_calendar_event, get_calendar_events with query/summary_prefix/summary_contains/single_events, "
        "get_schedule_tomorrow, get_schedule_this_week), Google Drive, Google Docs. "
        "Use create_calendar_events_batch for multi-day protocols, update_calendar_events_batch to shift/edit multiple events in one call, and delete_calendar_events_matching for bulk removal."
    ),
    "TensologyWorkspaceTool": (
        "Use the configured Tensology API to read or draft Mailshot email or move one email to Bin "
        "(delete_mail), and for customer/project synchronization, "
        "calendar time entries, and invoices. Draft mail by default and require explicit user approval before send."
    ),
    "DelegatedWorkflowTool": (
        "Plan and record complex delegated remote workflows from Telegram, desktop, or chat: email/document intake, "
        "attachment scoping, browser/desktop actions, Codex/Cursor handoff, roadblocks, approvals, and resumable execution."
    ),
    "MarkdownToGoogleDocTool": "Convert Markdown content from the clipboard into a formatted Google Doc and open it in the browser.",
    "UploadDocToGoogleTool": "Upload a local DOC or DOCX file to Google Drive as a Google Doc.",
    "SendMessageToTelegramTool": "Send a text message directly to the user's phone via Telegram.",
    "SendFileToTelegramTool": "Send a file or image to a Telegram user or group chat.",
    "SendVoiceNoteToTelegramTool": "Record or convert text to a voice note and send it via Telegram.",
    "WhatsAppToolkitTool": (
        "Search and read WhatsApp contacts, messages, screenshots, and cached media; analyze image media; "
        "save an unsent reply draft; and send only a draft carrying its approval token plus explicit user approval. "
        "Draft and publish own WhatsApp Status text, images, or videos with an explicit audience and exact-content approval."
    ),
    "GitOperationsTool": "Perform Git operations like clone, pull, push, commit, diff, log, and browse GitHub repositories.",
    "CreateCursorTicketTool": "Create a Cursor plugin handoff only when the user explicitly asks for Cursor. In DEBUG=True only, 'make a ticket for Decisions/DecisionsAI' writes a DecisionsAI Cursor handoff; ordinary ticket requests use create_ticket.",
    "KanbanTicketTool": (
        "Create, update, list, move, or manage tickets, tasks, or cards on project ticket boards, including external "
        "Jira and Trello boards/tickets. Use action=open_board to open the Ticket Board UI in the browser with the "
        "correct deep link for a local, Jira, or Trello board (do not guess URLs or use smart_open). Also handles "
        "WhatsApp work intake in order: sync relay messages, list latest activity, preview a project or board's "
        "linked WhatsApp feed, list contacts/senders, list chats, read messages, find likely work-related WhatsApp "
        "messages, mark messages handled/unhandled, snapshot WhatsApp messages into tickets after confirmation, leave "
        "reply drafts in the WhatsApp composer for user review, and send WhatsApp replies to a contact/chat after "
        "confirmation."
    ),
    "PlaywrightTool": "Run browser automation scripts using Playwright to interact with web pages, fill forms, and scrape data.",
    "PiAgentTool": "Delegate coding and query tasks to the pi AI coding agent. Sends the instruction to pi, waits for the result, and returns it. Use for any project-level code, query, or terminal task. Can also send screenshot file paths for pi to read and analyze — include the full file path in the instruction. Use when the user says: send screenshot to pi, push to CLI, screenshot and send to pi, analyze this screenshot in context of my project.",
    "TerminalOverviewTool": "Get the current state of a project's terminal session — last command and output. Use when the user asks about terminal activity.",
    "DevelopmentControlTool": (
        "Inspect and manage Development threads, workflows, automations, Incoming messages, Incoming proposals "
        "(harvest, list, accept, queue, run, dismiss, list dismissed, restore), and Reports from desktop, remote app, or Telegram."
    ),
    "ReadConversationTool": "Read recent messages of another conversation: a chat agent's chat by name (e.g. what I said to Uncle Roger), or a chat or thread by id or title. Read-only.",
    "PlanningTool": "Read a project's Plan from Development Planning: plan inventory, interfaces, data and documents sections. Read-only. Use for plan status and what the plan says.",
    "LayaSubmitTool": "Hand a request to Laya: route it to a project, select or create a Chat thread, dispatch the agent turn and stream progress.",
    "LayaSubmissionStatusTool": "Get the status of a Laya submission by id (routed, dispatched, done, failed) with project and thread.",
    # meta/
    "BuildToolTool": "Build, validate, freeze, register, and reuse a missing deterministic capability or multi-step action sequence when existing tools cannot complete the request.",
    "CallDomainTool": "Invoke a domain-specific tool surfaced in <turn_context> by passing its tool_name and arguments object.",
    "RequestToolTool": "Request a tool that is not currently available in your active tool set when you need a capability you don't have access to.",
    # sidecar (screen intelligence, Python execution, physical interaction)

    "RunPythonTool": "Execute arbitrary Python code on the user's machine for complex tasks without dedicated tools: batch file operations, image processing, data transformation, web scraping, GUI automation. Optional pip install of packages before execution.",
    "DragToTool": "Drag from one position to another using element IDs from get_window_tree or raw screen coordinates. Supports element-to-element, element-to-coordinate, and coordinate-to-coordinate dragging.",
    "ScrollTool": "Scroll at the current mouse position or at specified coordinates. Supports up, down, left, right directions with configurable scroll amount.",
    "WaitForElementTool": "Wait until a UI element appears in the accessibility tree, polling repeatedly until found or timeout. Find by name, control_type, or app_name."
}


def _get_tool_class(name: str):
    """Dynamically import and return a tool class by registry name."""
    submodule, class_name = TOOL_REGISTRY[name]
    module = importlib.import_module(f"{_BASE_PACKAGE}.{submodule}")
    return getattr(module, class_name)


def load_tools(chat_manager=None, filter_methods: Optional[List[str]] = None, use_navigation_tools: bool = True, llm_service=None, tts_service=None, llm_model=None, event_queue=None, command_queue=None, confirmation_results_dict=None, user_message: str | None = None, model_name: str | None = None) -> List:
    """
    Load all tools from actions.config.json and specialized navigation tools.

    When *user_message* is provided and the tool cache is populated, the
    function delegates to the semantic Tool_Retriever to select only the
    most relevant tools.  Otherwise it falls back to instantiating all
    tools (backward-compatible behaviour).

    Args:
        chat_manager: Optional chat manager instance to pass to tools
        filter_methods: Optional list of method prefixes to filter (e.g., ['windows.', 'shortcuts.'])
        use_navigation_tools: If True, include specialized navigation tools for better natural language handling
        user_message: Optional user message for semantic retrieval-based tool selection
        model_name: Optional model name for tier classification

    Returns:
        List of tool instances (mix of BaseActionTool and specialized tools)
    """
    # --- Retrieval path: when user_message is provided and cache is warm ---
    # The cache path returns tools from the warm cache. Sidecar and accessibility
    # tools are already populated in the cache by warm_tool_cache(). When a
    # user_message is present, semantic retrieval narrows the set to the most
    # relevant tools; otherwise all cached tools are returned.  This single
    # unified path eliminates the dual code-path gap where sidecar tools could
    # be silently absent.
    if _tool_cache:
        from distr.core.agent.tool_retriever import get_tool_retriever

        if user_message:
            names = get_tool_retriever().retrieve(user_message, model_name or "")
            if names is None:
                # Kill switch active or index not ready — fall back to all cached tools
                return get_warmed_tools_list()
            resolved: List = []
            for name in names:
                tool = get_cached_tool(name)
                if tool is not None:
                    resolved.append(tool)
                else:
                    logger.error("Retriever returned tool name %r but it is not in the cache — skipping", name)
            return resolved
        else:
            return get_warmed_tools_list()

    # --- Cold path: only reached when warm_tool_cache has not run yet ---

    tools = []
    navigation_tools_count = 0

    # Add specialized tools first (these handle natural language better)
    logger.info(f"load_tools called with use_navigation_tools={use_navigation_tools}")
    if use_navigation_tools:
        logger.info("Loading specialized tools...")
        specialized_tools = []
        tool_definitions = _get_tool_definitions(
            chat_manager=chat_manager,
            llm_service=llm_service,
            tts_service=tts_service,
            llm_model=llm_model,
            event_queue=event_queue,
            command_queue=command_queue,
            confirmation_results_dict=confirmation_results_dict,
        )

        # Load each tool individually to catch which one fails
        for tool_name, kwargs in tool_definitions:
            try:
                tool_class = _get_tool_class(tool_name)
                tool = tool_class(**kwargs)
                specialized_tools.append(tool)
                logger.debug(f"Loaded {tool_name}: {tool.name}")
            except Exception as e:
                missing = str(e).lower()
                if isinstance(e, ModuleNotFoundError) or "pyautogui" in missing or "no module named" in missing:
                    logger.warning("Skipping optional tool %s: %s", tool_name, e)
                    continue
                logger.error(f"FAILED to load {tool_name}: {e}", exc_info=True)
                import traceback
                traceback.print_exc()
                # Continue loading other tools even if one fails

        if specialized_tools:
            tools.extend(specialized_tools)
            navigation_tools_count = len(specialized_tools)
            logger.info(f"Loaded {navigation_tools_count} specialized tools (out of {len(tool_definitions)} attempted)")
            tool_names = [t.name for t in specialized_tools]
            logger.info(f"Specialized tool names: {tool_names}")
            if "screenshot_analyzer" in tool_names:
                logger.info("screenshot_analyzer successfully loaded in specialized tools")
            else:
                logger.error(f"screenshot_analyzer NOT in specialized tools! Available: {tool_names}")
        else:
            logger.error("NO specialized tools loaded! All tool loading failed!")
    else:
        logger.debug("use_navigation_tools is False - skipping specialized tools")

    # Accessibility tree tools (sidecar-powered, optional — only if sidecar is running)
    accessibility_tools = [
        ("GetWindowTreeTool",  ("input.accessibility_tree", "GetWindowTreeTool"),  {}),
        ("FindElementTool",    ("input.accessibility_tree", "FindElementTool"),    {}),
        ("MoveToElementTool",  ("input.accessibility_tree", "MoveToElementTool"),  {}),
        ("ClickElementTool",   ("input.accessibility_tree", "ClickElementTool"),   {}),
        ("GetDesktopSnapshotTool", ("input.accessibility_tree", "GetDesktopSnapshotTool"), {}),
        ("ListWindowsTool",    ("input.window_ops", "ListWindowsTool"),            {}),
        ("FocusWindowTool",    ("input.window_ops", "FocusWindowTool"),            {}),
        ("LaunchAppTool",      ("input.window_ops", "LaunchAppTool"),              {}),
        ("SetWindowBoundsTool", ("input.window_ops", "SetWindowBoundsTool"),       {}),
    ]
    for tool_name, (submodule, class_name), kwargs in accessibility_tools:
        try:
            import importlib as _il
            mod = _il.import_module(f"{_BASE_PACKAGE}.{submodule}")
            cls = getattr(mod, class_name)
            tools.append(cls(**kwargs))
            logger.debug("Loaded accessibility tool: %s", tool_name)
        except Exception as e:
            logger.debug("Skipped %s (sidecar not available): %s", tool_name, e)

    # Extended sidecar tools (screen intelligence, python executor, drag, scroll, wait)
    sidecar_extended_tools = [

        ("RunPythonTool",        ("input.sidecar_tools", "RunPythonTool"),        {}),
        ("DragToTool",           ("input.sidecar_tools", "DragToTool"),           {}),
        ("ScrollTool",           ("input.sidecar_tools", "ScrollTool"),           {}),
        ("WaitForElementTool",   ("input.sidecar_tools", "WaitForElementTool"),   {}),
    ]
    for tool_name, (submodule, class_name), kwargs in sidecar_extended_tools:
        try:
            import importlib as _il
            mod = _il.import_module(f"{_BASE_PACKAGE}.{submodule}")
            cls = getattr(mod, class_name)
            tools.append(cls(**kwargs))
            logger.debug("Loaded sidecar tool: %s", tool_name)
        except Exception as e:
            logger.debug("Skipped %s (sidecar not available): %s", tool_name, e)

    logger.info(f"Loaded {len(tools)} total tools")
    return tools
