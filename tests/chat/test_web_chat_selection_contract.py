import subprocess
from pathlib import Path


CHAT_JS = (
    Path(__file__).resolve().parents[2]
    / "distr"
    / "gui"
    / "web"
    / "static"
    / "chat"
    / "js"
    / "chat.js"
)
CHAT_HTML = (
    Path(__file__).resolve().parents[2]
    / "distr"
    / "gui"
    / "web"
    / "templates"
    / "chat"
    / "chat.html"
)
CHAT_CSS = (
    Path(__file__).resolve().parents[2]
    / "distr"
    / "gui"
    / "web"
    / "static"
    / "chat"
    / "css"
    / "chat.css"
)
CHAT_ROUTES = (
    Path(__file__).resolve().parents[2]
    / "distr"
    / "gui"
    / "web"
    / "routes"
    / "chat.py"
)


def _chat_js_source() -> str:
    js_dir = CHAT_JS.parent
    return "\n".join(
        (js_dir / name).read_text(encoding="utf-8")
        for name in (
            "chat.js",
            "chat-realtime.js",
            "chat-sidebar.js",
            "chat-messages.js",
            "chat-messaging.js",
            "chat-config-modal.js",
            "chat-roster.js",
            "chat-modal-skins.js",
            "chat-turn-activity.js",
        )
    )


def _chat_html_source() -> str:
    return CHAT_HTML.read_text(encoding="utf-8")


def test_stop_work_control_is_reserved_for_tool_or_workflow_activity() -> None:
    script = _chat_js_source()
    html = _chat_html_source()

    assert "function turnHasWorkActivity(turn)" in script
    assert "type.startsWith('tool_')" in script
    assert "metadata.source === 'workflow'" in script
    stop_guard = script.split("function canStopActiveWork() {", 1)[1].split("}", 1)[0]
    assert "loadedChatId === currentChatId" in stop_guard
    assert "turnHasActiveWork(currentActiveTurn)" in stop_guard
    assert "if (stop) stop.hidden = isViewOnly || !canStopActiveWork()" in script
    assert "streaming || currentActiveTurn" not in script
    assert "refreshTurnStateAfterResponse(msg.chat_id)" in script
    assert ">Stop work</span>" in html
    assert 'title="Stop active tool or workflow work"' in html


def _chat_css_source() -> str:
    return CHAT_CSS.read_text(encoding="utf-8")


def _chat_routes_source() -> str:
    chat_dir = CHAT_ROUTES.parent / "chat"
    return "\n".join(p.read_text(encoding="utf-8") for p in sorted(chat_dir.glob("*.py")))


def test_sidebar_click_views_chat_without_loading_agent():
    src = _chat_js_source()
    click_block = src.split("div.addEventListener('click'", 1)[1].split(
        "div.addEventListener('dblclick'", 1
    )[0]

    assert "selectChat(chat.id)" in click_block
    assert "loadChat(chat.id)" not in click_block
    assert "currentChatId = chat.id;" in click_block
    assert "showChatView(false);" in click_block
    assert "updateLoadButtonVisibility();" in click_block


def test_keyboard_selection_views_chat_without_loading_agent():
    src = _chat_js_source()
    bind_block = src.split("window.DecisionsListKeyboard.bind({", 1)[1].split(
        "});", 1
    )[0]

    assert "onSelect: (id) => { selectChat(id); }" in bind_block
    assert "onSelect: (id) => { loadChat(id); }" not in bind_block


def test_refresh_restore_views_last_chat_without_loading_agent():
    src = _chat_js_source()
    restore_block = src.split("data.last_chat_id != null", 1)[1].split(
        "syncKanbanSourceChatContext();", 1
    )[0]

    assert "await selectChat(lastId);" in restore_block
    assert "await loadChat(lastId);" not in restore_block


def test_view_only_chat_keeps_composer_visible_with_load_affordance():
    src = _chat_js_source()
    show_block = src.split("function showChatView(isLoaded) {", 1)[1].split(
        "function updateLoadButtonVisibility()", 1
    )[0]

    assert "inputContainer.style.display = 'block';" in show_block
    assert "messageInput.disabled = !isLoaded || chatActivationInFlight;" in show_block
    assert "Load this agent to reply" in show_block
    assert "setViewOnlyChrome(!isLoaded);" in show_block


