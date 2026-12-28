// Render Messages. When preserveOnEmpty is true, don't replace with empty (avoids clearing during send flow).
/** Track how many child message elements are currently rendered to enable incremental append. */
let _renderedMessageCount = 0;
/** After stream_finished updates the DOM, ignore chat_updated refetches briefly (same write often triggers both). */
let _suppressChatUpdatedFetchUntil = 0;
/** Tool activity can arrive before the assistant DOM exists; hold it briefly by turn id. */
const _pendingAssistantToolMessages = new Map();
const MAX_ACTIVITY_STEPS_PER_GROUP = 3;

/** Persisted rows only — excludes live streaming/typing placeholders. */
function countPersistedDomMessages() {
    if (!chatMessages) return 0;
    return [...chatMessages.querySelectorAll('.message, .chat-divider')].filter(isLiveChatMessageNode).length;
}

/** Keep _renderedMessageCount aligned when WebSocket finalizes #streamingAssistantMessage (no renderMessages() call). */
function syncRenderedMessageCountFromDom() {
    if (!chatMessages) return;
    _renderedMessageCount = countPersistedDomMessages();
}

function isTraceMessage(message) {
    return message && (message.role === 'tool' || message.role === 'workflow');
}

function traceTurnChatId(message) {
    if (!message) return null;
    if (message.turn_chat_id != null && message.turn_chat_id !== '') {
        const parsed = Number(message.turn_chat_id);
        return Number.isFinite(parsed) ? parsed : null;
    }
    if (message.chat_row_id != null && message.chat_row_id !== '') {
        const parsed = Number(message.chat_row_id);
        return Number.isFinite(parsed) ? parsed : null;
    }
    if (message.role === 'tool_group' && Array.isArray(message.tools) && message.tools.length) {
        return traceTurnChatId(message.tools[0]);
    }
    if (message.role === 'tool' && message.tool_event && message.tool_event.turn_chat_id != null) {
        const parsed = Number(message.tool_event.turn_chat_id);
        return Number.isFinite(parsed) ? parsed : null;
    }
    return null;
}

function assistantTurnChatId(message) {
    if (!message || message.role !== 'assistant') return null;
    if (message.chat_row_id == null || message.chat_row_id === '') return null;
    const parsed = Number(message.chat_row_id);
    return Number.isFinite(parsed) ? parsed : null;
}

function traceBelongsToAssistantTurn(traceMessage, assistantMessage) {
    const assistantTurn = assistantTurnChatId(assistantMessage);
    const traceTurn = traceTurnChatId(traceMessage);
    if (assistantTurn == null || traceTurn == null) return true;
    return assistantTurn === traceTurn;
}

function toolMessagesFromTrace(message) {
    if (!message) return [];
    if (message.role === 'tool_group' && Array.isArray(message.tools)) {
        return message.tools.filter(tool => tool && tool.role === 'tool');
    }
    if (message.role === 'tool') return [message];
    return [];
}

function addToolsToTurnMap(map, turnId, tools) {
    if (!tools.length) return;
    const key = Number(turnId);
    const existing = map.get(key) || [];
    existing.push(...tools);
    map.set(key, existing);
}

function toolGroupFromTools(tools, turnChatId, options = {}) {
    return {
        role: 'tool_group',
        timestamp: tools[0] && tools[0].timestamp,
        turn_chat_id: turnChatId,
        assistant_turn_activity: Boolean(options.assistant_turn_activity),
        tools
    };
}

function buildStandaloneToolGroups(standaloneTools) {
    const groups = [];
    let batch = [];
    standaloneTools.forEach(tool => {
        if (isStandaloneSystemActivity(tool)) {
            if (batch.length) {
                groups.push(toolGroupFromTools(batch, null));
                batch = [];
            }
            groups.push(toolGroupFromTools([tool], null));
            return;
        }
        batch.push(tool);
        if (batch.length >= MAX_ACTIVITY_STEPS_PER_GROUP) {
            groups.push(toolGroupFromTools(batch, null));
            batch = [];
        }
    });
    if (batch.length) groups.push(toolGroupFromTools(batch, null));
    return groups;
}

function pushStandaloneToolGroups(grouped, standaloneTools) {
    grouped.push(...buildStandaloneToolGroups(standaloneTools));
}

function normalizeReadAloudAssistantMessages(messages) {
    if (!Array.isArray(messages)) return [];
    return messages.flatMap(message => {
        const converted = parseLegacyReadAloudAssistant(message);
        return converted ? [converted] : [message];
    });
}

function parseLegacyReadAloudAssistant(message) {
    if (!message || message.role !== 'assistant') return null;
    const raw = String(message.content || '').trim();
    if (!raw) return null;
    let label = '';
    let detail = '';
    const clipMatch = raw.match(/^\[Read from clipboard:\s*(.+)\]$/s);
    const aloudMatch = raw.match(/^\[Read aloud(?::\s*(.+))?\]$/s);
    if (clipMatch) {
        label = 'Read from clipboard';
        detail = clipMatch[1].replace(/\.\.\.$/, '').trim();
    } else if (aloudMatch) {
        label = 'Read aloud';
        detail = (aloudMatch[1] || '').replace(/\.\.\.$/, '').trim();
    } else if (raw === 'The clipboard is empty.') {
        label = 'Read from clipboard';
        detail = raw;
    } else {
        return null;
    }
    return {
        role: 'tool',
        timestamp: message.timestamp,
        chat_row_id: message.chat_row_id,
        turn_chat_id: message.chat_row_id,
        content: detail,
        tool_event: {
            tool_name: 'read_aloud',
            title: label,
            status: 'completed',
            result_summary: detail,
            result_detail: detail,
            compact: false
        }
    };
}

