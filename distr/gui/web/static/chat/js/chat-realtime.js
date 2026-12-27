/**
 * Start or ensure WebSocket is connected and subscribed to the current chat.
 * @param {boolean} force - If true, bypass isStreaming guard (use when ensuring connection before send).
 */
function startChatWebSocket(force) {
    if (currentChatId == null) return;
    const chatId = currentChatId;
    if (chatWs && chatWs.readyState === WebSocket.OPEN) {
        if (chatWsSubscribedId === chatId) return;
        chatWsSubscribedId = chatId;
        chatWs.send(JSON.stringify({ subscribe: chatId }));
        return;
    }
    // Clear any pending reconnect before opening a fresh connection
    if (chatWsReconnectTimer) { clearTimeout(chatWsReconnectTimer); chatWsReconnectTimer = null; }
    if (chatWs) {
        chatWs.onclose = null;
        chatWs.close();
        chatWs = null;
    }
    try {
        const wsBase = getChatWsUrl();
        const separator = wsBase.includes('?') ? '&' : '?';
        const url = wsBase + (chatId ? `${separator}chat_id=${chatId}` : '');
        chatWs = new WebSocket(url);
        chatWsSubscribedId = chatId;
        chatWs.onmessage = (event) => {
            try {
                const msg = JSON.parse(event.data);
                if (msg.type === 'chat_list_changed') {
                    loadChats().catch(() => {});
                    return;
                }
                if (msg.type === 'pong') {
                    chatWsLastPongAt = Date.now();
                    return;
                }
                if (msg.event === 'message_added') {
                    handleChatEventMessageAdded(msg);
                    return;
                }
                if (msg.event === 'stream_started') {
                    handleChatEventStreamStarted(msg);
                    return;
                }
                if (msg.event === 'stream_token') {
                    handleChatEventStreamToken(msg);
                    return;
                }
                if (msg.event === 'stream_finished') {
                    handleChatEventStreamFinished(msg);
                    return;
                }
                if (msg.event === 'stream_error') {
                    handleChatEventStreamError(msg);
                    return;
                }
                if (msg.event === 'agent_reply_progress') {
                    handleAgentReplyProgress(msg);
                    return;
                }
                if (msg.event === 'tool_executed') {
                    handleChatEventToolExecuted(msg);
                    return;
                }
                if (msg.event === 'workflow_event') {
                    handleChatEventWorkflow(msg);
                    return;
                }
                if (msg.event === 'turn_event' || msg.type === 'turn_event') {
                    handleChatTurnEvent(msg);
                    return;
                }
                if (msg.event === 'thread_steps' && Array.isArray(msg.steps)) {
                    if (Number(msg.chat_id) === Number(currentChatId) && typeof syncChatSteps === 'function') {
                        syncChatSteps(msg.chat_id, msg.steps, {
                            focus: typeof msg.focus === 'string' ? msg.focus : '',
                            started_at: msg.started_at || null,
                        });
                    }
                    return;
                }
                if (msg.event === 'transcription_progress') {
                    _ensureViewingLiveChatForVoice(msg.chat_id);
                    if (Number(msg.chat_id) === Number(currentChatId)) {
                        queueTranscriptionStatusUpdate(
                            msg.status != null ? msg.status : '',
                            Boolean(msg.done),
                            Boolean(msg.clear_live_preview),
                            Boolean(msg.discard_live_preview)
                        );
                    }
                    return;
                }
                if (msg.type === 'agent_chat_changed') {
                    // Oracle / voice / PUT /api/agent-conversation-audit/current moved the live agent: star and loadedChatId follow.
                    const liveId = msg.agent_current_chat_id != null ? Number(msg.agent_current_chat_id) : null;
                    if (liveId && !Number.isNaN(liveId)) {
                        loadedChatId = liveId;
                        agentCurrentChatId = liveId;
                        updateActiveChat();
                    }
                    loadChats().catch(() => {});
                    return;
                }
                if (msg.type === 'chat_updated' && msg.chat_id === currentChatId) {
                    if (streamingChatId === currentChatId && _agentStreamWaiters.has(Number(currentChatId))) {
                        // Fallback: stream_finished never fired (e.g. legacy provider). Fetch and render, then resolve.
                        fetch(_chatDetailUrl(currentChatId)).then(r => r.json()).then(data => {
                            const wrap = document.getElementById('streamingAssistantMessage');
                            if (wrap) {
                                const textEl = document.getElementById('streamingAssistantText');
                                const raw = textEl ? textEl.textContent : '';
                                const messages = data.messages || [];
                                const lastAssistant = messages.filter(m => m.role === 'assistant').pop();
                                const content = (lastAssistant && lastAssistant.content) || raw;
                                wrap.id = '';
                                wrap.innerHTML = `
                                    <div class="message-avatar">${assistantAvatarHtml()}</div>
                                    <div class="message-content">
                                        <div class="message-text">${formatMessage(content)}</div>
                                        <div class="message-actions">
                                            <button class="message-action-btn" onclick="copyMessage(this)">Copy</button>
                                            <button class="message-action-btn message-action-play" onclick="playTTS(this)" title="Play with TTS">Play</button>
                                        </div>
                                    </div>
                                `;
                                _lastStreamFinalizedPlain = _normalizeMsgPlain(content);
                            }
                            streamingChatId = null;
                            removeTypingIndicator();
                            _resolveAgentStreamWaiter(currentChatId);
                            updateChatSettingsDisplay({
                                title: data.title || 'New conversation',
                                agent_name: data.agent_name,
                                provider: data.provider || '-',
                                model_name: data.model_name || '-',
                                voice_provider: data.voice_provider,
                                voice_model: data.voice_model, voice_model_display: data.voice_model_display, context_stats: data.context_stats, compact_checkpoint: data.compact_checkpoint
                            });
                            scrollToBottom();
                            syncRenderedMessageCountFromDom();
                            _suppressChatUpdatedFetchUntil = Date.now() + 2500;
                        }).catch(() => {});
                        return;
                    }
                    if (streamingChatId === currentChatId) {
                        fetch(_chatDetailUrl(currentChatId)).then(r => r.json()).then(data => {
                            mergeChatUpdatedDuringStream(data.messages || []);
                            updateChatSettingsDisplay({
                                title: data.title || 'New conversation',
                                agent_name: data.agent_name,
                                provider: data.provider || '-',
                                model_name: data.model_name || '-',
                                voice_provider: data.voice_provider,
                                voice_model: data.voice_model, voice_model_display: data.voice_model_display, context_stats: data.context_stats, compact_checkpoint: data.compact_checkpoint
                            });
                            scrollToBottom();
                        }).catch(() => {});
                        return;
                    }
                    if (Date.now() < _suppressChatUpdatedFetchUntil) {
                        return;
                    }
                    if (isStreaming && streamingChatId !== currentChatId) {
                        fetch(_chatDetailUrl(currentChatId)).then(r => r.json()).then(data => {
                            mergeChatUpdatedDuringStream(data.messages || []);
                            updateChatSettingsDisplay({
                                title: data.title || 'New conversation',
                                agent_name: data.agent_name,
                                provider: data.provider || '-',
                                model_name: data.model_name || '-',
                                voice_provider: data.voice_provider,
                                voice_model: data.voice_model, voice_model_display: data.voice_model_display, context_stats: data.context_stats, compact_checkpoint: data.compact_checkpoint
                            });
                            scrollToBottom();
                        }).catch(() => {});
                        return;
                    }
                    fetch(_chatDetailUrl(currentChatId)).then(r => r.json()).then(data => {
                        _chatHasMoreMessages = Boolean(data.has_more_messages);
                        _chatTotalMessages = Number(data.total_messages || (data.messages || []).length || 0);
                        renderMessages(data.messages || [], true);
                        renderLoadEarlierMessagesControl(currentChatId);
                        updateChatSettingsDisplay({
                            title: data.title || 'New conversation',
                            agent_name: data.agent_name,
                            provider: data.provider || '-',
                            model_name: data.model_name || '-',
                            voice_provider: data.voice_provider,
                            voice_model: data.voice_model, voice_model_display: data.voice_model_display, context_stats: data.context_stats, compact_checkpoint: data.compact_checkpoint
                        });
                        scrollToBottom();
                    }).catch(() => {});
                }
            } catch (e) {}
        };
        chatWs.onclose = () => {
            if (chatWsHeartbeatTimer) { clearInterval(chatWsHeartbeatTimer); chatWsHeartbeatTimer = null; }
            chatWs = null;
            chatWsSubscribedId = null;
            // Auto-reconnect if we still have an active chat, with exponential backoff
            if (currentChatId != null) {
                chatWsReconnectTimer = setTimeout(() => {
                    chatWsReconnectTimer = null;
                    chatWsReconnectDelay = Math.min(chatWsReconnectDelay * 2, 30000);
                    startChatWebSocket(true);
                }, chatWsReconnectDelay);
            }
        };
        chatWs.onopen = () => {
            chatWs.send(JSON.stringify({subscribe_topic: 'chat_list'}));
            chatWsReconnectDelay = 1000; // reset backoff on successful connect
            chatWsLastPongAt = Date.now();
            // onclose nulls chatWsSubscribedId, so the old check was never true on a
            // reconnect: the socket came back UNSUBSCRIBED and silently delivered
            // no events. Live updates only reappeared after a page refresh.
            const subscribeId = chatWsSubscribedId != null ? chatWsSubscribedId : currentChatId;
            if (subscribeId != null && chatWs.readyState === WebSocket.OPEN) {
                chatWsSubscribedId = subscribeId;
                chatWs.send(JSON.stringify({ subscribe: subscribeId }));
            }
            // The durable ledger is the recovery source for any events dropped
            // while the socket was disconnected.
            recoverTurnState(chatId);
            if (chatWsHeartbeatTimer) clearInterval(chatWsHeartbeatTimer);
            chatWsHeartbeatTimer = setInterval(() => {
                if (!chatWs || chatWs.readyState !== WebSocket.OPEN) return;
                if (Date.now() - chatWsLastPongAt > CHAT_WS_STALE_MS) {
                    console.warn('Chat WebSocket heartbeat stale; reconnecting');
                    chatWs.close();
                    return;
                }
                chatWs.send(JSON.stringify({ type: 'ping', sent_at: Date.now() }));
            }, CHAT_WS_HEARTBEAT_MS);
        };
    } catch (e) {
        console.debug('Chat WebSocket error:', e);
    }
}