def test_view_only_load_button_lives_next_to_composer_only():
    html = _chat_html_source()
    js = _chat_js_source()

    assert 'id="inputLoadButton"' in html
    assert 'id="headerLoadButton"' not in html
    assert 'id="loadChatBarButton"' not in html
    assert "inputLoadButton.addEventListener('click'" in js
    assert "getElementById('headerLoadButton')" not in js
    assert "getElementById('loadChatBarButton')" not in js


def test_view_only_disables_header_and_composer_except_load_button():
    src = _chat_js_source()
    helper_block = src.split("function setViewOnlyChrome(isViewOnly) {", 1)[1].split(
        "function showEmptyState()", 1
    )[0]

    assert "configureChatButton" in helper_block
    assert "speakerToggle.disabled = Boolean(isViewOnly);" in helper_block
    assert "inputLoadButton.disabled = !isViewOnly || currentChatId == null;" in helper_block


def test_send_guard_refuses_viewed_unloaded_chat():
    src = _chat_js_source()
    send_block = src.split("async function sendMessage() {", 1)[1].split(
        "// Ensure WebSocket is connected and subscribed BEFORE sending", 1
    )[0]

    assert "if (!loadedChatId || loadedChatId !== currentChatId)" in send_block
    assert "Please load the agent to reply." in send_block
    assert "setViewOnlyChrome(true);" in send_block


def test_chat_activation_locks_composer_until_agent_handoff_finishes():
    src = _chat_js_source()
    load_block = src.split("async function loadChat(chatId, options = {})", 1)[1].split(
        "function applyChatsData", 1
    )[0]
    composer_block = src.split("function updateTurnComposerState()", 1)[1].split(
        "function scheduleTurnElapsedUpdates", 1
    )[0]
    input_block = src.split("function handleInputChange()", 1)[1].split(
        "function getChatWsUrl", 1
    )[0]
    streaming_block = src.split("function setSendButtonStreaming(streaming)", 1)[1].split(
        "function createTypingIndicator", 1
    )[0]

    assert "chatActivationInFlight = !options.skipLoadInAgent;" in load_block
    assert "chatActivationInFlight = false;" in load_block
    assert "loadedChatId = null;" in load_block
    assert "sendButton.disabled = chatActivationInFlight" in composer_block
    assert "Loading agent" in composer_block
    assert "sendButton.disabled = chatActivationInFlight ||" in input_block
    assert "messageInput.disabled = chatActivationInFlight;" in streaming_block


def test_chat_selection_locks_composer_before_async_fetch_returns():
    src = _chat_js_source()
    select_block = src.split("async function selectChat(chatId)", 1)[1].split(
        "// Load Chat:", 1
    )[0]

    assert "currentChatId = chatId;" in select_block
    assert "showChatView(false);" in select_block
    assert "updateLoadButtonVisibility();" in select_block


def test_view_only_visual_state_is_on_header_and_input_band():
    css = _chat_css_source()

    assert ".chat-shell .input-container.view-only" in css
    assert "rgba(249, 115, 22, 0.15)" in css
    assert ".chat-shell .chat-settings-header.view-only" in css


def test_chat_avatar_is_a_noninteractive_background_layer():
    css = _chat_css_source()
    avatar = css.split("\n.chat-background-avatar {", 1)[1].split("}", 1)[0]
    stage = css.split("\n.chat-stage {", 1)[1].split("}", 1)[0]
    content = css.split(".chat-stage > :is(.empty-state, .chat-messages) {", 1)[1].split("}", 1)[0]

    assert "position: absolute;" in avatar
    assert "pointer-events: none;" in avatar
    assert "isolation: isolate;" in stage
    assert "z-index: 1;" in content