function normalizeTraceMessages(messages) {
    const toolsByAssistantTurn = new Map();
    const standaloneTools = [];
    messages.forEach(message => {
        if (!message || (message.role !== 'tool' && message.role !== 'tool_group')) return;
        const tools = toolMessagesFromTrace(message);
        tools.forEach(tool => {
            // Chat settings belong to the durable audit ledger, not the transcript.
            // Suppress historical records too, including ones once marked visible.
            if (toolEventName(tool) === 'chat_settings') return;
            if (!shouldEmbedToolInAssistantTurn(tool)) {
                standaloneTools.push(tool);
                return;
            }
            const turnId = traceTurnChatId(tool) ?? traceTurnChatId(message);
            if (turnId == null) {
                standaloneTools.push(tool);
                return;
            }
            addToolsToTurnMap(toolsByAssistantTurn, turnId, [tool]);
        });
    });

    const grouped = [];
    const embeddedTurns = new Set();
    messages.forEach(message => {
        if (!message) return;
        if (message.role === 'tool' || message.role === 'tool_group') {
            return;
        }
        if (message.role === 'assistant') {
            const turnId = assistantTurnChatId(message);
            if (turnId != null && toolsByAssistantTurn.has(turnId)) {
                grouped.push({
                    ...message,
                    embedded_tools: toolsByAssistantTurn.get(turnId)
                });
                embeddedTurns.add(turnId);
                return;
            }
        }
        grouped.push(message);
    });

    const looseGroups = [];
    toolsByAssistantTurn.forEach((tools, turnId) => {
        if (!embeddedTurns.has(turnId) && tools.length) {
            for (let i = 0; i < tools.length; i += MAX_ACTIVITY_STEPS_PER_GROUP) {
                looseGroups.push(toolGroupFromTools(tools.slice(i, i + MAX_ACTIVITY_STEPS_PER_GROUP), turnId, {
                    assistant_turn_activity: true
                }));
            }
        }
    });
    looseGroups.push(...buildStandaloneToolGroups(standaloneTools));
    return sortMessagesForDisplay([...grouped, ...looseGroups]);
}

function messagesAreChronological(messages) {
    if (!Array.isArray(messages) || messages.length < 2) return true;
    for (let i = 1; i < messages.length; i++) {
        if (compareMessageOrder(messages[i], messages[i - 1]) < 0) return false;
    }
    return true;
}

function renderMessages(messages, preserveOnEmpty, replaceConversation = false) {
    messages = normalizeTraceMessages(sortMessagesForDisplay(normalizeReadAloudAssistantMessages(messages || [])));
    if (_messagesEndWithAssistant(messages)) {
        const liveState = currentChatId != null ? _getLiveChatState(currentChatId) : null;
        if (liveState && liveState.assistantStreaming) {
            _clearLiveChatState(currentChatId);
        }
        if (streamingChatId === currentChatId) streamingChatId = null;
        if (isStreaming && !streamingChatId) {
            isStreaming = false;
            setSendButtonStreaming(false);
        }
    }
    const preserveLiveUi = _hasActiveAssistantStreamForCurrentChat();
    const pendingLiveTranscriptionPlain = _pendingLiveTranscriptionPlainForCurrentChat();
    const persistedLiveTranscriptionArrived = _messagesContainUserPlain(messages, pendingLiveTranscriptionPlain);
    const preserveLiveTranscriptionUi = Boolean(pendingLiveTranscriptionPlain && !persistedLiveTranscriptionArrived);
    const preservedTranscriptionEl = preserveLiveTranscriptionUi
        ? document.getElementById('transcriptionStatus')
        : null;
    if (persistedLiveTranscriptionArrived) {
        _acknowledgePersistedLiveUser(currentChatId, pendingLiveTranscriptionPlain);
    }
    if (!preserveLiveUi) {
        removeTypingIndicator();
        const streamingEl = document.getElementById('streamingAssistantMessage');
        if (streamingEl) streamingEl.remove();
        const streamingActivityEl = document.getElementById('streamingAssistantActivity');
        if (streamingActivityEl) streamingActivityEl.remove();
    }
    // Chat refreshes can race the STT preview event. Keep a real pending
    // transcript visible until message_added / clear_live_preview replaces it.
    if (!preserveLiveTranscriptionUi) {
        _discardLiveTranscriptionUi();
    }

    if (messages.length === 0) {
        if (preserveOnEmpty && chatMessages.children.length > 0) return;
        chatMessages.innerHTML = '';
        _renderedMessageCount = 0;
        _optimisticUserMessages.clear();
        _lastStreamFinalizedPlain = null;
        return;
    }
    // Incremental render: only append new messages instead of wiping the whole DOM.
    const domMessageCount = countPersistedDomMessages();
    const switchingChat = replaceConversation || messages.length < domMessageCount || messages.length < _renderedMessageCount;
    const orderRegressed = !messagesAreChronological(messages);
    if (!switchingChat && messages.length > _renderedMessageCount && messages.length - _renderedMessageCount <= 10 && !orderRegressed) {
        // Fast path: append only new messages, skipping ones already rendered optimistically
        for (let i = _renderedMessageCount; i < messages.length; i++) {
            const msg = messages[i];
            // Skip user messages already on screen (typed, dictated, or optimistic).
            if (msg.role === 'user' && msg.content) {
                const userPlain = _normalizeMsgPlain(msg.content);
                const sameRowRendered = msg.chat_row_id != null && findLiveTurnAnchor(msg.chat_row_id);
                if (
                    sameRowRendered
                    || (_hasRecentOptimisticUserMessage(msg.content.substring(0, 100))
                        && (hasOpenUserTurnPlain(userPlain) || hasRenderedUserMessagePlain(userPlain)))
                ) {
                    continue;
                }
            }
            // Duplicate assistant rows (same body back-to-back) — DB/pipeline race with PTT/voice
            if (msg.role === 'assistant' && i > 0 && messages[i - 1].role === 'assistant') {
                const a = _normalizeMsgPlain(messages[i - 1].content);
                const b = _normalizeMsgPlain(msg.content);
                if (a && a === b) {
                    continue;
                }
            }
            if (msg.role === 'assistant' && msg.content) {
                const assistantPlain = _normalizeMsgPlain(msg.content);
                if (assistantPlain && hasRenderedMessagePlain('assistant', assistantPlain)) {
                    continue;
                }
            }
            const messageDiv = createMessageElement(msg);
            if (messageDiv) {
                const dayDivider = _maybeCreateChatDayDivider(msg?.timestamp, _lastRenderedChatDayKey());
                if (dayDivider) chatMessages.appendChild(dayDivider);
                chatMessages.appendChild(messageDiv);
                finalizeMessageElementMount(messageDiv, msg);
            }
        }
        _renderedMessageCount = messages.length;
        if (preservedTranscriptionEl && preservedTranscriptionEl.parentNode !== chatMessages) {
            chatMessages.appendChild(preservedTranscriptionEl);
            _ensureTranscriptionPreviewPlacement();
        }
        renderChatStepsCard();
        scrollToBottom();
        return;
    }
    // Full rebuild (chat switch, refresh, etc.)
    if (preserveLiveUi && !replaceConversation) return;
    chatMessages.innerHTML = '';
    _optimisticUserMessages.clear();
    _lastStreamFinalizedPlain = null;
    const toRender = dedupeConsecutiveDuplicateAssistants(messages);
    const fragment = document.createDocumentFragment();
    const mounted = [];
    let lastDayKey = '';
    toRender.forEach(message => {
        const messageDiv = createMessageElement(message);
        if (messageDiv) {
            const dayDivider = _maybeCreateChatDayDivider(message?.timestamp, lastDayKey);
            if (dayDivider) {
                lastDayKey = dayDivider.dataset.dayKey || lastDayKey;
                fragment.appendChild(dayDivider);
            }
            fragment.appendChild(messageDiv);
            mounted.push([messageDiv, message]);
        }
    });
    chatMessages.appendChild(fragment);
    mounted.forEach(([messageDiv, message]) => finalizeMessageElementMount(messageDiv, message));
    if (preservedTranscriptionEl) {
        chatMessages.appendChild(preservedTranscriptionEl);
        _ensureTranscriptionPreviewPlacement();
    }
    // Keep the cursor aligned with the source array, not the deduplicated DOM
    // array.  If a duplicate was removed before the end of the list, using
    // toRender.length makes the next incremental refresh revisit a message
    // that is already on screen and append it a second time.
    _renderedMessageCount = messages.length;
    renderChatStepsCard();
    scrollToBottomImmediate();
}