function recoverTurnState(chatId) {
    const requested = Number(chatId);
    if (!requested) return;
    if (requested === Number(_lastChatLoadedId) && (Date.now() - _lastChatLoadedAt) < 4000) {
        return;
    }
    fetch(`${API_BASE}/agent-conversations/${requested}?limit=20`)
        .then(response => response.ok ? response.json() : null)
        .then(data => {
            if (!data || Number(currentChatId) !== requested) return;
            renderTurnState(data.active_turn, data.turns || []);
        })
        .catch(() => {});
}

/** Track user message content already rendered optimistically by sendMessage()
    so handleChatEventMessageAdded can skip duplicates but render voice/PTT messages. */
let _optimisticUserMessages = new Map();  // normalized first-100-chars -> timestamp
const OPTIMISTIC_USER_MESSAGE_TTL_MS = 15000;

function _addOptimisticUserMessage(key) {
    const normalized = _normalizeMsgPlain(key).substring(0, 100);
    if (!normalized) return;
    _optimisticUserMessages.set(normalized, Date.now());
}

function _hasRecentOptimisticUserMessage(key) {
    const normalized = _normalizeMsgPlain(key).substring(0, 100);
    if (!normalized) return false;
    const now = Date.now();
    for (const [storedKey, storedAt] of _optimisticUserMessages.entries()) {
        if (!storedAt || now - Number(storedAt) > OPTIMISTIC_USER_MESSAGE_TTL_MS) {
            _optimisticUserMessages.delete(storedKey);
        }
    }
    return _optimisticUserMessages.has(normalized);
}

function _normalizeMsgPlain(s) {
    return (s != null ? String(s) : '').replace(/\s+/g, ' ').trim();
}

/** Reconcile a persisted row with the exact optimistic bubble that preceded it.
    The row ID is the durable identity. Normalized text is only the compatibility
    bridge used until the server returns that identity. Consuming the marker keeps
    an identical phrase in a later turn from being mistaken for the earlier row. */
function reconcileOptimisticUserMessage(msg) {
    if (!msg || !chatMessages) return false;
    const plain = _normalizeMsgPlain(msg.content);
    const key = plain.substring(0, 100);
    if (!plain || !_hasRecentOptimisticUserMessage(key)) return false;
    const candidate = [...chatMessages.querySelectorAll('.message.user')]
        .filter(el => el.id !== 'transcriptionStatus')
        .reverse()
        .find(el => {
            if (el.dataset.turnChatId != null && el.dataset.turnChatId !== '') return false;
            const textEl = el.querySelector('.message-text');
            return !!(textEl && _normalizeMsgPlain(textEl.textContent) === plain);
        });
    _optimisticUserMessages.delete(key);
    if (!candidate) return false;
    if (msg.chat_row_id != null) {
        candidate.dataset.turnChatId = String(msg.chat_row_id);
    }
    const persistedTs = messageTimestampMs(msg);
    if (persistedTs) candidate.dataset.messageTs = String(persistedTs);
    return true;
}

/** Drop consecutive assistant messages with identical body (pipeline/WS double-write). */
function dedupeConsecutiveDuplicateAssistants(msgs) {
    if (!msgs || msgs.length < 2) return msgs;
    const out = [msgs[0]];
    for (let i = 1; i < msgs.length; i++) {
        const m = msgs[i];
        const prev = out[out.length - 1];
        if (m.role === 'assistant' && prev.role === 'assistant'
            && _normalizeMsgPlain(m.content) === _normalizeMsgPlain(prev.content)) {
            continue;
        }
        out.push(m);
    }
    return out;
}

function _lastRenderedUserBubblePlain() {
    const users = [...chatMessages.querySelectorAll('.message.user')].filter(
        el => el.id !== 'transcriptionStatus'
    );
    if (!users.length) return '';
    const te = users[users.length - 1].querySelector('.message-text');
    return te ? _normalizeMsgPlain(te.textContent) : '';
}

function _latestRenderedUserMessagePlain() {
    const users = [...chatMessages.querySelectorAll('.message.user')].filter(
        el => el.id !== 'transcriptionStatus'
    );
    if (!users.length) return '';
    const textEl = users[users.length - 1].querySelector('.message-text');
    return textEl ? _normalizeMsgPlain(textEl.textContent) : '';
}

function hasOpenUserTurnPlain(plain) {
    if (!plain || !chatMessages) return false;
    const nodes = [...chatMessages.querySelectorAll('.message')]
        .filter(el => {
            const id = el.id || '';
            return id !== 'transcriptionStatus'
                && id !== 'streamingAssistantMessage'
                && id !== 'streamingAssistantActivity'
                && id !== 'typingIndicator';
        });
    const last = nodes[nodes.length - 1];
    if (!last || !last.classList.contains('user')) return false;
    const textEl = last.querySelector('.message-text');
    return !!(textEl && _normalizeMsgPlain(textEl.textContent) === plain);
}