def test_chat_message_rows_do_not_flex_shrink_into_footer_lines():
    css = _chat_css_source()
    js = _chat_js_source()
    child_block = css.split(".chat-messages > * {", 1)[1].split("}", 1)[0]
    insert_block = js.split("function insertTurnPanel(panel, turnId) {", 1)[1].split(
        "function upsertTurnPanel(turn) {", 1
    )[0]

    assert "flex-shrink: 0;" in child_block
    assert 'classList.contains(\'turn-panel--running\')' in insert_block
    assert "Never append under the last message" in insert_block
    assert "appendChild(panel)" not in insert_block


def test_chat_loading_copy_distinguishes_agent_configuration_from_starting_a_chat():
    html = _chat_html_source()
    js = _chat_js_source()
    combined = html + js

    assert "Configure agent" in html
    assert "Loading agent settings..." in html
    assert "Starting conversation..." in combined
    assert "Setup your Agent" not in combined
    assert "Agent is Loading" not in combined
    assert "Agent is loading" not in combined


def test_chat_sidebar_orders_by_latest_activity_not_creation_time():
    routes = _chat_routes_source()
    chats_block = routes.split('@router.get("/agent-conversations", summary="List agent conversations")', 1)[1].split(
        'settings = load_settings_from_db()',
        1,
    )[0]

    assert ".order_by(Chat.modified_date.desc(), Chat.id.desc())" in chats_block
    assert ".order_by(Chat.created_date.desc(), Chat.id.desc())" not in chats_block


def test_header_icon_buttons_have_visible_tooltip_contract():
    html = _chat_html_source()
    css = _chat_css_source()

    for control_id, label in [
        ("chatMoreButton", "Agent actions"),
        ("contextRing", "Estimated context used"),
        ("configureChatButton", "Configure agent"),
    ]:
        assert f'id="{control_id}"' in html
        assert f'aria-label="{label}"' in html
        assert f'data-tooltip="{label}"' in html

    assert 'id="compactChatButton"' not in html
    assert 'id="forkChatButton"' not in html
    assert html.index('id="configureChatButton"') < html.index('id="chatMoreButton"')
    assert 'class="context-ring chat-header-tooltip" id="contextRing"' in html
    assert 'class="header-icon-btn chat-header-tooltip" id="configureChatButton"' in html

    assert ".chat-header-tooltip::after" in css
    assert "content: attr(data-tooltip);" in css
    assert ".chat-header-tooltip:hover::after" in css
    assert ".chat-header-tooltip:focus-visible::after" in css
    assert "top: calc(100% + 8px);" in css
    assert ".chat-header-actions .chat-header-tooltip::after" in css
    assert ".chat-header-tooltip::before" not in css


def test_context_ring_keeps_progress_circle_pseudo_element():
    css = _chat_css_source()
    context_block = css.split(".context-ring::before {", 1)[1].split(
        ".context-ring span",
        1,
    )[0]

    assert "inset: 5px;" in context_block
    assert "border-radius: 50%;" in context_block
    assert "background: #1a1f3a;" in context_block


def test_chat_updated_during_stream_fetches_committed_voice_turns():
    src = _chat_js_source()
    ws_block = src.split("if (msg.type === 'chat_updated' && msg.chat_id === currentChatId) {", 1)[1].split(
        "            } catch (e) {}",
        1,
    )[0]

    assert "if (streamingChatId === currentChatId) return;" not in ws_block
    assert "mergeChatUpdatedDuringStream(data.messages || []);" in ws_block


def test_workflow_events_dedupe_by_run_id_in_chat_timeline():
    src = _chat_js_source()
    assert "function workflowEventDomKey" in src
    assert "function hasRenderedWorkflowEvent" in src
    assert "if (hasRenderedWorkflowEvent(workflowEvent)) return;" in src
    assert "el.dataset.workflowEventKey = domKey" in src


def test_automation_run_workflow_cards_hidden_in_chat():
    js = _chat_js_source()
    routes = _chat_routes_source()
    assert "function isHiddenWorkflowEvent" in js
    assert "return type === 'automation_run';" in js
    assert "if (isHiddenWorkflowEvent(workflowEvent)) return;" in js
    assert "def _is_visible_workflow_event" in routes
    assert '== "automation_run"' in routes