// Durable multi-stage turn activity lives in chat-turn-activity.js.

// TTS Audio Player bar lives in chat-tts-player.js.

function _lastRenderedChatDayKey() {
    if (typeof chatMessages === 'undefined' || !chatMessages) return '';
    const dividers = chatMessages.querySelectorAll('.decisions-day-divider[data-day-key]');
    if (!dividers.length) return '';
    return dividers[dividers.length - 1].dataset.dayKey || '';
}

function _maybeCreateChatDayDivider(timestamp, lastDayKey) {
    if (!timestamp || !window.DecisionsDateTime?.localDayKey || !window.DecisionsDateTime?.dayDividerHtml) return null;
    const dayKey = window.DecisionsDateTime.localDayKey(timestamp);
    if (!dayKey || dayKey === lastDayKey) return null;
    const html = window.DecisionsDateTime.dayDividerHtml(timestamp);
    if (!html) return null;
    const template = document.createElement('template');
    template.innerHTML = html.trim();
    return template.content.firstElementChild;
}

function _formatTimestamp(ts) {
    if (!ts) return '';
    try {
        const normalized = normalizeUtcTimestampInput(ts);
        if (normalized === null) return '';
        const d = new Date(typeof normalized === 'number' ? normalized : normalized);
        if (isNaN(d.getTime())) return '';
        const h = d.getHours();
        const m = d.getMinutes().toString().padStart(2, '0');
        const ampm = h >= 12 ? 'pm' : 'am';
        return `${h % 12 || 12}:${m} ${ampm}`;
    } catch (_) { return ''; }
}

function chatDividerParts(divider) {
    const d = divider || {};
    if (d.type === 'fork') {
        const title = (d.source_title || '').trim() || (d.source_chat_id ? `Chat #${d.source_chat_id}` : 'previous chat');
        return {
            label: `Forked from ${title}`,
            note: d.compacted !== false ? 'compacted' : '',
        };
    }
    if (d.reason === 'auto') {
        return { label: 'Context compacted automatically', note: '' };
    }
    return { label: 'Context compacted', note: '' };
}

function createChatDividerElement(message) {
    const divider = (message && message.divider) || {};
    let tsRaw = message.timestamp;
    if (tsRaw === undefined || tsRaw === null || tsRaw === '') tsRaw = Date.now();
    const ts = _formatTimestamp(tsRaw);
    const { label, note } = chatDividerParts(divider);
    const div = document.createElement('div');
    div.className = `chat-divider chat-divider--${escapeHtml(divider.type || 'compact')}`;
    div.setAttribute('role', 'separator');
    div.setAttribute('data-speakable', 'false');
    if (message.chat_row_id != null && message.chat_row_id !== '') {
        div.dataset.turnChatId = String(message.chat_row_id);
    }
    if (divider.type === 'fork' && divider.source_chat_id) {
        div.dataset.sourceChatId = String(divider.source_chat_id);
    }
    div.dataset.messageTs = String(messageTimestampMs({ timestamp: tsRaw }));
    div.innerHTML = `
        <span class="chat-divider-line" aria-hidden="true"></span>
        <div class="chat-divider-body">
            ${ts ? `<span class="chat-divider-meta chat-divider-time">${ts}</span>` : ''}
            <span class="chat-divider-label">${escapeHtml(label)}</span>
            ${note ? `<span class="chat-divider-note">${escapeHtml(note)}</span>` : ''}
        </div>
        <span class="chat-divider-line" aria-hidden="true"></span>
    `;
    return div;
}