function _stopSttPreviewClock() {
    if (_sttPreviewClockInterval) {
        clearInterval(_sttPreviewClockInterval);
        _sttPreviewClockInterval = null;
    }
}

function hasRenderedUserMessagePlain(plain) {
    return hasRenderedMessagePlain('user', plain);
}

/** Live STT strip uses the same slot as timestamps — show the current time, not the word “Listening”. */
function _tickSttPreviewClock() {
    const lab = document.querySelector('#transcriptionStatus .stt-preview-label');
    if (!lab) return;
    const clock = _formatTimestamp(Date.now());
    lab.textContent = clock || '—';
}

function _ensureSttPreviewClockRunning() {
    _tickSttPreviewClock();
    if (!_sttPreviewClockInterval) {
        _sttPreviewClockInterval = setInterval(_tickSttPreviewClock, 1000);
    }
}

/** Keep `#transcriptionStatus` directly above `#streamingAssistantMessage` (appendChild order is wrong once the stream mounts first). */
function _ensureTranscriptionPreviewPlacement() {
    const preview = document.getElementById('transcriptionStatus');
    const streamEl = document.getElementById('streamingAssistantMessage');
    if (!preview || !chatMessages || preview.parentNode !== chatMessages) return;
    if (streamEl && streamEl.parentNode === chatMessages) {
        chatMessages.insertBefore(preview, streamEl);
    }
}

/** Remove the live STT preview. Do not touch the composer — dictation may have just typed into it. */
function _discardLiveTranscriptionUi() {
    _stopSttPreviewClock();
    const liveStt = document.getElementById('transcriptionStatus');
    if (liveStt) liveStt.remove();
    if (transcriptionStatusTimer) {
        clearTimeout(transcriptionStatusTimer);
        transcriptionStatusTimer = null;
    }
}

function isLoadedChatView() {
    return currentChatId != null && loadedChatId === currentChatId;
}

function canPromoteVoiceTranscriptInChat() {
    if (currentChatId == null) return false;
    return loadedChatId === currentChatId || agentCurrentChatId === currentChatId;
}

function workflowEventDomKey(event) {
    const ev = event || {};
    const runId = ev.run_id;
    const type = String(ev.type || 'event').toLowerCase();
    if (runId != null && runId !== '') {
        return `workflow-run:${runId}:${type}`;
    }
    if (ev.id) return `workflow-id:${ev.id}`;
    return null;
}

function hasRenderedToolEvent(msg) {
    if (!chatMessages || !msg) return false;
    const eventId = msg.id != null ? String(msg.id) : '';
    if (eventId) {
        const existing = chatMessages.querySelector(`[data-tool-event-id="${CSS.escape(eventId)}"]`);
        if (existing) return true;
    }
    if ((msg.tool_name || '') !== 'chat_settings') return false;
    const summary = String(msg.result_summary || msg.title || '').trim();
    if (!summary) return false;
    const labels = chatMessages.querySelectorAll('.activity-step-label');
    for (const label of labels) {
        if ((label.textContent || '').trim() === summary) return true;
    }
    return false;
}

function hasRenderedWorkflowEvent(event) {
    const key = workflowEventDomKey(event);
    if (!key || !chatMessages) return false;
    return !!chatMessages.querySelector(`[data-workflow-event-key="${key}"]`);
}

function isHiddenWorkflowEvent(event) {
    if (!event) return true;
    if (event.chat_suppressed === true) return true;
    if (event.chat_visible === false) return true;
    const type = String(event.type || '').trim().toLowerCase();
    // Scheduled/manual automations dispatch through the orchestrator; Automations hub owns run history.
    return type === 'automation_run';
}

function hasLiveUserTranscriptionPreview() {
    const liveStt = document.getElementById('transcriptionStatus');
    return !!(liveStt && liveStt.classList && liveStt.classList.contains('user'));
}

function promoteTranscriptionPreviewToUserMessage(committedText) {
    if (!chatMessages || !canPromoteVoiceTranscriptInChat()) return false;
    const liveStt = document.getElementById('transcriptionStatus');
    const previewTextEl = liveStt ? liveStt.querySelector('#transcriptionStatusText') : null;
    const plain = _normalizeMsgPlain(committedText != null ? committedText : (previewTextEl ? previewTextEl.textContent : ''));
    if (!plain || hasOpenUserTurnPlain(plain)) {
        _discardLiveTranscriptionUi();
        return false;
    }
    _stopSttPreviewClock();
    // Keep the spoken question in place while persistence catches up.
    const div = liveStt || createMessageElement({ role: 'user', content: plain, timestamp: Date.now() });
    div.id = '';
    div.dataset.messageTs = String(Date.now());
    if (previewTextEl) {
        previewTextEl.removeAttribute('id');
        previewTextEl.textContent = plain;
    }
    div.querySelector('.stt-preview-label')?.classList.remove('stt-preview-label');
    if (!div.isConnected) chatMessages.appendChild(div);
    _addOptimisticUserMessage(plain);
    _setCommittedLiveUserState(plain);
    syncRenderedMessageCountFromDom();
    scheduleRefreshChatHeaderStats();
    scrollToBottom();
    return true;
}

function ensureStreamingAssistantMessageElement() {
    const existing = document.getElementById('streamingAssistantMessage');
    if (existing) return existing;
    const div = document.createElement('div');
    div.className = 'message assistant';
    div.id = 'streamingAssistantMessage';
    div.innerHTML = `
        <div class="message-avatar">${assistantAvatarHtml()}</div>
        <div class="message-content">
            <div class="message-text" id="streamingAssistantText"></div>
            <div class="typing-indicator" id="streamingTypingIndicator">
                <div class="typing-dot"></div>
                <div class="typing-dot"></div>
                <div class="typing-dot"></div>
            </div>
            <div class="message-actions" style="display: none;"></div>
        </div>
    `;
    // A live reply belongs after history even when an old row's clock is ahead.
    div.dataset.messageTs = String(Date.now());
    chatMessages.appendChild(div);
    flushPendingAssistantTools(div, null);
    return div;
}

function restoreLiveChatState(chatId, messages = []) {
    if (!chatMessages || chatId == null || currentChatId !== chatId) return;
    const state = _getLiveChatState(chatId);
    if (!state) return;

    if (state.assistantStreaming && _messagesEndWithAssistant(messages)) {
        _clearLiveChatState(chatId);
        streamingChatId = null;
        isStreaming = false;
        setSendButtonStreaming(false);
        removeTypingIndicator();
        const staleStream = document.getElementById('streamingAssistantMessage');
        if (staleStream) staleStream.remove();
        const staleActivity = document.getElementById('streamingAssistantActivity');
        if (staleActivity) staleActivity.remove();
        return;
    }

    const pendingUserText = _normalizeMsgPlain(state.pendingUserText || '');
    if (pendingUserText && hasOpenUserTurnPlain(pendingUserText)) {
        if (state.assistantStreaming) {
            _updateLiveChatState(chatId, {
                pendingUserText: '',
                pendingUserPhase: null
            });
        } else {
            _clearLiveChatState(chatId);
            return;
        }
    } else if (pendingUserText) {
        if (state.pendingUserPhase === 'preview' && !document.getElementById('transcriptionStatus')) {
            showTranscriptionStatus(pendingUserText, false, false, false);
        } else if (state.pendingUserPhase === 'committed' && !hasOpenUserTurnPlain(pendingUserText)) {
            const div = createMessageElement({ role: 'user', content: pendingUserText, timestamp: Date.now() });
            insertMessageElementInOrder(div, { role: 'user', content: pendingUserText, timestamp: Date.now() });
            _addOptimisticUserMessage(pendingUserText.substring(0, 100));
            syncRenderedMessageCountFromDom();
        }
    }

    if (state.assistantStreaming) {
        streamingChatId = chatId;
        isStreaming = true;
        setSendButtonStreaming(true);
        removeTypingIndicator();
        const wrap = ensureStreamingAssistantMessageElement();
        const textEl = wrap.querySelector('#streamingAssistantText');
        const typingEl = wrap.querySelector('#streamingTypingIndicator');
        const assistantText = String(state.assistantText || '');
        if (textEl) textEl.textContent = assistantText;
        if (typingEl) typingEl.style.display = assistantText ? 'none' : '';
        _ensureTranscriptionPreviewPlacement();
    }
}