def test_chat_workflow_events_preserve_agent_activity_payload():
    routes = _chat_routes_source()
    workflow_block = routes.split('"workflow_event": {', 1)[1].split(
        "_message_sort_key",
        1,
    )[0]

    assert '"agent_activity": event.get("agent_activity") or {}' in workflow_block


def test_live_workflow_events_preserve_agent_activity_payload():
    src = _chat_js_source()
    handler_block = src.split("function handleChatEventWorkflow(msg) {", 1)[1].split(
        "if (isHiddenWorkflowEvent(workflowEvent)) return;",
        1,
    )[0]

    assert "agent_activity: msg.agent_activity || {}" in handler_block


def test_committed_voice_transcription_promotes_preview_without_waiting_for_database():
    src = _chat_js_source()
    promote_block = src.split("function promoteTranscriptionPreviewToUserMessage", 1)[1].split(
        "function handleChatEventMessageAdded",
        1,
    )[0]
    status_block = src.split("function showTranscriptionStatus", 1)[1].split(
        "function queueTranscriptionStatusUpdate",
        1,
    )[0]

    assert "canPromoteVoiceTranscriptInChat()" in promote_block
    assert "hasOpenUserTurnPlain(plain)" in promote_block
    assert "hasRenderedMessagePlain('user', plain)" not in promote_block
    assert "createMessageElement({ role: 'user', content: plain" in promote_block
    assert "const div = liveStt || createMessageElement" in promote_block
    assert "if (!div.isConnected) chatMessages.appendChild(div)" in promote_block
    assert "_addOptimisticUserMessage(plain);" in promote_block
    assert "if (clearLivePreview)" in status_block
    assert "promoteTranscriptionPreviewToUserMessage();" in status_block
    assert "if (done && trimmed && canPromoteVoiceTranscriptInChat() && hasLiveUserTranscriptionPreview())" in status_block
    assert "promoteTranscriptionPreviewToUserMessage(trimmed);" in status_block


def test_live_transcription_websocket_updates_are_coalesced_before_dom_work():
    src = _chat_js_source()
    ws_block = src.split("chatWs.onmessage = (event) => {", 1)[1].split(
        "if (msg.type === 'chat_updated'",
        1,
    )[0]

    assert "queueTranscriptionStatusUpdate(" in ws_block
    assert "requestAnimationFrame(flushQueuedTranscriptionStatusUpdate)" in src
    assert "setTimeout(flushQueuedTranscriptionStatusUpdate, 80)" in src


def test_repeated_voice_transcript_text_is_not_deduped_against_older_turns():
    src = _chat_js_source()
    open_turn_block = src.split("function hasOpenUserTurnPlain", 1)[1].split(
        "function _stopSttPreviewClock",
        1,
    )[0]
    stream_start_block = src.split("function handleChatEventStreamStarted", 1)[1].split(
        "streamingChatId = msg.chat_id;",
        1,
    )[0]
    merge_block = src.split("function mergeChatUpdatedDuringStream", 1)[1].split(
        "function repairMissingUserMessageForStream",
        1,
    )[0]
    status_block = src.split("function showTranscriptionStatus", 1)[1].split(
        "function queueTranscriptionStatusUpdate",
        1,
    )[0]

    assert "const last = nodes[nodes.length - 1];" in open_turn_block
    assert "last.classList.contains('user')" in open_turn_block
    assert "Never promote the temporary ellipsis at stream start" in stream_start_block
    assert "promoteTranscriptionPreviewToUserMessage" not in stream_start_block
    assert "hasRenderedMessagePlain('user', previewPlain)" not in stream_start_block
    assert "message.chat_row_id != null && findLiveTurnAnchor(message.chat_row_id)" in merge_block
    assert "hasOpenUserTurnPlain(plain)" in merge_block
    assert "_hasRecentOptimisticUserMessage(plain) && hasRenderedUserMessagePlain(plain)" in merge_block
    assert "hasOpenUserTurnPlain(_normalizeMsgPlain(trimmed))" in status_block
    assert "hasRenderedUserMessagePlain(_normalizeMsgPlain(trimmed))" not in status_block