function createMessageElement(message) {
    if (message && message.role === 'divider') {
        return createChatDividerElement(message);
    }
    if (message && message.role === 'tool_group') {
        return createToolExecutionGroupElement(message);
    }
    if (message && message.role === 'tool') {
        return createToolExecutionGroupElement({ role: 'tool_group', timestamp: message.timestamp, tools: [message] });
    }
    if (message && message.role === 'workflow') {
        if (isHiddenWorkflowEvent(message.workflow_event)) return null;
        if (hasRenderedWorkflowEvent(message.workflow_event)) return null;
        return createWorkflowEventElement(message);
    }
    const div = document.createElement('div');
    div.className = `message ${message.role}`;
    if (message.chat_row_id != null && message.chat_row_id !== '') {
        div.dataset.turnChatId = String(message.chat_row_id);
    }
    const avatarSvg = message.role === 'user' ? AVATAR_SVG_USER : assistantAvatarHtml();
    const actionsHtml = message.role === 'assistant'
        ? `<button class="message-action-btn" onclick="copyMessage(this)">Copy</button>
           <button class="message-action-btn message-action-play" onclick="playTTS(this)" title="Play with TTS">Play</button>`
        : `<button class="message-action-btn" onclick="copyMessage(this)">Copy</button>`;

    let tsRaw = message.timestamp;
    if (tsRaw === undefined || tsRaw === null || tsRaw === '') {
        tsRaw = Date.now();
    }
    div.dataset.messageTs = String(messageTimestampMs({ timestamp: tsRaw }));
    const ts = _formatTimestamp(tsRaw);
    const headerTimestamp = ts ? `<span class="message-header-timestamp">${ts}</span>` : '';

    const avatarAttr = message.role === 'assistant' ? ' data-assistant-identity' : '';
    div.innerHTML = `
        <div class="message-avatar"${avatarAttr}>${avatarSvg}</div>
        <div class="message-content">
            ${headerTimestamp}
            <div class="message-text">${formatMessage(message.content)}</div>
            <div class="message-actions">
                ${actionsHtml}
            </div>
        </div>
    `;
    window.DecisionsChatImages?.decorate?.(div, message);
    return div;
}

function finalizeMessageElementMount(div, message) {
    if (!div || !message || message.role !== 'assistant') return;
    if (Array.isArray(message.embedded_tools) && message.embedded_tools.length) {
        appendAssistantActivity(div, message.embedded_tools);
    }
}

function bindActivityToggleHandlers() {
    if (!chatMessages || chatMessages.dataset.activityToggleBound === '1') return;
    chatMessages.dataset.activityToggleBound = '1';
    chatMessages.addEventListener('click', (e) => {
        const copyBtn = e.target.closest('.activity-step-copy');
        if (copyBtn) {
            e.preventDefault();
            e.stopPropagation();
            const step = copyBtn.closest('.activity-step');
            const source = step && step.querySelector('.activity-step-copy-source');
            const text = source ? source.value : '';
            if (!text || !navigator.clipboard) return;
            navigator.clipboard.writeText(text).then(() => {
                copyBtn.classList.add('is-copied');
                copyBtn.setAttribute('aria-label', 'Copied');
                showChatSnackbar('Dictation copied to clipboard', 'success');
                setTimeout(() => {
                    copyBtn.classList.remove('is-copied');
                    copyBtn.setAttribute('aria-label', 'Copy transcription');
                }, 1500);
            }).catch(() => showChatSnackbar('Could not copy dictation', 'error'));
            return;
        }
        const toggle = e.target.closest('.activity-step-toggle');
        if (!toggle) return;
        e.preventDefault();
        const step = toggle.closest('.activity-step');
        if (!step) return;
        const expanded = !step.classList.contains('activity-step--expanded');
        step.classList.toggle('activity-step--expanded', expanded);
        step.classList.toggle('activity-step--collapsed', !expanded);
        toggle.setAttribute('aria-expanded', expanded ? 'true' : 'false');
        const body = step.querySelector('.activity-step-body');
        if (body) body.hidden = !expanded;
        syncActivityMessageAlignment(step);
    });
}

function syncActivityMessageAlignment(step) {
    const message = step && step.closest ? step.closest('.message.activity') : null;
    if (!message) return;
    const anyExpanded = Boolean(message.querySelector('.activity-step--expanded'));
    message.classList.toggle('activity--expanded', anyExpanded);
}

function createActivityMessageElement({ innerHtml, extraClass = '' }) {
    const div = document.createElement('div');
    div.className = `message activity${extraClass ? ` ${extraClass}` : ''}`;
    div.setAttribute('data-speakable', 'false');
    div.innerHTML = `
        <div class="message-avatar activity-avatar">${AVATAR_SVG_ACTIVITY}</div>
        <div class="message-content activity-content">
            ${innerHtml}
        </div>
    `;
    return div;
}

function assistantActivityTurnKey(assistantEl) {
    if (!assistantEl) return null;
    const turnId = assistantEl.dataset && assistantEl.dataset.turnChatId;
    return turnId != null && turnId !== '' ? String(turnId) : null;
}

function findAssistantActivitySibling(assistantEl) {
    if (!assistantEl || !chatMessages) return null;
    if (assistantEl.id === 'streamingAssistantMessage') {
        const streaming = document.getElementById('streamingAssistantActivity');
        if (streaming) return streaming;
    }
    const prev = assistantEl.previousElementSibling;
    if (prev && prev.classList.contains('message') && prev.classList.contains('activity') && prev.classList.contains('assistant-turn-activity')) {
        const key = assistantActivityTurnKey(assistantEl);
        if (key == null || prev.dataset.turnChatId === key) return prev;
    }
    const key = assistantActivityTurnKey(assistantEl);
    if (key != null) {
        const match = [...chatMessages.querySelectorAll('.message.activity.assistant-turn-activity')]
            .find(el => el.dataset.turnChatId === key);
        if (match) return match;
    }
    return null;
}

function insertDomNodeAfter(newNode, referenceNode) {
    if (!referenceNode || !referenceNode.parentNode) return;
    referenceNode.parentNode.insertBefore(newNode, referenceNode.nextSibling);
}