/** DB/API timestamps are naive UTC; normalize before parse so local display/order stay correct. */
function normalizeUtcTimestampInput(ts) {
    if (ts === undefined || ts === null || ts === '') return null;
    if (typeof ts === 'number') return ts;
    let value = String(ts).trim();
    if (!value) return null;
    if (/[zZ]$/.test(value) || /[+-]\d{2}:?\d{2}$/.test(value)) return value;
    if (/^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}/.test(value)) {
        return value.replace(' ', 'T') + 'Z';
    }
    return value;
}

function messageTimestampMs(message) {
    if (!message) return 0;
    const normalized = normalizeUtcTimestampInput(message.timestamp);
    if (normalized === null) return 0;
    if (typeof normalized === 'number') return normalized;
    const parsed = Date.parse(normalized);
    return Number.isFinite(parsed) ? parsed : 0;
}

function messageDomTimestampMs(node) {
    if (!node) return 0;
    const raw = node.dataset.messageTs;
    if (raw != null && raw !== '') {
        const parsed = Number(raw);
        if (Number.isFinite(parsed)) return parsed;
    }
    return 0;
}

function messageDomRowId(node) {
    if (!node || node.dataset.turnChatId == null || node.dataset.turnChatId === '') return null;
    const parsed = Number(node.dataset.turnChatId);
    return Number.isFinite(parsed) ? parsed : null;
}

function messageDomRole(node) {
    if (!node || !node.classList) return '';
    if (node.classList.contains('user')) return 'user';
    if (node.classList.contains('assistant')) return 'assistant';
    if (node.classList.contains('activity')) return 'tool';
    if (node.classList.contains('chat-divider')) return 'divider';
    return '';
}

function messageRoleRank(role) {
    const roleRank = { user: 0, tool: 1, tool_group: 1, workflow: 1, assistant: 2, divider: 3 };
    return roleRank[role] != null ? roleRank[role] : 9;
}

function previousMessageSibling(node) {
    let prev = node ? node.previousElementSibling : null;
    while (prev && !prev.classList.contains('message') && !prev.classList.contains('chat-divider')) {
        prev = prev.previousElementSibling;
    }
    return prev;
}

/** Live path: assistant can finalize before the user bubble — pull the user row above it. */
function repairOrphanAssistantBeforeUser() {
    if (!chatMessages) return;
    const assistants = [...chatMessages.querySelectorAll('.message.assistant')]
        .filter((el) => el.id !== 'streamingAssistantMessage');
    for (const asst of assistants) {
        const prev = previousMessageSibling(asst);
        if (prev && prev.classList.contains('user')) continue;
        let next = asst.nextElementSibling;
        while (next && !next.classList.contains('message')) next = next.nextElementSibling;
        if (!next || !next.classList.contains('user')) continue;

        const asstRow = messageDomRowId(asst);
        const userRow = messageDomRowId(next);
        if (asstRow != null && userRow != null) {
            // Different turns — keep chronological order (e.g. clipboard reply, then a later user message).
            if (asstRow !== userRow) continue;
        } else {
            const asstTs = messageDomTimestampMs(asst);
            const userTs = messageDomTimestampMs(next);
            if (asstTs && userTs && userTs > asstTs) continue;
        }

        chatMessages.insertBefore(next, asst);
    }
}

function compareMessageInsertOrder(message, node) {
    const msgTs = messageTimestampMs(message);
    const nodeTs = messageDomTimestampMs(node);
    if (msgTs !== nodeTs) return msgTs - nodeTs;
    const msgRow = message.chat_row_id != null ? Number(message.chat_row_id) : null;
    const nodeRow = messageDomRowId(node);
    if (msgRow != null && nodeRow != null && msgRow !== nodeRow) return msgRow - nodeRow;
    return messageRoleRank(message.role) - messageRoleRank(messageDomRole(node));
}

function compareMessageOrder(a, b) {
    const rowA = a && a.chat_row_id != null ? Number(a.chat_row_id) : null;
    const rowB = b && b.chat_row_id != null ? Number(b.chat_row_id) : null;
    const turnA = a && a.turn_chat_id != null ? Number(a.turn_chat_id) : rowA;
    const turnB = b && b.turn_chat_id != null ? Number(b.turn_chat_id) : rowB;
    if (turnA != null && turnB != null && turnA !== turnB) return turnA - turnB;
    const tsA = messageTimestampMs(a);
    const tsB = messageTimestampMs(b);
    if (tsA !== tsB) return tsA - tsB;
    if (rowA != null && rowB != null && rowA !== rowB) return rowA - rowB;
    return messageRoleRank(a && a.role) - messageRoleRank(b && b.role);
}

function sortMessagesForDisplay(messages) {
    if (!Array.isArray(messages) || messages.length < 2) return messages || [];
    return [...messages].sort(compareMessageOrder);
}

function isLiveChatMessageNode(node) {
    if (!node) return false;
    const id = node.id || '';
    return id !== 'transcriptionStatus'
        && id !== 'streamingAssistantMessage'
        && id !== 'streamingAssistantActivity'
        && id !== 'typingIndicator';
}

function insertMessageElementInOrder(div, message) {
    if (!chatMessages || !div) return;
    // Voice message_added often has no timestamp. 0 sorts before every real
    // bubble, so the question jumps to the top (off-screen at the bottom).
    const ts = messageTimestampMs(message) || Date.now();
    const ordered = Object.assign({}, message, { timestamp: ts });
    const rowId = ordered.chat_row_id != null ? Number(ordered.chat_row_id) : null;
    div.dataset.messageTs = String(ts);
    if (rowId != null && !Number.isNaN(rowId)) {
        div.dataset.turnChatId = String(rowId);
    }
    const nodes = [...chatMessages.querySelectorAll('.message, .chat-divider')]
        .filter(isLiveChatMessageNode)
        .filter((node) => node !== div);
    for (const node of nodes) {
        if (compareMessageInsertOrder(ordered, node) < 0) {
            chatMessages.insertBefore(div, node);
            finalizeMessageElementMount(div, ordered);
            syncRenderedMessageCountFromDom();
            if (ordered.role === 'user') repairOrphanAssistantBeforeUser();
            return;
        }
    }
    const streamingMsg = document.getElementById('streamingAssistantMessage');
    const streamingActivity = document.getElementById('streamingAssistantActivity');
    const typingInd = document.getElementById('typingIndicator');
    const insertBefore = [streamingActivity, streamingMsg, typingInd]
        .find((node) => node && node !== div);
    if (insertBefore) {
        chatMessages.insertBefore(div, insertBefore);
    } else if (div.parentNode !== chatMessages) {
        chatMessages.appendChild(div);
    }
    finalizeMessageElementMount(div, ordered);
    syncRenderedMessageCountFromDom();
    if (ordered.role === 'user') repairOrphanAssistantBeforeUser();
}