def test_recent_optimistic_user_message_is_not_rendered_again_after_assistant_reply():
    src = _chat_js_source()
    message_added_block = src.split("function handleChatEventMessageAdded", 1)[1].split(
        "function findRenderedMessageByIdentity",
        1,
    )[0]
    render_incremental_block = src.split("// Fast path: append only new messages", 1)[1].split(
        "// Duplicate assistant rows",
        1,
    )[0]

    assert "reconcileOptimisticUserMessage(msg)" in message_added_block
    assert "findLiveTurnAnchor(msg.chat_row_id)" in render_incremental_block


def test_delayed_message_added_event_is_idempotent_by_durable_row_identity():
    """A delayed WS event must not duplicate a turn after its assistant rendered."""
    src = _chat_js_source()
    message_added_block = src.split("function handleChatEventMessageAdded", 1)[1].split(
        "function hasRenderedMessagePlain",
        1,
    )[0]

    assert "findRenderedMessageByIdentity(role, msg.chat_row_id)" in message_added_block
    assert "function findRenderedMessageByIdentity(role, chatRowId)" in src


def test_web_message_added_event_includes_persisted_chat_row_identity():
    """Text matching is only a fallback. The web event needs the database row id."""
    signals_src = (
        Path(__file__).resolve().parents[2] / "distr" / "app" / "signals.py"
    ).read_text(encoding="utf-8")
    bridge_block = signals_src.split("def on_chat_message_added_web", 1)[1].split(
        "signal_manager.chat_message_added.connect",
        1,
    )[0]

    assert "def on_chat_message_added_web(chat_id, role, content, chat_row_id)" in signals_src
    assert "resolve_active_chat_turn_row_id" not in bridge_block
    assert '"chat_row_id": chat_row_id' in bridge_block


def test_voice_message_reconciliation_normalizes_whitespace_and_binds_the_persisted_row():
    src = _chat_js_source()
    optimistic_block = src.split("function _addOptimisticUserMessage", 1)[1].split(
        "function _normalizeMsgPlain",
        1,
    )[0]
    reconcile_block = src.split("function reconcileOptimisticUserMessage", 1)[1].split(
        "function dedupeConsecutiveDuplicateAssistants",
        1,
    )[0]

    assert "_normalizeMsgPlain(key)" in optimistic_block
    assert "_normalizeMsgPlain(msg.content)" in reconcile_block
    assert "candidate.dataset.turnChatId = String(msg.chat_row_id);" in reconcile_block
    assert "_optimisticUserMessages.delete(key);" in reconcile_block


def test_persisted_voice_message_does_not_register_as_a_future_optimistic_message():
    src = _chat_js_source()
    message_added_block = src.split("function handleChatEventMessageAdded", 1)[1].split(
        "function findRenderedMessageByIdentity",
        1,
    )[0]

    assert "if (reconcileOptimisticUserMessage(msg))" in message_added_block
    assert "_addOptimisticUserMessage(key)" not in message_added_block


def test_chat_config_saves_only_changed_fields_and_skips_noop_patch():
    src = _chat_js_source()
    open_block = src.split("async function openChatConfigModal", 1)[1].split(
        "function hideChatConfigModal",
        1,
    )[0]
    save_block = src.split("async function saveChatConfig", 1)[1].split(
        "async function maybeAutoCompactChat",
        1,
    )[0]

    assert "_chatConfigBaseline = selectedChatConfigValues();" in open_block
    assert "const selected = selectedChatConfigValues();" in save_block
    assert "changedChatConfigFields(_chatConfigBaseline, selected)" in save_block
    assert "if (Object.keys(patch).length === 0)" in save_block
    assert "await persistChatSettingsPatch(patch" in save_block