function findAssistantTurnActivityBlocks(assistantEl) {
    if (!assistantEl || !chatMessages) return [];
    const key = assistantActivityTurnKey(assistantEl);
    if (key == null) return [];
    return [...chatMessages.querySelectorAll('.message.activity.assistant-turn-activity')]
        .filter(el => el.dataset.turnChatId === key);
}

function getOrCreateAssistantActivitySibling(assistantEl) {
    const blocks = findAssistantTurnActivityBlocks(assistantEl);
    const last = blocks.length ? blocks[blocks.length - 1] : null;
    if (last && last.querySelectorAll('.activity-step').length < MAX_ACTIVITY_STEPS_PER_GROUP) {
        return last;
    }
    const sibling = createToolExecutionGroupElement({
        role: 'tool_group',
        timestamp: Date.now(),
        turn_chat_id: assistantActivityTurnKey(assistantEl),
        tools: [],
        assistant_turn_activity: true
    });
    if (assistantEl.id === 'streamingAssistantMessage' && !blocks.length) {
        sibling.id = 'streamingAssistantActivity';
    }
    if (assistantEl.parentNode === chatMessages) {
        if (!blocks.length) {
            chatMessages.insertBefore(sibling, assistantEl);
        } else {
            insertDomNodeAfter(sibling, blocks[blocks.length - 1]);
        }
    }
    return sibling;
}

function appendAssistantActivity(assistantEl, tools) {
    if (!assistantEl || !Array.isArray(tools) || !tools.length || !chatMessages) return;
    tools.forEach(tool => {
        if (isStandaloneSystemActivity(tool)) {
            appendStandaloneToolActivity(tool);
            return;
        }
        const sibling = getOrCreateAssistantActivitySibling(assistantEl);
        const list = sibling.querySelector('.activity-steps');
        if (list) list.insertAdjacentHTML('beforeend', toolExecutionItemHtml(tool));
        sibling.querySelectorAll('.activity-step').forEach(syncActivityMessageAlignment);
    });
    assistantEl.classList.add('assistant--with-activity');
    scrollToBottom();
}

function extractAssistantActivityForPreserve(assistantEl) {
    const sibling = findAssistantActivitySibling(assistantEl);
    return sibling ? sibling.outerHTML : '';
}

function restoreAssistantEmbeddedActivity(assistantEl, activityHtml) {
    if (!assistantEl || !activityHtml || !chatMessages) return;
    const existing = findAssistantActivitySibling(assistantEl);
    if (existing) existing.remove();
    assistantEl.insertAdjacentHTML('beforebegin', activityHtml);
    const restored = findAssistantActivitySibling(assistantEl);
    if (restored && restored.id === 'streamingAssistantActivity') {
        restored.id = '';
    }
    assistantEl.classList.add('assistant--with-activity');
}

const BUILT_TOOL_ACTIVITY_LABELS = [
    [/^built missing capability/i, 'Built capability'],
    [/^building a missing capability/i, 'Building capability'],
    [/^completed computer-use loop/i, 'Computer use'],
];

function builtToolActivityLabel(title) {
    if (/^step\s+\d+:/i.test(title)) return title;
    const match = BUILT_TOOL_ACTIVITY_LABELS.find(([pattern]) => pattern.test(title));
    return match ? match[1] : '';
}