function handleChatEventMessageAdded(msg) {
    if (Number(msg.chat_id) !== Number(currentChatId)) return;
    const role = msg.role || 'user';
    const content = msg.content || '';
    if (msg.chat_row_id != null && findRenderedMessageByIdentity(role, msg.chat_row_id)) {
        if (role === 'user') {
            _acknowledgePersistedLiveUser(currentChatId, content);
            _discardLiveTranscriptionUi();
        }
        return;
    }
    if (role === 'user') {
        if (typeof clearStaleChatSteps === 'function') clearStaleChatSteps();
        // Voice/PTT messages come via WS without sendMessage() — render them.
        // Skip only if sendMessage() already rendered this exact text optimistically.
        const np = _normalizeMsgPlain(content);
        const ts = msg.timestamp || Date.now();
        if (np && hasLiveUserTranscriptionPreview()
            && _normalizeMsgPlain(document.getElementById('transcriptionStatusText')?.textContent) === np) {
            promoteTranscriptionPreviewToUserMessage(content);
        }
        if (reconcileOptimisticUserMessage(msg)) {
            _acknowledgePersistedLiveUser(currentChatId, content);
            _discardLiveTranscriptionUi();
            return;
        }
        if (np && hasOpenUserTurnPlain(np)) {
            _acknowledgePersistedLiveUser(currentChatId, content);
            _discardLiveTranscriptionUi();
            return;
        }
        _lastStreamFinalizedPlain = null;
        _discardLiveTranscriptionUi();
        const div = createMessageElement({ role, content, timestamp: ts });
        insertMessageElementInOrder(div, { role, content, timestamp: ts, chat_row_id: msg.chat_row_id });
        _acknowledgePersistedLiveUser(currentChatId, content);
        repairOrphanAssistantBeforeUser();
        scrollToBottom();
        scheduleRefreshChatHeaderStats();
        return;
    }
    if (role === 'assistant' && streamingChatId === currentChatId) {
        const wrap = document.getElementById('streamingAssistantMessage');
        const textEl = document.getElementById('streamingAssistantText');
        const streamedPlain = _normalizeMsgPlain(textEl ? textEl.textContent : '');
        const incomingPlain = _normalizeMsgPlain(content);
        if (!incomingPlain) return;
        if (wrap && !streamedPlain) {
            wrap.remove();
            streamingChatId = null;
        } else {
            return;
        }
    }
    if (role === 'assistant') {
        const plainA = _normalizeMsgPlain(content);
        if (plainA && hasRenderedMessagePlain('assistant', plainA)) {
            return;
        }
        if (plainA && _lastStreamFinalizedPlain && plainA === _lastStreamFinalizedPlain) {
            return;
        }
        // DB/pipeline may append the full reply after stream_finished finalized a prefix (interrupt/TTS race).
        if (
            plainA && _lastStreamFinalizedPlain
            && plainA.length > _lastStreamFinalizedPlain.length
            && plainA.startsWith(_lastStreamFinalizedPlain)
        ) {
            const nodes = [...chatMessages.querySelectorAll('.message.assistant')].filter(
                el => el.id !== 'streamingAssistantMessage'
            );
            const lastAsst = nodes[nodes.length - 1];
            if (lastAsst) {
                const textEl = lastAsst.querySelector('.message-text');
                if (textEl) {
                    textEl.innerHTML = formatMessage(content);
                    _lastStreamFinalizedPlain = plainA;
                    scrollToBottom();
                    return;
                }
            }
        }
    }
    const div = createMessageElement({ role, content, timestamp: msg.timestamp, chat_row_id: msg.chat_row_id });
    insertMessageElementInOrder(div, { role, content, timestamp: msg.timestamp, chat_row_id: msg.chat_row_id });
    if (role === 'assistant') flushPendingAssistantTools(div, msg.chat_row_id);
    scrollToBottom();
    scheduleRefreshChatHeaderStats({ checkTitle: role === 'assistant' });
}

function findRenderedMessageByIdentity(role, chatRowId) {
    if (!chatMessages || chatRowId == null || chatRowId === '') return null;
    const safeRole = role === 'assistant' ? 'assistant' : role === 'user' ? 'user' : null;
    if (!safeRole) return null;
    return [...chatMessages.querySelectorAll(`.message.${safeRole}[data-turn-chat-id]`)]
        .find(el => String(el.dataset.turnChatId || '') === String(chatRowId)) || null;
}

function hasRenderedMessagePlain(role, plain) {
    if (!plain || !chatMessages) return false;
    return [...chatMessages.querySelectorAll(`.message.${role}`)]
        .filter(el => el.id !== 'transcriptionStatus' && el.id !== 'streamingAssistantMessage')
        .some(el => {
            const textEl = el.querySelector('.message-text');
            return textEl && _normalizeMsgPlain(textEl.textContent) === plain;
        });
}

function findLiveTurnAnchor(chatRowId) {
    if (!chatMessages) return null;
    if (chatRowId != null && chatRowId !== '') {
        const matches = [...chatMessages.querySelectorAll(`[data-turn-chat-id="${chatRowId}"]`)]
            .filter(el => el.id !== 'transcriptionStatus');
        const activity = matches.find(el => el.classList.contains('activity'));
        if (activity) return activity;
        if (matches.length) return matches[0];
        // A specific turn id that is not in the DOM is missing — do not treat
        // the live assistant stream as "this user row already rendered".
        return null;
    }
    return document.getElementById('streamingAssistantActivity')
        || document.getElementById('streamingAssistantMessage')
        || document.getElementById('typingIndicator');
}

function mergeChatUpdatedDuringStream(messages) {
    if (!chatMessages || !Array.isArray(messages)) return;
    let inserted = false;
    messages.forEach(message => {
        if (!message || message.role !== 'user') return;
        const plain = _normalizeMsgPlain(message.content || '');
        if (!plain) return;
        if (message.chat_row_id != null && findLiveTurnAnchor(message.chat_row_id)) return;
        if (hasOpenUserTurnPlain(plain)) return;
        if (_hasRecentOptimisticUserMessage(plain) && hasRenderedUserMessagePlain(plain)) return;
        _discardLiveTranscriptionUi();
        const div = createMessageElement(message);
        insertMessageElementInOrder(div, message);
        inserted = true;
    });
    if (inserted) {
        repairOrphanAssistantBeforeUser();
        syncRenderedMessageCountFromDom();
        scheduleRefreshChatHeaderStats();
    }
}

function repairMissingUserMessageForStream(chatId) {
    if (!chatMessages || chatId !== currentChatId) return;
    fetch(_chatDetailUrl(chatId))
        .then(r => r.json())
        .then(data => {
            if (chatId !== currentChatId) return;
            mergeChatUpdatedDuringStream(data.messages || []);
        })
        .catch(() => {});
}

function handleChatEventStreamStarted(msg) {
    updatePrimaryAgentActivity(msg.chat_id, true);
    _ensureViewingLiveChatForVoice(msg.chat_id);
    if (Number(msg.chat_id) !== Number(currentChatId)) return;
    const preview = document.getElementById('transcriptionStatus');
    // Realtime can create the response before input transcription completes.
    // Never promote the temporary ellipsis at stream start. The final
    // transcription_progress or durable message_added event owns promotion.
    if (preview) _ensureTranscriptionPreviewPlacement();
    streamingChatId = msg.chat_id;
    _streamTextBuffer = '';
    _streamRafPending = false;
    removeTypingIndicator();
    const existingActivity = document.getElementById('streamingAssistantActivity');
    if (existingActivity) existingActivity.remove();
    const existing = document.getElementById('streamingAssistantMessage');
    if (existing) existing.remove();
    const div = ensureStreamingAssistantMessageElement();
    _setLiveAssistantStreaming(msg.chat_id, '');
    _ensureTranscriptionPreviewPlacement();
    repairMissingUserMessageForStream(msg.chat_id);
    scrollToBottom();
}