def test_chat_config_resolves_saved_provider_labels_against_registry_ids():
    src = _chat_js_source()
    resolver_block = src.split("function providerIdFromRegistry", 1)[1].split(
        "/** Align saved Settings voice fields",
        1,
    )[0]
    voice_block = src.split("function canonicalVoiceProviderForSelect", 1)[1].split(
        "// Listen for provider changes",
        1,
    )[0]
    open_block = src.split("async function openChatConfigModal", 1)[1].split(
        "function hideChatConfigModal",
        1,
    )[0]

    assert "provider?.name" in resolver_block
    assert "replace(/\\([^)]*\\)/g, '')" in resolver_block
    assert "replace(/[^a-z0-9]/g, '')" in resolver_block
    assert "providerIdFromRegistry(raw, _ttsProviders)" in voice_block
    assert "providerIdFromRegistry(rawProvider, providers)" in open_block

    resolver_source = "function providerIdFromRegistry" + resolver_block
    script = resolver_source + """
const providers = [
  { id: 'coqui', name: 'Coqui TTS (Offline)' },
  { id: 'fishaudio', name: 'Fish Audio (Online)' },
  { id: 'openrouter', name: 'OpenRouter' }
];
if (providerIdFromRegistry('Fish Audio (Online)', providers) !== 'fishaudio') process.exit(1);
if (providerIdFromRegistry('fishaudio', providers) !== 'fishaudio') process.exit(2);
if (providerIdFromRegistry('OpenRouter', providers) !== 'openrouter') process.exit(3);
"""
    subprocess.run(["node", "-e", script], check=True)


def test_chat_settings_events_are_never_rendered_in_transcript():
    src = _chat_js_source()
    normalize_block = src.split("function normalizeTraceMessages(messages)", 1)[1].split(
        "function messagesAreChronological",
        1,
    )[0]
    live_filter = src.split("function isHiddenLiveToolEvent(msg)", 1)[1].split(
        "function handleChatEventToolExecuted",
        1,
    )[0]
    standalone_block = src.split("function isStandaloneSystemActivity(message)", 1)[1].split(
        "function shouldEmbedToolInAssistantTurn",
        1,
    )[0]

    assert "toolEventName(tool) === 'chat_settings'" in normalize_block
    assert "msg.tool_name === 'chat_settings'" in live_filter
    assert "name === 'chat_settings'" not in standalone_block


def test_voice_stream_start_repairs_missing_user_transcript_from_chat_state():
    src = _chat_js_source()
    repair_block = src.split("function repairMissingUserMessageForStream", 1)[1].split(
        "function handleChatEventStreamStarted",
        1,
    )[0]
    start_block = src.split("function handleChatEventStreamStarted", 1)[1].split(
        "function handleChatEventStreamToken",
        1,
    )[0]

    assert (
        "fetch(`${API_BASE}/agent-conversations/${chatId}`)" in repair_block
        or "fetch(_chatDetailUrl(chatId))" in repair_block
    )
    assert "mergeChatUpdatedDuringStream(data.messages || []);" in repair_block
    assert "repairMissingUserMessageForStream(msg.chat_id);" in start_block


def test_voice_user_bubble_does_not_sort_to_top_or_wipe_composer():
    src = _chat_js_source()
    insert_block = src.split("function insertMessageElementInOrder", 1)[1].split(
        "function handleChatEventMessageAdded",
        1,
    )[0]
    discard_block = src.split("function _discardLiveTranscriptionUi", 1)[1].split(
        "function isLoadedChatView",
        1,
    )[0]
    anchor_block = src.split("function findLiveTurnAnchor", 1)[1].split(
        "function mergeChatUpdatedDuringStream",
        1,
    )[0]
    added_block = src.split("function handleChatEventMessageAdded", 1)[1].split(
        "if (role === 'assistant' && streamingChatId",
        1,
    )[0]

    assert "messageTimestampMs(message) || Date.now()" in insert_block
    assert "const ts = msg.timestamp || Date.now();" in added_block
    assert "messageInput.value = ''" not in discard_block
    assert "return null;" in anchor_block.split("if (matches.length) return matches[0];", 1)[1]


def test_live_tool_activity_keeps_turn_anchor_for_voice_transcript_merge():
    src = _chat_js_source()
    tool_block = src.split("function handleChatEventToolExecuted(msg) {", 1)[1].split(
        "function appendToolToActivityGroup(message) {",
        1,
    )[0]
    group_block = src.split("function createToolExecutionGroupElement(message) {", 1)[1].split(
        "function createToolExecutionElement(message) {",
        1,
    )[0]

    assert "turn_chat_id: msg.turn_chat_id" in tool_block
    assert "el.dataset.turnChatId = String(turnChatId);" in group_block