function activityCollapsedActionLabel(title, event) {
    let t = String(title || '').trim();
    if (!t) {
        const tool = String((event && event.tool_name) || 'tool').replace(/_/g, ' ').trim();
        return tool ? tool.charAt(0).toUpperCase() + tool.slice(1) : 'Activity';
    }
    t = t.replace(/^Executed\s+/i, '').trim();
    if (/^sent ticket\b/i.test(t)) return 'Sent ticket';
    if (/^screenshot/i.test(t)) return 'Screenshot Analyzer';
    if (/^type text\b/i.test(t)) return 'Type Text';
    if (/^ran helper code/i.test(t)) return 'Ran helper code';
    const generatedToolLabel = builtToolActivityLabel(t);
    if (generatedToolLabel) return generatedToolLabel;
    if (/^inspected files/i.test(t)) return 'Inspected files';
    if (/^checked mode control/i.test(t)) return 'Checked mode control';
    const bracket = t.match(/^\[([^\]]+)\]/);
    if (bracket) {
        const inner = bracket[1].replace(/_/g, ' ').trim();
        if (inner) return inner.charAt(0).toUpperCase() + inner.slice(1);
    }
    const beforeQuote = t.split(/["']/)[0].trim().replace(/[.:]+$/, '');
    if (beforeQuote && beforeQuote.length < t.length && beforeQuote.length <= 48) {
        return beforeQuote;
    }
    if (t.length <= 48) return t;
    return t.split(/\s+/).slice(0, 4).join(' ');
}

function activityStepLabel(title, event) {
    const toolName = (event && event.tool_name) || '';
    if (toolName === 'chat_settings') {
        const detail = String((event.result_detail || event.result_summary || '')).trim();
        const firstLine = detail.split('\n').map(line => line.trim()).find(Boolean);
        if (firstLine) return firstLine;
    }
    if (toolName === 'read_aloud') {
        return String((event && event.title) || title || 'Read aloud').trim();
    }
    if (toolName === 'execute_code') {
        const metaDesc = String(
            (event && event.metadata && event.metadata.arguments && event.metadata.arguments.description) || ''
        ).replace(/\s+/g, ' ').trim();
        const rawTitle = String((event && event.title) || title || '').replace(/\s+/g, ' ').trim();
        const chosen = (rawTitle && !/^ran helper code$/i.test(rawTitle)) ? rawTitle : metaDesc;
        if (chosen) {
            return chosen.length > 64 ? `${chosen.slice(0, 63).trimEnd()}…` : chosen;
        }
        return 'Ran helper code';
    }
    if (toolName === 'context_note') {
        return 'Dictation';
    }
    const short = activityCollapsedActionLabel(title, event);
    return String(short || '').replace(/^system activity:\s*/i, '').trim() || 'Activity';
}

function buildActivityCollapsibleStep({ timestamp, label, bodyHtml, safeStatus = 'completed', extraClass = '', toolEventId = '', copyText = '' }) {
    const ts = _formatTimestamp(timestamp || Date.now());
    const eventIdAttr = toolEventId ? ` data-tool-event-id="${escapeHtml(toolEventId)}"` : '';
    const copyHtml = copyText
        ? `<button type="button" class="activity-step-copy" aria-label="Copy transcription" title="Copy">
                <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>
           </button>
           <textarea class="activity-step-copy-source" hidden readonly>${escapeHtml(copyText)}</textarea>`
        : '';
    return `
        <div class="activity-step activity-step--collapsed activity-step--${safeStatus}${extraClass ? ` ${extraClass}` : ''}"${eventIdAttr}>
            <div class="activity-step-bar">
                ${copyHtml}
                <button type="button" class="activity-step-toggle" aria-expanded="false">
                    <span class="activity-step-time">${ts}</span>
                    <span class="activity-step-label">${escapeHtml(label)}</span>
                    <svg class="activity-step-chevron" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M6 9l6 6 6-6"/></svg>
                </button>
            </div>
            <div class="activity-step-body" hidden>${bodyHtml}</div>
        </div>
    `;
}

function createWorkflowEventElement(message) {
    const event = (message && message.workflow_event) || {};
    const status = String(event.status || 'running').toLowerCase();
    const type = String(event.type || 'event').replace(/_/g, ' ');
    const safeStatus = ['running', 'waiting', 'completed', 'failed', 'cancelled', 'passed'].includes(status) ? status : 'running';
    const workflowName = event.workflow_name || 'Workflow';
    const stepName = event.step_name || '';
    const summary = event.summary || message.content || '';
    const phase = event.phase || '';

    const meta = [];
    if (phase) meta.push(`<span class="activity-meta-chip">${escapeHtml(phase)}</span>`);
    if (stepName) meta.push(`<span class="activity-meta-chip">${escapeHtml(stepName)}</span>`);
    const metaHtml = meta.length ? `<div class="activity-meta">${meta.join('')}</div>` : '';
    const statusHtml = safeStatus !== 'completed' && safeStatus !== 'passed'
        ? `<span class="activity-status activity-status--${safeStatus}">${escapeHtml(safeStatus)}</span>`
        : '';

    const bodyHtml = `
        ${statusHtml ? `<div class="activity-step-meta-row">${statusHtml}</div>` : ''}
        <div class="activity-step-kind">${escapeHtml(type)}</div>
        ${summary ? `<div class="activity-step-detail">${formatMessage(summary)}</div>` : ''}
        ${metaHtml}
    `;
    const innerHtml = `<div class="activity-steps">${buildActivityCollapsibleStep({
        timestamp: message.timestamp,
        label: activityStepLabel(workflowName, { tool_name: 'workflow' }),
        bodyHtml,
        safeStatus,
        extraClass: 'workflow-event'
    })}</div>`;
    const el = createActivityMessageElement({
        innerHtml,
        extraClass: `workflow-event workflow-event--${safeStatus}`
    });
    const domKey = workflowEventDomKey(event);
    if (domKey) el.dataset.workflowEventKey = domKey;
    const step = el.querySelector('.activity-step');
    if (step) syncActivityMessageAlignment(step);
    return el;
}

function getLateToolInsertAnchor() {
    if (!chatMessages) return null;
    const nodes = [...chatMessages.children].filter(el =>
        el.classList && el.classList.contains('message') && el.id !== 'transcriptionStatus'
    );
    const last = nodes[nodes.length - 1];
    if (last && last.classList.contains('assistant')) {
        return last;
    }
    return null;
}

function toolStatusLabel(status) {
    const s = String(status || 'completed').toLowerCase();
    if (s === 'completed' || s === 'passed') return '';
    if (s === 'failed') return 'Failed';
    return s.charAt(0).toUpperCase() + s.slice(1);
}

function toolDisplayTitle(event) {
    const toolName = event.tool_name || 'tool';
    const raw = event.title || toolName.replace(/_/g, ' ');
    return String(raw)
        .replace(/^Executed\s+/i, '')
        .replace(/_/g, ' ')
        .trim();
}

function normalizedTraceText(value) {
    return String(value || '')
        .replace(/\s+/g, ' ')
        .replace(/[.。]+$/g, '')
        .trim()
        .toLowerCase();
}

function toolExecutionItemHtml(message) {
    const event = (message && message.tool_event) || {};
    const status = String(event.status || 'completed').toLowerCase();
    const safeStatus = ['completed', 'failed', 'running', 'cancelled', 'skipped', 'passed'].includes(status) ? status : 'completed';
    const title = toolDisplayTitle(event);
    const detail = (event.result_detail || event.result_summary || message.content || '').trim();
    const compact = Boolean(event.compact);
    const activityStyle = event.activity_style === 'passive' ? 'passive' : 'active';
    const statusLabel = toolStatusLabel(safeStatus);
    const statusHtml = statusLabel ? `<span class="activity-status activity-status--${safeStatus}">${escapeHtml(statusLabel)}</span>` : '';
    const meta = [];
    if (event.routing_path) meta.push(`<span class="activity-meta-chip">${escapeHtml(event.routing_path)}</span>`);
    const collapsedAction = activityCollapsedActionLabel(title, event);
    const fullAction = String(title || '').replace(/^Executed\s+/i, '').trim();
    const titleHtml = fullAction && fullAction !== collapsedAction
        ? `<div class="activity-step-detail activity-step-detail--title">${formatMessage(fullAction)}</div>`
        : '';
    const bodyHtml = `
        ${statusHtml ? `<div class="activity-step-meta-row">${statusHtml}</div>` : ''}
        ${titleHtml}
        <div class="activity-step-detail${compact ? ' activity-step-detail--muted' : ''}">${formatMessage(detail && detail !== fullAction ? detail : (detail || title))}</div>
        ${meta.length ? `<div class="activity-meta">${meta.join('')}</div>` : ''}
    `;
    return buildActivityCollapsibleStep({
        timestamp: message.timestamp,
        label: activityStepLabel(title, event),
        bodyHtml,
        safeStatus,
        extraClass: `${compact ? 'activity-step--compact ' : ''}activity-step--${activityStyle}`.trim(),
        toolEventId: message.tool_event_id || event.event_id || '',
        copyText: event.tool_name === 'context_note' ? detail : ''
    });
}

function createToolExecutionGroupElement(message) {
    const tools = Array.isArray(message.tools) ? message.tools : [];
    const extraClasses = ['tool-execution-group'];
    if (message.assistant_turn_activity) extraClasses.push('assistant-turn-activity');
    const innerHtml = `<div class="activity-steps">${tools.map(toolExecutionItemHtml).join('')}</div>`;
    const el = createActivityMessageElement({
        innerHtml,
        extraClass: extraClasses.join(' ')
    });
    const turnChatId = message.turn_chat_id || (tools[0] && tools[0].turn_chat_id);
    if (turnChatId != null && turnChatId !== '') {
        el.dataset.turnChatId = String(turnChatId);
    }
    el.querySelectorAll('.activity-step').forEach(syncActivityMessageAlignment);
    return el;
}

function createToolExecutionElement(message) {
    return createToolExecutionGroupElement({
        role: 'tool_group',
        timestamp: message.timestamp,
        tools: [message]
    });
}

function formatMessage(text) {
    if (!text) return '';
    
    // Escape HTML
    let html = escapeHtml(text);
    
    // Mermaid diagrams — preview + open in freestanding viewer
    html = html.replace(/```mermaid\s*\n([\s\S]*?)```/g, (match, code) => {
        const decoded = document.createElement('textarea');
        decoded.innerHTML = code;
        const trimmed = decoded.value.trim();
        const encoded = encodeURIComponent(trimmed);
        return (
            '<div class="mermaid-inline-block" data-mermaid-code="' + encoded + '">' +
            '<div class="mermaid-inline-header">' +
            '<span>Mermaid diagram</span>' +
            '<button type="button" class="mermaid-inline-open" data-mermaid-open>Open diagram</button>' +
            '</div>' +
            '<div class="mermaid-inline-preview"><pre><code>' + escapeHtml(trimmed) + '</code></pre></div>' +
            '</div>'
        );
    });
    
    // Format code blocks (non-mermaid)
    html = html.replace(/```(\w+)?\n([\s\S]*?)```/g, (match, lang, code) => {
        return `<pre><code>${code.trim()}</code></pre>`;
    });
    
    // Format inline code
    html = html.replace(/`([^`]+)`/g, '<code>$1</code>');
    
    // Format links
    html = html.replace(/(https?:\/\/[^\s]+)/g, '<a href="$1" target="_blank" style="color: #19c37d;">$1</a>');
    
    // Format line breaks
    html = html.replace(/\n/g, '<br>');
    
    return html;
}

// Antigravity-style live task progress checklist + focus/elapsed footer for Oracle / Orchestrator chats.
let _currentChatStepsId = null;
let _currentChatSteps = [];
let _currentChatStepsFocus = '';
let _currentChatStepsStartedAtMs = null;
let _chatStepsElapsedTimer = null;
let _chatStepsCollapsed = false;

function _formatChatStepsElapsed(startedAtMs) {
    if (!startedAtMs || !Number.isFinite(startedAtMs)) return '';
    const totalSec = Math.max(0, Math.floor((Date.now() - startedAtMs) / 1000));
    const hrs = Math.floor(totalSec / 3600);
    const mins = Math.floor((totalSec % 3600) / 60);
    const secs = totalSec % 60;
    if (hrs > 0) return `${hrs}h ${mins}m ${secs}s`;
    if (mins > 0) return `${mins}m ${secs}s`;
    return `${secs}s`;
}

function _stopChatStepsElapsedTimer() {
    if (_chatStepsElapsedTimer) {
        clearInterval(_chatStepsElapsedTimer);
        _chatStepsElapsedTimer = null;
    }
}

function _startChatStepsElapsedTimer() {
    _stopChatStepsElapsedTimer();
    _chatStepsElapsedTimer = setInterval(() => {
        const el = document.querySelector('[data-chat-steps-card] [data-steps-elapsed]');
        if (!el || !_currentChatStepsStartedAtMs) {
            _stopChatStepsElapsedTimer();
            return;
        }
        el.textContent = _formatChatStepsElapsed(_currentChatStepsStartedAtMs);
    }, 1000);
}

function _chatStepStatusIconHtml(status) {
    const st = String(status || 'pending').toLowerCase();
    if (st === 'done') {
        return '<span class="ag-step-icon is-done" aria-hidden="true"><svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.45" stroke-linecap="round" stroke-linejoin="round"><circle cx="8" cy="8" r="6"></circle><path d="M5.4 8.2l1.75 1.75L10.8 6.3"></path></svg></span>';
    }
    if (st === 'in_progress') {
        return '<span class="ag-step-icon is-active" aria-hidden="true"><svg viewBox="0 0 16 16"><circle class="ag-dot d1" cx="5.4" cy="5.4" r="1.45"></circle><circle class="ag-dot d2" cx="10.6" cy="5.4" r="1.45"></circle><circle class="ag-dot d3" cx="10.6" cy="10.6" r="1.45"></circle><circle class="ag-dot d4" cx="5.4" cy="10.6" r="1.45"></circle></svg></span>';
    }
    if (st === 'failed') {
        return '<span class="ag-step-icon is-failed" aria-hidden="true"><svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.45" stroke-linecap="round"><circle cx="8" cy="8" r="6"></circle><path d="M5.8 5.8l4.4 4.4M10.2 5.8l-4.4 4.4"></path></svg></span>';
    }
    if (st === 'skipped') {
        return '<span class="ag-step-icon is-skipped" aria-hidden="true"><svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.45" stroke-linecap="round"><circle cx="8" cy="8" r="6"></circle><path d="M5.5 8h5"></path></svg></span>';
    }
    return '<span class="ag-step-icon is-pending" aria-hidden="true"><svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.45"><circle cx="8" cy="8" r="6"></circle></svg></span>';
}

function renderChatStepsCard() {
    if (typeof chatMessages === 'undefined' || !chatMessages) return;
    const existing = chatMessages.querySelector('[data-chat-steps-card]');
    const steps = Array.isArray(_currentChatSteps)
        ? _currentChatSteps.filter((item) => item && typeof item === 'object' && String(item.title || '').trim())
        : [];
    if (!steps.length || _currentChatStepsId == null || Number(_currentChatStepsId) !== Number(currentChatId)) {
        _stopChatStepsElapsedTimer();
        if (existing) existing.remove();
        return;
    }
    const activeStep = steps.find((s) => String(s.status || '').toLowerCase() === 'in_progress') || null;
    const rows = steps
        .map((step) => {
            const st = String(step.status || 'pending').toLowerCase();
            const statusLabel =
                st === 'done'
                    ? 'Completed'
                    : st === 'in_progress'
                    ? 'In progress'
                    : st === 'failed'
                    ? 'Failed'
                    : st === 'skipped'
                    ? 'Skipped'
                    : 'Pending';
            return `<li class="ag-step-row status-${escapeHtml(st)}" data-step-status="${escapeHtml(st)}">
                ${_chatStepStatusIconHtml(st)}
                <span class="ag-step-title">${escapeHtml(step.title)}</span>
                <span class="sr-only">${statusLabel}</span>
            </li>`;
        })
        .join('');
    const focusLabel = String(_currentChatStepsFocus || (activeStep ? activeStep.title : '') || '').trim();
    const showFooter = Boolean(activeStep && focusLabel);
    const elapsedText = showFooter && _currentChatStepsStartedAtMs
        ? _formatChatStepsElapsed(_currentChatStepsStartedAtMs)
        : '';
    const footerHtml = showFooter
        ? `<button type="button" class="ag-steps-footer${_chatStepsCollapsed ? ' is-collapsed' : ''}" data-steps-footer-toggle aria-expanded="${_chatStepsCollapsed ? 'false' : 'true'}">
            <span class="ag-steps-focus">${escapeHtml(focusLabel)}</span>
            ${elapsedText ? `<span class="ag-steps-elapsed" data-steps-elapsed>${escapeHtml(elapsedText)}</span>` : ''}
            <span class="ag-steps-chevron" aria-hidden="true">›</span>
        </button>`
        : '';
    const html = `<section class="ag-steps-card${_chatStepsCollapsed ? ' is-collapsed' : ''}" aria-label="Task progress checklist"><ol class="ag-steps-list">${rows}</ol></section>${footerHtml}`;
    let wrap = existing;
    if (!wrap) {
        wrap = document.createElement('div');
        wrap.className = 'chat-steps-wrap';
        wrap.setAttribute('data-chat-steps-card', '');
    }
    wrap.innerHTML = html;
    const toggleBtn = wrap.querySelector('[data-steps-footer-toggle]');
    if (toggleBtn) {
        toggleBtn.addEventListener('click', () => {
            _chatStepsCollapsed = !_chatStepsCollapsed;
            renderChatStepsCard();
        });
    }
    const anchor =
        document.getElementById('streamingAssistantMessage') ||
        document.getElementById('streamingAssistantActivity') ||
        document.getElementById('typingIndicator');
    if (anchor && anchor.parentNode === chatMessages) {
        chatMessages.insertBefore(wrap, anchor);
    } else if (wrap.parentNode !== chatMessages) {
        chatMessages.appendChild(wrap);
    }
    if (showFooter && _currentChatStepsStartedAtMs) {
        _startChatStepsElapsedTimer();
    } else {
        _stopChatStepsElapsedTimer();
    }
}

function clearStaleChatSteps() {
    if (!Array.isArray(_currentChatSteps) || !_currentChatSteps.length) return;
    const hasActive = _currentChatSteps.some((s) => String(s?.status || '').toLowerCase() === 'in_progress');
    if (hasActive) return;
    _currentChatSteps = [];
    _currentChatStepsFocus = '';
    _currentChatStepsStartedAtMs = null;
    renderChatStepsCard();
}

function syncChatSteps(chatId, steps, meta = null) {
    if (chatId == null) return;
    if (currentChatId != null && Number(chatId) !== Number(currentChatId)) return;
    const switching = _currentChatStepsId !== Number(chatId);
    _currentChatStepsId = Number(chatId);
    _currentChatSteps = Array.isArray(steps) ? steps : [];
    if (switching) _chatStepsCollapsed = false;
    const hasActive = _currentChatSteps.some((s) => String(s?.status || '').toLowerCase() === 'in_progress');
    if (meta && typeof meta === 'object') {
        if (typeof meta.focus === 'string') {
            _currentChatStepsFocus = meta.focus.trim();
        } else if (!hasActive) {
            _currentChatStepsFocus = '';
        }
        if (meta.started_at) {
            const parsed = Date.parse(meta.started_at);
            _currentChatStepsStartedAtMs = Number.isFinite(parsed) ? parsed : Date.now();
        } else if (hasActive) {
            if (!_currentChatStepsStartedAtMs || switching) _currentChatStepsStartedAtMs = Date.now();
        } else {
            _currentChatStepsStartedAtMs = null;
        }
    } else if (hasActive) {
        if (!_currentChatStepsStartedAtMs || switching) _currentChatStepsStartedAtMs = Date.now();
    } else {
        _currentChatStepsFocus = '';
        _currentChatStepsStartedAtMs = null;
    }
    renderChatStepsCard();
    if (_currentChatSteps.length && typeof scrollToBottom === 'function') {
        scrollToBottom();
    }
}