/** rAF-debounced stream token renderer: bundles rapid token events into one DOM update per frame. */
let _streamTextBuffer = '';
let _streamRafPending = false;

function handleChatEventStreamToken(msg) {
    updatePrimaryAgentActivity(msg.chat_id, true);
    if (Number(msg.chat_id) !== Number(currentChatId)) return;
    if (!msg.token) return;
    // Render synchronously. This used to buffer into requestAnimationFrame, which
    // does not fire while the tab is not painting — so the bubble stayed empty and
    // the whole reply appeared in one lump when it was finalized.
    if (!document.getElementById('streamingAssistantMessage')) {
        removeTypingIndicator();
        streamingChatId = msg.chat_id;
        _setLiveAssistantStreaming(msg.chat_id, '');
        ensureStreamingAssistantMessageElement();
    }
    const el = document.getElementById('streamingAssistantText');
    if (el) {
        el.textContent += msg.token;
        const typingEl = document.getElementById('streamingTypingIndicator');
        if (typingEl) typingEl.style.display = 'none';
    }
    _appendLiveAssistantStreamText(currentChatId, msg.token);
    scrollToBottom();
}

function handleChatEventStreamFinished(msg) {
    updatePrimaryAgentActivity(msg.chat_id, false);
    if (Number(msg.chat_id) !== Number(currentChatId)) return;
    // Flush any buffered stream tokens before finalizing
    _streamTextBuffer = '';
    _streamRafPending = false;
    removeTypingIndicator();
    let wrap = document.getElementById('streamingAssistantMessage');
    const eventText = (msg.response_text != null && msg.response_text !== '') ? msg.response_text : '';
    if (!wrap && eventText) {
        // Not every turn emits chat_stream_started (a dictation turn may finish
        // with no started event at all). No bubble meant the finished event had
        // nothing to finalize into and the reply was silently dropped — the user
        // saw their message and then nothing.
        wrap = ensureStreamingAssistantMessageElement();
    }
    if (wrap) {
        const existingActivityHtml = extractAssistantActivityForPreserve(wrap);
        const textEl = document.getElementById('streamingAssistantText');
        // Prefer response_text from event (clean, tool_call tags stripped) over raw streamed DOM text
        const raw = (msg.response_text != null && msg.response_text !== '') ? msg.response_text : (textEl ? textEl.textContent : '');
        if (!_normalizeMsgPlain(raw)) {
            wrap.remove();
            _lastStreamFinalizedPlain = null;
            _suppressChatUpdatedFetchUntil = 0;
        } else {
        wrap.id = '';
        const finishedAt = Date.now();
        wrap.dataset.messageTs = String(finishedAt);
        const clock = _formatTimestamp(finishedAt);
        const headerTs = clock ? `<span class="message-header-timestamp">${clock}</span>` : '';
        wrap.innerHTML = `
            <div class="message-avatar">${assistantAvatarHtml()}</div>
            <div class="message-content">
                ${headerTs}
                <div class="message-text">${formatMessage(raw)}</div>
                <div class="message-actions">
                    <button class="message-action-btn" onclick="copyMessage(this)">Copy</button>
                    <button class="message-action-btn message-action-play" onclick="playTTS(this)" title="Play with TTS">Play</button>
                </div>
            </div>
        `;
        restoreAssistantEmbeddedActivity(wrap, existingActivityHtml);
        if (msg.chat_row_id != null) wrap.dataset.turnChatId = String(msg.chat_row_id);
        repairOrphanAssistantBeforeUser();
        syncRenderedMessageCountFromDom();
        _lastStreamFinalizedPlain = _normalizeMsgPlain(raw);
        _suppressChatUpdatedFetchUntil = Date.now() + 2500;
        scrollToBottom();
        }
    } else {
        // Streaming element was destroyed (e.g. by polling race) - fetch final state from DB
        const chatId = currentChatId;
        fetch(_chatDetailUrl(chatId)).then(r => r.json()).then(data => {
            if (currentChatId === chatId) {
                const messages = data.messages || [];
                const lastAssistant = messages.filter(m => m.role === 'assistant').pop();
                const lastPlain = lastAssistant ? _normalizeMsgPlain(lastAssistant.content) : '';
                if (!lastPlain || !hasRenderedMessagePlain('assistant', lastPlain)) {
                    renderMessages(messages, false);
                }
                renderTurnState(data.active_turn, data.turns || []);
                syncRenderedMessageCountFromDom();
                _suppressChatUpdatedFetchUntil = Date.now() + 2500;
                updateChatSettingsDisplay({
                    title: data.title || 'New conversation',
                    agent_name: data.agent_name,
                    provider: data.provider || '-',
                    model_name: data.model_name || '-',
                    voice_provider: data.voice_provider,
                    voice_model: data.voice_model, voice_model_display: data.voice_model_display, context_stats: data.context_stats, compact_checkpoint: data.compact_checkpoint
                });
                scrollToBottom();
            }
        }).catch(() => {});
    }
    _clearLiveAssistantStreaming(msg.chat_id);
    // Null streamingChatId AFTER resolving so the poll guard (streamingChatId !== currentChatId)
    // still holds for any in-flight poll tick that fires before the microtask queue drains.
    // Resolve pending WebSocket-based wait (sendToAgentAndPoll / pollUntilAgentResponse)
    // Only fire if this stream_finished is for the currently active stream token (guards against stale events from old chats)
    _resolveAgentStreamWaiter(msg.chat_id);
    streamingChatId = null;
    scheduleRefreshChatHeaderStats({ checkTitle: true });
    // Reset input state in case the message came from voice/PTT (not web sendMessage)
    isStreaming = false;
    const isLoadedView = loadedChatId === currentChatId;
    messageInput.disabled = !isLoadedView || chatActivationInFlight;
    messageInput.placeholder = chatActivationInFlight
        ? 'Loading agent...'
        : (isLoadedView ? 'Send message...' : 'Load this agent to reply...');
    sendButton.disabled = !isLoadedView || chatActivationInFlight || !messageInput.value.trim();
    setViewOnlyChrome(!isLoadedView);
    setSendButtonStreaming(false);
    refreshTurnStateAfterResponse(msg.chat_id);
}

function handleChatEventStreamError(msg) {
    updatePrimaryAgentActivity(msg.chat_id, false);
    if (msg.chat_id != null && Number(msg.chat_id) !== Number(currentChatId)) return;
    _streamTextBuffer = '';
    _streamRafPending = false;
    _lastStreamFinalizedPlain = null;
    removeTypingIndicator();
    const existingActivity = document.getElementById('streamingAssistantActivity');
    if (existingActivity) existingActivity.remove();
    // Remove any in-progress streaming bubble
    const wrap = document.getElementById('streamingAssistantMessage');
    if (wrap) wrap.remove();
    // Show the error as an assistant message in the chat
    const errorText = msg.error || 'An error occurred while generating a response.';
    // Clean up verbose API error details — show just the key message
    let displayError = errorText;
    if (errorText.includes('exceeded your current quota')) {
        displayError = '⚠️ API quota exceeded. Check your plan and billing, or switch to a different model.';
    } else if (errorText.includes('Rate Limit')) {
        displayError = '⚠️ Rate limit hit. Please wait a moment and try again.';
    } else if (errorText.includes('401') || errorText.includes('authentication')) {
        displayError = '⚠️ Authentication failed. Check your API key in Settings → API Keys.';
    } else if (errorText.length > 200) {
        // Truncate very long error messages
        displayError = '⚠️ ' + errorText.substring(0, 200) + '…';
    } else {
        displayError = '⚠️ ' + errorText;
    }
    if (chatMessages) {
        const errorEl = document.createElement('div');
        errorEl.className = 'message assistant';
        errorEl.innerHTML = `
            <div class="message-avatar">${assistantAvatarHtml()}</div>
            <div class="message-content">
                <div class="message-text" style="color:#f87171">${escapeHtml(displayError)}</div>
            </div>
        `;
        chatMessages.appendChild(errorEl);
        scrollToBottom();
    }
    _resolveAgentStreamWaiter(msg.chat_id != null ? msg.chat_id : currentChatId);
    _clearLiveChatState(msg.chat_id != null ? msg.chat_id : currentChatId);
    streamingChatId = null;
}