def test_reload_tool_activity_embeds_in_matching_assistant_turn():
    src = _chat_js_source()
    normalize_block = src.split("function normalizeTraceMessages(messages) {", 1)[1].split(
        "function renderMessages(messages, preserveOnEmpty)",
        1,
    )[0]
    create_block = src.split("function createMessageElement(message) {", 1)[1].split(
        "function finalizeMessageElementMount(div, message) {",
        1,
    )[0]
    finalize_block = src.split("function finalizeMessageElementMount(div, message) {", 1)[1].split(
        "function bindActivityToggleHandlers()",
        1,
    )[0]

    assert "embedded_tools" in normalize_block
    assert "toolsByAssistantTurn" in normalize_block
    assert "shouldEmbedToolInAssistantTurn" in normalize_block
    assert "buildStandaloneToolGroups" in normalize_block
    assert "sortMessagesForDisplay" in normalize_block
    assert "appendAssistantActivity(div, message.embedded_tools);" in finalize_block
    assert "reordered.push(...trace, current)" not in normalize_block


def test_live_tool_activity_embeds_into_streaming_or_matching_assistant():
    src = _chat_js_source()
    tool_block = src.split("function handleChatEventToolExecuted(msg) {", 1)[1].split(
        "function appendToolToAssistantTurn(message) {",
        1,
    )[0]
    append_block = src.split("function appendToolToAssistantTurn(message) {", 1)[1].split(
        "function activityGroupMatchesTurn(group, turnChatId) {",
        1,
    )[0]

    assert "appendToolToAssistantTurn(toolMessage);" in tool_block
    assert "appendToolToActivityGroup(toolMessage)" not in tool_block
    assert "isStandaloneSystemActivity(message)" in append_block
    assert "appendStandaloneToolActivity(message)" in append_block
    assert "document.getElementById('streamingAssistantMessage')" in append_block
    assert "findAssistantMessageForTurn(turnChatId)" in append_block
    assert "appendAssistantActivity(target, [message]);" in append_block


def test_stream_finish_preserves_embedded_assistant_activity():
    src = _chat_js_source()
    stream_finish_block = src.split("function handleChatEventStreamFinished(msg) {", 1)[1].split(
        "function handleChatEventStreamError(msg)",
        1,
    )[0]

    assert "const existingActivityHtml = extractAssistantActivityForPreserve(wrap);" in stream_finish_block
    assert "restoreAssistantEmbeddedActivity(wrap, existingActivityHtml);" in stream_finish_block


def test_assistant_activity_renders_as_system_activity_sibling():
    src = _chat_js_source()
    sibling_block = src.split("function getOrCreateAssistantActivitySibling(assistantEl) {", 1)[1].split(
        "function appendAssistantActivity(assistantEl, tools) {",
        1,
    )[0]
    append_block = src.split("function appendAssistantActivity(assistantEl, tools) {", 1)[1].split(
        "function extractAssistantActivityForPreserve(assistantEl) {",
        1,
    )[0]
    tool_item_block = src.split("function toolExecutionItemHtml(message) {", 1)[1].split(
        "function createToolExecutionGroupElement(message) {",
        1,
    )[0]

    assert "assistant_turn_activity: true" in sibling_block
    assert "findAssistantTurnActivityBlocks(assistantEl)" in sibling_block
    assert "getOrCreateAssistantActivitySibling(assistantEl)" in append_block
    assert "label: activityStepLabel(title, event)" in tool_item_block
    assert "label: activitySystemLabel(title, event)" not in tool_item_block


def test_dictation_activity_uses_dictation_label_and_copy_snackbar():
    src = _chat_js_source()
    label_block = src.split("function activityStepLabel(title, event) {", 1)[1].split(
        "function buildActivityCollapsibleStep",
        1,
    )[0]
    copy_block = src.split("const copyBtn = e.target.closest('.activity-step-copy');", 1)[1].split(
        "const toggle = e.target.closest('.activity-step-toggle');",
        1,
    )[0]

    assert "toolName === 'context_note'" in label_block
    assert "return 'Dictation';" in label_block
    assert "showChatSnackbar('Dictation copied to clipboard', 'success');" in copy_block
    assert "showChatSnackbar('Could not copy dictation', 'error')" in copy_block


def test_header_settings_edited_via_configure_modal_only():
    src = _chat_js_source()
    html = _chat_html_source()

    assert 'id="headerLlmSummary"' in html
    assert 'id="headerVoiceSummary"' in html
    assert 'id="headerLlmProvider"' not in html
    assert 'id="headerSettingsSave"' not in html
    assert "renderHeaderSettingsSummary" in src
    assert "openChatConfigModal" in src
    assert "persistHeaderChatSettings" not in src
    assert "markHeaderSettingsDirty" not in src


def test_waiting_indicator_preserved_during_in_flight_send():
    src = _chat_js_source()
    render_block = src.split("function renderMessages(messages, preserveOnEmpty", 1)[1].split(
        "function formatTime(seconds)",
        1,
    )[0]
    typing_block = src.split("function createTypingIndicator() {", 1)[1].split(
        "function removeTypingIndicator()",
        1,
    )[0]

    assert "preserveLiveUi" in render_block
    assert "switchingChat" in render_block
    assert "countPersistedDomMessages()" in render_block
    assert "message-waiting" in typing_block
    assert "isStreaming && streamingChatId !== currentChatId" in src


def test_poll_and_render_skip_duplicate_assistant_rows():
    src = _chat_js_source()
    poll_block = src.split("async function pollUntilAgentResponse(abortSignal) {", 1)[1].split(
        "// Send message to the agent",
        1,
    )[0]
    render_block = src.split("function renderMessages(messages, preserveOnEmpty", 1)[1].split(
        "function formatTime(seconds)",
        1,
    )[0]

    assert "countPersistedDomMessages()" in poll_block
    assert "hasRenderedMessagePlain('assistant', lastPlain)" in poll_block
    assert "hasRenderedMessagePlain('assistant', assistantPlain)" in render_block
    assert "function countPersistedDomMessages()" in src
    assert ".filter(isLiveChatMessageNode)" in src.split("function countPersistedDomMessages()", 1)[1].split(
        "function syncRenderedMessageCountFromDom", 1
    )[0]


def test_chat_websocket_reconnects_while_streaming_and_uses_heartbeat():
    src = _chat_js_source()
    start_block = src.split("function startChatWebSocket(force) {", 1)[1].split(
        "/** Track user message content", 1
    )[0]

    assert "if (!force && isStreaming) return;" not in start_block
    assert "startChatWebSocket(true);" in start_block
    assert "CHAT_WS_HEARTBEAT_MS" in src
    assert "CHAT_WS_STALE_MS" in src
    assert "type: 'ping'" in start_block


def test_stream_waiters_are_scoped_by_chat_and_stream_token():
    src = _chat_js_source()

    assert "const _agentStreamWaiters = new Map()" in src
    assert "current.token !== _streamToken" in src
    assert "window._agentStreamResolve" not in src


def test_live_tool_activity_uses_same_visibility_contract_as_reload():
    src = _chat_js_source()
    tool_block = src.split("function handleChatEventToolExecuted(msg) {", 1)[1].split(
        "function appendToolToActivityGroup(message) {",
        1,
    )[0]
    visibility_block = src.split("function isHiddenLiveToolEvent(msg) {", 1)[1].split(
        "function handleChatEventToolExecuted(msg) {",
        1,
    )[0]

    assert "if (isHiddenLiveToolEvent(msg)) return;" in tool_block
    assert "msg.chat_suppressed === true" in visibility_block
    assert "msg.chat_visible === false" in visibility_block
    assert "isProactivePlannerToolEvent(msg)" in visibility_block


def test_reload_tool_activity_respects_visible_false_flag():
    src = _chat_routes_source()
    block = src.split("def _is_visible_tool_event", 1)[1].split(
        "def _is_compact_tool_event",
        1,
    )[0]

    assert 'event.get("chat_suppressed") is True' in block
    assert 'event.get("chat_visible") is False' in block