function isProactivePlannerToolEvent(msg) {
    const haystack = [
        msg && msg.title,
        msg && msg.tool_name,
        msg && msg.routing_path
    ].filter(Boolean).join(' ').toLowerCase();
    return /\b(day|daily|week|month)\s+planner\b/.test(haystack)
        || haystack.includes('planner_orchestration')
        || haystack.includes('proactive_orchestrator');
}

function isHiddenLiveToolEvent(msg) {
    if (!msg) return true;
    if (msg.tool_name === 'chat_settings') return true;
    if (msg.chat_suppressed === true) return true;
    if (msg.chat_visible === false) return true;
    return isProactivePlannerToolEvent(msg);
}

function handleChatEventToolExecuted(msg) {
    if (Number(msg.chat_id) !== Number(currentChatId)) return;
    if (!chatMessages) return;
    if (isHiddenLiveToolEvent(msg)) return;
    if (hasRenderedToolEvent(msg)) return;
    const toolMessage = {
        role: 'tool',
        timestamp: msg.timestamp || Date.now(),
        content: msg.result_summary || '',
        turn_chat_id: msg.turn_chat_id,
        tool_event_id: msg.id != null ? String(msg.id) : null,
        tool_event: {
            tool_name: msg.tool_name || 'tool',
            title: msg.title || `Executed ${msg.tool_name || 'tool'}`,
            status: msg.status || 'completed',
            result_summary: msg.result_summary || '',
            result_detail: msg.result_detail || '',
            routing_path: msg.routing_path || '',
            user_text: msg.user_text || '',
            compact: Boolean(msg.chat_compact),
            activity_style: msg.activity_style || 'active'
        }
    };
    appendToolToAssistantTurn(toolMessage);
    syncRenderedMessageCountFromDom();
    scrollToBottom();
}

function pendingAssistantToolKey(turnChatId) {
    if (turnChatId != null && turnChatId !== '') return String(turnChatId);
    return '__active_assistant_turn__';
}

function findAssistantMessageForTurn(turnChatId) {
    if (!chatMessages || turnChatId == null || turnChatId === '') return null;
    const matches = [...chatMessages.querySelectorAll(`[data-turn-chat-id="${String(turnChatId)}"]`)];
    return matches.reverse().find(el => el.classList.contains('assistant')) || null;
}

function queuePendingAssistantTool(message) {
    const key = pendingAssistantToolKey(message && message.turn_chat_id);
    const existing = _pendingAssistantToolMessages.get(key) || [];
    existing.push(message);
    _pendingAssistantToolMessages.set(key, existing);
}

function flushPendingAssistantTools(target, turnChatId) {
    if (!target) return;
    const keys = [pendingAssistantToolKey(turnChatId)];
    if (turnChatId != null && turnChatId !== '') keys.push(pendingAssistantToolKey(null));
    keys.forEach(key => {
        const tools = _pendingAssistantToolMessages.get(key);
        if (tools && tools.length) {
            appendAssistantActivity(target, tools);
            _pendingAssistantToolMessages.delete(key);
        }
    });
}

function toolEventName(message) {
    return String((message && message.tool_event && message.tool_event.tool_name) || '').trim();
}

function isStandaloneSystemActivity(message) {
    const name = toolEventName(message);
    return name === 'read_aloud' || name === 'context_note';
}

function shouldEmbedToolInAssistantTurn(toolMessage) {
    return !isStandaloneSystemActivity(toolMessage);
}

function appendStandaloneToolActivity(message) {
    if (!chatMessages) return null;
    const group = appendStandaloneToolToActivityGroup(message);
    if (group && !group.isConnected) {
        // Dictation/read-aloud events are live, even when history's clock is ahead.
        group.dataset.messageTs = String(messageTimestampMs(message) || Date.now());
        chatMessages.appendChild(group);
        syncRenderedMessageCountFromDom();
        scrollToBottom();
    }
    return group;
}

function findAppendableStandaloneActivityGroup() {
    if (!chatMessages) return null;
    const last = chatMessages.lastElementChild;
    if (!last || !last.classList.contains('message') || !last.classList.contains('activity')) return null;
    if (last.classList.contains('assistant-turn-activity')) return null;
    if (!last.classList.contains('tool-execution-group')) return null;
    if (last.querySelectorAll('.activity-step').length >= MAX_ACTIVITY_STEPS_PER_GROUP) return null;
    return last;
}

function appendStandaloneToolToActivityGroup(message) {
    let group = isStandaloneSystemActivity(message) ? null : findAppendableStandaloneActivityGroup();
    if (!group) {
        group = createToolExecutionGroupElement({
            role: 'tool_group',
            timestamp: message.timestamp,
            turn_chat_id: null,
            tools: []
        });
    }
    const list = group.querySelector('.activity-steps');
    if (list) list.insertAdjacentHTML('beforeend', toolExecutionItemHtml(message));
    group.querySelectorAll('.activity-step').forEach(syncActivityMessageAlignment);
    return group;
}

function appendToolToAssistantTurn(message) {
    if (isStandaloneSystemActivity(message)) {
        return appendStandaloneToolActivity(message);
    }
    const turnChatId = message && message.turn_chat_id != null ? String(message.turn_chat_id) : null;
    const streamingMsg = document.getElementById('streamingAssistantMessage');
    const target = findAssistantMessageForTurn(turnChatId) || streamingMsg;
    if (!target) {
        queuePendingAssistantTool(message);
        return null;
    }
    appendAssistantActivity(target, [message]);
    return target;
}

function activityGroupMatchesTurn(group, turnChatId) {
    if (!group) return false;
    const groupTurn = group.dataset.turnChatId;
    if (turnChatId == null || turnChatId === '') return groupTurn == null || groupTurn === '';
    return groupTurn === String(turnChatId);
}

function appendToolToActivityGroup(message) {
    const turnChatId = message.turn_chat_id != null ? String(message.turn_chat_id) : null;
    const anchor = getLateToolInsertAnchor();
    let group = null;
    if (anchor && anchor.previousElementSibling && anchor.previousElementSibling.classList.contains('tool-execution-group')) {
        const candidate = anchor.previousElementSibling;
        if (activityGroupMatchesTurn(candidate, turnChatId)) group = candidate;
    }
    if (!group) {
        const last = chatMessages ? chatMessages.lastElementChild : null;
        if (last && last.classList.contains('tool-execution-group') && activityGroupMatchesTurn(last, turnChatId)) {
            group = last;
        }
    }
    if (!group) {
        group = createToolExecutionGroupElement({
            role: 'tool_group',
            timestamp: message.timestamp,
            turn_chat_id: message.turn_chat_id,
            tools: []
        });
    }
    const list = group.querySelector('.activity-steps');
    if (list) list.insertAdjacentHTML('beforeend', toolExecutionItemHtml(message));
    group.querySelectorAll('.activity-step').forEach(syncActivityMessageAlignment);
    return group;
}

function handleChatEventWorkflow(msg) {
    if (Number(msg.chat_id) !== Number(currentChatId)) return;
    const workflowEvent = {
        run_id: msg.run_id,
        workflow_id: msg.workflow_id,
        workflow_name: msg.workflow_name || 'Workflow',
        type: msg.type || 'event',
        status: msg.status || 'running',
        summary: msg.summary || '',
        phase: msg.phase || '',
        step_id: msg.step_id,
        step_name: msg.step_name || '',
        id: msg.id || null,
        agent_activity: msg.agent_activity || {},
        chat_suppressed: msg.chat_suppressed,
        chat_visible: msg.chat_visible
    };
    if (isHiddenWorkflowEvent(workflowEvent)) return;
    if (hasRenderedWorkflowEvent(workflowEvent)) return;
    const block = createWorkflowEventElement({
        role: 'workflow',
        timestamp: msg.timestamp || Date.now(),
        content: msg.summary || '',
        workflow_event: workflowEvent
    });
    const streamingMsg = document.getElementById('streamingAssistantMessage');
    const streamingActivity = document.getElementById('streamingAssistantActivity');
    const typingInd = document.getElementById('typingIndicator');
    const insertBefore = streamingActivity || streamingMsg || typingInd;
    if (insertBefore) {
        chatMessages.insertBefore(block, insertBefore);
    } else {
        chatMessages.appendChild(block);
    }
    syncRenderedMessageCountFromDom();
    scrollToBottom();
}

function showTranscriptionStatus(text, done, clearLivePreview, discardLivePreview) {
    if (!chatMessages) return;
    const t = text != null ? String(text) : '';
    const trimmed = t.trim();

    function removeStatusBar() {
        _stopSttPreviewClock();
        if (transcriptionStatusTimer) {
            clearTimeout(transcriptionStatusTimer);
            transcriptionStatusTimer = null;
        }
        const el = document.getElementById('transcriptionStatus');
        if (el) el.remove();
    }

    // Dictation finished — drop any live preview without committing a user message.
    if (discardLivePreview) {
        _clearLiveChatState(currentChatId);
        _discardLiveTranscriptionUi();
        return;
    }

    // Committed user message — real bubble arrives via message_added
    if (clearLivePreview) {
        promoteTranscriptionPreviewToUserMessage();
        _discardLiveTranscriptionUi();
        return;
    }
    // Backend sent done + empty (defensive)
    if (done && !trimmed) {
        _clearLiveChatState(currentChatId);
        _discardLiveTranscriptionUi();
        return;
    }
    // File / tool transcription finished — short assistant notice, then hide
    if (done && trimmed && canPromoteVoiceTranscriptInChat() && hasLiveUserTranscriptionPreview()) {
        promoteTranscriptionPreviewToUserMessage(trimmed);
        _discardLiveTranscriptionUi();
        return;
    }
    if (done && trimmed && _latestRenderedUserMessagePlain() === _normalizeMsgPlain(trimmed)) {
        _acknowledgePersistedLiveUser(currentChatId, trimmed);
        _discardLiveTranscriptionUi();
        return;
    }
    if (done && trimmed) {
        _clearLiveChatState(currentChatId);
        let wrap = document.getElementById('transcriptionStatus');
        if (!wrap) {
            wrap = document.createElement('div');
            wrap.className = 'message assistant';
            wrap.id = 'transcriptionStatus';
            wrap.innerHTML = `
                <div class="message-avatar">${assistantAvatarHtml()}</div>
                <div class="message-content">
                    <div class="message-text" id="transcriptionStatusText"></div>
                </div>
            `;
            chatMessages.appendChild(wrap);
        } else {
            wrap.className = 'message assistant';
            const av = wrap.querySelector('.message-avatar');
            if (av) av.innerHTML = assistantAvatarHtml();
            wrap.querySelectorAll('.message-meta, .stt-preview-label').forEach(el => el.remove());
        }
        const textEl = document.getElementById('transcriptionStatusText');
        if (textEl) textEl.textContent = trimmed;
        scrollToBottom();
        if (transcriptionStatusTimer) {
            clearTimeout(transcriptionStatusTimer);
            transcriptionStatusTimer = null;
        }
        transcriptionStatusTimer = setTimeout(removeStatusBar, 5000);
        return;
    }

    // Live speech-to-text (updates while you talk)
    if (trimmed && hasOpenUserTurnPlain(_normalizeMsgPlain(trimmed))) {
        _acknowledgePersistedLiveUser(currentChatId, trimmed);
        _discardLiveTranscriptionUi();
        return;
    }
    let wrap = document.getElementById('transcriptionStatus');
    if (!wrap) {
        wrap = document.createElement('div');
        wrap.className = 'message user';
        wrap.id = 'transcriptionStatus';
        wrap.innerHTML = `
            <div class="message-avatar">${AVATAR_SVG_USER}</div>
            <div class="message-content">
                <span class="message-header-timestamp stt-preview-label" aria-live="polite"></span>
                <div class="message-text" id="transcriptionStatusText" aria-live="polite"></div>
                <div class="message-actions">
                    <button type="button" class="message-action-btn" onclick="copyMessage(this)">Copy</button>
                </div>
            </div>
        `;
        const streamAnchor = document.getElementById('streamingAssistantMessage');
        if (streamAnchor && chatMessages.contains(streamAnchor)) {
            chatMessages.insertBefore(wrap, streamAnchor);
        } else {
            chatMessages.appendChild(wrap);
        }
    } else {
        wrap.className = 'message user';
        const av = wrap.querySelector('.message-avatar');
        if (av) av.innerHTML = AVATAR_SVG_USER;
        if (!wrap.querySelector('.stt-preview-label')) {
            const mc = wrap.querySelector('.message-content');
            if (mc) {
                const meta = document.createElement('span');
                meta.className = 'message-header-timestamp stt-preview-label';
                meta.setAttribute('aria-live', 'polite');
                const first = mc.firstChild;
                if (first) mc.insertBefore(meta, first);
                else mc.appendChild(meta);
            }
        }
        if (!wrap.querySelector('.message-actions')) {
            const mc = wrap.querySelector('.message-content');
            if (mc) {
                const actions = document.createElement('div');
                actions.className = 'message-actions';
                actions.innerHTML = '<button type="button" class="message-action-btn" onclick="copyMessage(this)">Copy</button>';
                mc.appendChild(actions);
            }
        }
    }
    const textEl = document.getElementById('transcriptionStatusText');
    if (textEl) textEl.textContent = trimmed || '…';
    if (trimmed) _setLivePreviewState(trimmed);
    _ensureSttPreviewClockRunning();
    _ensureTranscriptionPreviewPlacement();
    scrollToBottom();
}

function queueTranscriptionStatusUpdate(text, done, clearLivePreview, discardLivePreview) {
    if (done || clearLivePreview || discardLivePreview) {
        queuedTranscriptionStatusUpdate = null;
        transcriptionStatusFlushScheduled = false;
        showTranscriptionStatus(text, done, clearLivePreview, discardLivePreview);
        return;
    }
    queuedTranscriptionStatusUpdate = { text, done, clearLivePreview, discardLivePreview };
    if (transcriptionStatusFlushScheduled) return;
    transcriptionStatusFlushScheduled = true;
    if (typeof requestAnimationFrame === 'function') {
        requestAnimationFrame(flushQueuedTranscriptionStatusUpdate);
    } else {
        setTimeout(flushQueuedTranscriptionStatusUpdate, 16);
    }
    setTimeout(flushQueuedTranscriptionStatusUpdate, 80);
}

function flushQueuedTranscriptionStatusUpdate() {
    if (!transcriptionStatusFlushScheduled && !queuedTranscriptionStatusUpdate) return;
    const update = queuedTranscriptionStatusUpdate;
    queuedTranscriptionStatusUpdate = null;
    transcriptionStatusFlushScheduled = false;
    if (!update) return;
    showTranscriptionStatus(
        update.text,
        update.done,
        update.clearLivePreview,
        update.discardLivePreview
    );
}
