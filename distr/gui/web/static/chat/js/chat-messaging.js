// Send Message (goes to loaded chat only - matches native chat.py add_to_chat_thread)
// Guard: prevent double submission (e.g. Enter + click or double-tap)
async function sendMessage() {
    const message = messageInput.value.trim();
    if (!message) return;
    if (turnHasActiveWork(currentActiveTurn)) {
        const turnId = Number(currentActiveTurn.turn_id);
        messageInput.value = '';
        messageInput.style.height = 'auto';
        handleInputChange();
        sendButton.disabled = true;
        try {
            const response = await fetch(`${API_BASE}/agent-conversations/${Number(currentChatId)}/turns/${turnId}/steer`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ message })
            });
            const data = await response.json().catch(() => ({}));
            if (!response.ok) throw new Error(data.detail || 'Could not steer the active work');
            if (data.event) handleChatTurnEvent({ type: 'turn_event', event: 'turn_event', ...data.event });
        } catch (error) {
            messageInput.value = message;
            addErrorMessage(error.message || 'Could not steer the active work.');
        } finally {
            updateTurnComposerState();
        }
        return;
    }
    if (isStreaming) return;
    if (typeof clearStaleChatSteps === 'function') clearStaleChatSteps();
    isStreaming = true;
    sendButton.disabled = true;
    if (!loadedChatId || loadedChatId !== currentChatId) {
        if (currentChatId) {
            isStreaming = false;
            sendButton.disabled = true;
            setViewOnlyChrome(true);
            alert('Please load the agent to reply.');
            return;
        }
        let provider;
        let modelName;
        let voiceProvider;
        let voiceModel;
        const ep = document.getElementById('emptyStateLlmProvider');
        if (ep) {
            provider = document.getElementById('emptyStateLlmProvider')?.value?.trim();
            modelName = document.getElementById('emptyStateLlmModel')?.value?.trim();
            voiceProvider = document.getElementById('emptyStateVoiceProvider')?.value?.trim();
            voiceModel = document.getElementById('emptyStateVoiceModel')?.value?.trim();
        } else {
            const defaults = await fetchDefaultsForNewChat();
            provider = defaults.provider;
            modelName = defaults.model_name;
            voiceProvider = defaults.voice_provider;
            voiceModel = defaults.voice_model;
        }
        if (!provider || !modelName) {
            isStreaming = false;
            sendButton.disabled = !messageInput.value.trim();
            alert('Please select an LLM provider and model in Configure agent, or set defaults in Settings > LLMs.');
            return;
        }
        if (!voiceProvider || !voiceModel) {
            isStreaming = false;
            sendButton.disabled = !messageInput.value.trim();
            alert('Please select a voice provider and voice in Configure agent, or set defaults in Settings > General.');
            return;
        }
        const background = document.getElementById('emptyStateOracleBackground');
        showEmptyStateAgentLoading();
        const savedPlaceholder = messageInput.placeholder;
        messageInput.placeholder = 'Starting conversation...';
        messageInput.disabled = true;
        streamAbortController = new AbortController();
        setSendButtonStreaming(true);
        let newChatId = null;
        try {
            const response = await fetch(`${API_BASE}/agent-conversations`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    title: null,
                    skin_name: _emptyStateSkinSelection,
                    ...(_emptyStateSkinSelection === 'oracle' && !background.disabled
                        ? { oracle_background: background.value || null } : {}),
                    provider,
                    model_name: modelName,
                    voice_provider: voiceProvider,
                    voice_model: voiceModel,
                    starting_question: message,
                    speak: Boolean(ttsEnabled)
                })
            });
            const data = await response.json();
            if (!response.ok) {
                hideEmptyStateAgentLoading();
                messageInput.disabled = false;
                messageInput.placeholder = savedPlaceholder;
                isStreaming = false;
                streamAbortController = null;
                sendButton.disabled = !messageInput.value.trim();
                setSendButtonStreaming(false);
                alert('Could not start conversation: ' + (data.detail || response.statusText || 'Please try again.'));
                return;
            }
            persistGlobalVoiceToSettings(voiceProvider, voiceModel);
            newChatId = data.id;
            loadedChatId = data.id;
            currentChatId = data.id;
            if (typeof applySelectedSkin === 'function') applySelectedSkin();
            updateActiveChat();
            syncKanbanSourceChatContext();
            // Clear input immediately so user sees it sent
            messageInput.value = '';
            messageInput.style.height = 'auto';
            showChatView(true);
            // Add user message to UI while waiting for agent
            const userMsg = createMessageElement({ role: 'user', content: message });
            chatMessages.appendChild(userMsg);
            _addOptimisticUserMessage(message.substring(0, 100));
            _lastStreamFinalizedPlain = null;
            const typing = createTypingIndicator();
            chatMessages.appendChild(typing);
            scrollToBottom();
            // Ensure WebSocket is connected for new chat (force=true bypasses isStreaming)
            startChatWebSocket(true);
            // Wait for agent response (WebSocket stream_finished or polling fallback)
            await pollUntilAgentResponse(streamAbortController.signal);
            hideEmptyStateAgentLoading();
            await loadChats();
            if (!ttsEnabled) {
                fetch(`${API_BASE}/agent-conversations/restore-speaker`, { method: 'POST' }).catch(() => {});
            }
            return;
        } catch (error) {
            hideEmptyStateAgentLoading();
            messageInput.disabled = false;
            messageInput.placeholder = savedPlaceholder;
            if (error.name !== 'AbortError') {
                alert(error.message || 'Failed to send message. Please try again.');
            }
            if (newChatId != null) {
                try {
                    await loadChats();
                    await loadChat(newChatId);
                    messageInput.value = '';
                    messageInput.style.height = 'auto';
                } catch (_) {}
            }
            return;
        } finally {
            messageInput.disabled = false;
            messageInput.placeholder = savedPlaceholder;
            isStreaming = false;
            streamAbortController = null;
            sendButton.disabled = !messageInput.value.trim();
            setSendButtonStreaming(false);
        }
    }
    // Ensure WebSocket is connected and subscribed BEFORE sending (bypass isStreaming guard)
    startChatWebSocket(true);
    // Clear input immediately on send (Enter or button) so user sees it cleared
    messageInput.value = '';
    messageInput.style.height = 'auto';
    handleInputChange();
    chatMessages.appendChild(createMessageElement({ role: 'user', content: message }));
    _addOptimisticUserMessage(message.substring(0, 100));
    _lastStreamFinalizedPlain = null;
    chatMessages.appendChild(createTypingIndicator());
    scrollToBottom();
    scheduleRefreshChatHeaderStats();
    setSendButtonStreaming(true);
    streamAbortController = new AbortController();
    try {
        await sendToAgentAndPoll(message, streamAbortController.signal);
    } catch (error) {
        removeTypingIndicator();
        if (error.name !== 'AbortError') {
            addErrorMessage(error.message || 'Failed to send message. Please try again.');
        }
    } finally {
        isStreaming = false;
        streamAbortController = null;
        sendButton.disabled = !messageInput.value.trim();
        setSendButtonStreaming(false);
    }
}

// Try to send to agent; on failure (agent not ready) retry with capped backoff until success or max attempts.
async function sendToAgentWhenReady(message, abortSignal) {
    // Capture chat ID once — loadedChatId may change if user switches chats during retry delays
    const targetChatId = loadedChatId;
    // One logical submission keeps one identity through transport retries.  If
    // the server accepted a request but the response was lost, WorkIntake can
    // now reuse the original ticket instead of creating another one.
    const requestNonce = (globalThis.crypto && typeof globalThis.crypto.randomUUID === 'function')
        ? globalThis.crypto.randomUUID()
        : `${Date.now()}-${Math.random().toString(16).slice(2)}`;
    const intakeSourceMessageId = `web:${targetChatId}:${requestNonce}`;
    // New chat from modal: POST /agent-conversations already emitted web_create_chat_emits_requested, which runs
    // current_chat_changed(initial_message) on the agent. Do NOT call load-in-agent here — that
    // path sends interrupt_tts first and cancels the in-flight LLM/TTS for the starting question.
    if (loadedChatSkippedLoadInAgent && targetChatId) {
        loadedChatSkippedLoadInAgent = false;
        agentCurrentChatId = targetChatId;
        updateActiveChat();
    }

    const maxAttempts = 20;
    const baseDelayMs = 800;
    const maxDelayMs = 3000;
    for (let attempt = 1; attempt <= maxAttempts; attempt++) {
        if (abortSignal && abortSignal.aborted) throw new DOMException('Aborted', 'AbortError');
        const body = {
            message,
            chat_id: targetChatId,
            speak: Boolean(ttsEnabled),
            intake_source_message_id: intakeSourceMessageId
        };
        const pendingImagePath = window.DecisionsChatImages?.pendingPath?.();
        if (pendingImagePath) body.image_path = pendingImagePath;
        if (currentChatSettings?.provider && currentChatSettings?.model_name) {
            body.provider = currentChatSettings.provider;
            body.model_name = currentChatSettings.model_name;
        }
        if (currentChatSettings?.voice_provider || currentChatSettings?.voice_model) {
            body.voice_provider = currentChatSettings.voice_provider || null;
            body.voice_model = currentChatSettings.voice_model || null;
        }
        const res = await fetch(`${API_BASE}/agent-conversations/${targetChatId}/send-to-agent`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body)
        });
        if (res.ok) { window.DecisionsChatImages?.clear?.(); return; }
        const errBody = await res.text();
        const isRetryable = res.status >= 500 || /unavailable|connection|ECONNREFUSED|not available/i.test(errBody);
        if (!isRetryable || attempt === maxAttempts) {
            let errMsg = 'Failed to send to agent';
            try {
                const j = JSON.parse(errBody);
                if (j.detail) errMsg = typeof j.detail === 'string' ? j.detail : (j.detail[0]?.msg || errMsg);
            } catch (_) {
                if (errBody) errMsg = errBody.slice(0, 200);
            }
            if (attempt === maxAttempts && isRetryable) errMsg = 'Agent did not become ready in time. Please try again.';
            throw new Error(errMsg);
        }
        // Show attempt count in placeholder so user knows it's retrying, not hung
        if (messageInput) messageInput.placeholder = `Waiting for agent… (${attempt}/${maxAttempts})`;
        const delayMs = Math.min(baseDelayMs * attempt, maxDelayMs);
        await new Promise(r => setTimeout(r, delayMs));
    }
}

// Wait for agent response: WebSocket stream_finished OR polling. Always polls in parallel.
async function pollUntilAgentResponse(abortSignal) {
    if (!loadedChatId) throw new Error('No agent loaded');
    const myToken = _streamToken;
    const myChatId = loadedChatId;
    // Use client-side count instead of fetching the entire chat just to snapshot initialCount.
    // This removes a ~100-200ms HTTP roundtrip + full JSON serialization before we even poll.
    const adjustedInitialCount = _renderedMessageCount + 1; // +1 for the user message just appended
    // Poll at a slower rate since WebSocket is our primary delivery path.
    // Polling is purely a fallback for when WebSocket events are lost.
    const pollMs = 3000;   // was 600ms — WebSocket handles real-time; poll is just insurance
    const timeoutMs = 120000;

    let pollDone = false;
    let pollInterval = null;
    let pollTimeout = null;

    const done = () => {
        if (pollDone) return;
        pollDone = true;
        if (pollInterval) { clearInterval(pollInterval); pollInterval = null; }
        if (pollTimeout) { clearTimeout(pollTimeout); pollTimeout = null; }
        _clearAgentStreamWaiter(myChatId, resolveStream);
        removeTypingIndicator();
        if (streamingChatId === myChatId) streamingChatId = null;
    };

    let resolveStream;
    return new Promise((resolve, reject) => {
        const finish = () => { done(); resolve(); };
        resolveStream = finish;
        _setAgentStreamWaiter(myChatId, myToken, finish);

        pollInterval = setInterval(async () => {
            if (pollDone || (abortSignal && abortSignal.aborted)) return;
            // Self-cancel if chat has changed
            if (_streamToken !== myToken) { done(); reject(new DOMException('Aborted', 'AbortError')); return; }
            const r = await fetch(_chatDetailUrl(myChatId)).catch(() => null);
            if (!r || !r.ok) return;
            const data = await r.json();
            if (currentChatId === myChatId) renderTurnState(data.active_turn, data.turns || []);
            const messages = (data.messages || []);
            const effectiveCount = Number(data.total_messages ?? messages.length);
            const has_new = effectiveCount > adjustedInitialCount || messages.length > adjustedInitialCount;
            const last_is_assistant = messages.length && messages[messages.length - 1].role === 'assistant';
            if (has_new && last_is_assistant) {
                // WebSocket stream_finished may have finalized the assistant row already; don't append again.
                const domN = countPersistedDomMessages();
                const lastPlain = _normalizeMsgPlain(messages[messages.length - 1].content || '');
                const assistantRendered = !lastPlain || hasRenderedMessagePlain('assistant', lastPlain);
                if (domN >= messages.length && assistantRendered) {
                    finish();
                    if (currentChatId === myChatId) {
                        syncRenderedMessageCountFromDom();
                        updateChatSettingsDisplay({ title: data.title || 'New conversation',
            agent_name: data.agent_name, provider: data.provider || '-', model_name: data.model_name || '-', voice_provider: data.voice_provider, voice_model: data.voice_model, voice_model_display: data.voice_model_display, context_stats: data.context_stats, compact_checkpoint: data.compact_checkpoint });
                        scrollToBottom();
                    }
                    return;
                }
                finish();
                if (currentChatId === myChatId) {
                    if (!assistantRendered) {
                        renderMessages(messages, false);
                    } else {
                        syncRenderedMessageCountFromDom();
                    }
                    updateChatSettingsDisplay({ title: data.title || 'New conversation',
            agent_name: data.agent_name, provider: data.provider || '-', model_name: data.model_name || '-', voice_provider: data.voice_provider, voice_model: data.voice_model, voice_model_display: data.voice_model_display, context_stats: data.context_stats, compact_checkpoint: data.compact_checkpoint });
                    scrollToBottom();
                }
            } else if (has_new && streamingChatId !== myChatId && currentChatId === myChatId) {
                renderMessages(messages, false);
                updateChatSettingsDisplay({ title: data.title || 'New conversation',
            agent_name: data.agent_name, provider: data.provider || '-', model_name: data.model_name || '-', voice_provider: data.voice_provider, voice_model: data.voice_model, voice_model_display: data.voice_model_display, context_stats: data.context_stats, compact_checkpoint: data.compact_checkpoint });
                scrollToBottom();
            }
        }, pollMs);

        pollTimeout = setTimeout(async () => {
            if (pollDone) return;
            finish();
            if (currentChatId !== myChatId) return;
            const r = await fetch(_chatDetailUrl(myChatId)).catch(() => null);
            if (r && r.ok) {
                const d = await r.json();
                renderTurnState(d.active_turn, d.turns || []);
                const msgs = (d.messages || []);
                const lastAssistant = msgs.filter(m => m.role === 'assistant').pop();
                const lastPlain = lastAssistant ? _normalizeMsgPlain(lastAssistant.content) : '';
                if (lastPlain && !hasRenderedMessagePlain('assistant', lastPlain)) {
                    renderMessages(msgs, false);
                    updateChatSettingsDisplay({ title: d.title || 'New conversation', provider: d.provider || '-', model_name: d.model_name || '-', voice_provider: d.voice_provider, voice_model: d.voice_model, voice_model_display: d.voice_model_display, context_stats: d.context_stats, compact_checkpoint: d.compact_checkpoint });
                    scrollToBottom();
                }
            }
        }, timeoutMs);

        if (abortSignal) {
            abortSignal.addEventListener('abort', () => { done(); reject(new DOMException('Aborted', 'AbortError')); });
        }
    });
}

// Send message to the agent (same path as voice). Waits for agent to accept, then waits for
// WebSocket stream_finished event OR polling finds the message. Always polls in parallel so
// the message appears even when WebSocket events never arrive.
async function sendToAgentAndPoll(message, abortSignal) {
    const myToken = _streamToken;
    const myChatId = loadedChatId;
    // Use client-side rendered count instead of fetching the entire chat via HTTP.
    // This removes a full HTTP roundtrip + JSON serialization + DB query before every send.
    const initialCount = _renderedMessageCount;
    // Account for the user message + typing indicator we just appended
    const adjustedInitialCount = initialCount + 1; // +1 for the user message just appended
    await sendToAgentWhenReady(message, abortSignal);
    if (_streamToken !== myToken) throw new DOMException('Aborted', 'AbortError');
    // Poll at a slower rate since WebSocket is our primary delivery path.
    // Polling is purely a fallback for when WebSocket events are lost.
    const pollMs = 3000;  // was 600ms — WebSocket handles real-time; poll is just insurance
    const timeoutMs = 120000;

    let pollDone = false;
    let pollInterval = null;
    let pollTimeout = null;

    const done = () => {
        if (pollDone) return;
        pollDone = true;
        if (pollInterval) { clearInterval(pollInterval); pollInterval = null; }
        if (pollTimeout) { clearTimeout(pollTimeout); pollTimeout = null; }
        _clearAgentStreamWaiter(myChatId, resolveStream);
        removeTypingIndicator();
        if (streamingChatId === myChatId) streamingChatId = null;
    };

    let resolveStream;
    return new Promise((resolve, reject) => {
        const finish = () => { done(); resolve(); };
        resolveStream = finish;
        _setAgentStreamWaiter(myChatId, myToken, finish);

        pollInterval = setInterval(async () => {
            if (pollDone || (abortSignal && abortSignal.aborted)) return;
            if (_streamToken !== myToken) { done(); reject(new DOMException('Aborted', 'AbortError')); return; }
            const r = await fetch(_chatDetailUrl(myChatId)).catch(() => null);
            if (!r || !r.ok) return;
            const data = await r.json();
            if (currentChatId === myChatId) renderTurnState(data.active_turn, data.turns || []);
            const messages = (data.messages || []);
            const effectiveCount = Number(data.total_messages ?? messages.length);
            const has_new = effectiveCount > adjustedInitialCount || messages.length > adjustedInitialCount;
            const last_is_assistant = messages.length && messages[messages.length - 1].role === 'assistant';
            if (has_new && last_is_assistant) {
                const domN = countPersistedDomMessages();
                const lastPlain = _normalizeMsgPlain(messages[messages.length - 1].content || '');
                const assistantRendered = !lastPlain || hasRenderedMessagePlain('assistant', lastPlain);
                if (domN >= messages.length && assistantRendered) {
                    finish();
                    if (currentChatId === myChatId) {
                        syncRenderedMessageCountFromDom();
                        updateChatSettingsDisplay({ title: data.title || 'New conversation',
            agent_name: data.agent_name, provider: data.provider || '-', model_name: data.model_name || '-', voice_provider: data.voice_provider, voice_model: data.voice_model, voice_model_display: data.voice_model_display, context_stats: data.context_stats, compact_checkpoint: data.compact_checkpoint });
                        scrollToBottom();
                    }
                    return;
                }
                finish();
                if (currentChatId === myChatId) {
                    if (!assistantRendered) {
                        renderMessages(messages, false);
                    } else {
                        syncRenderedMessageCountFromDom();
                    }
                    updateChatSettingsDisplay({ title: data.title || 'New conversation',
            agent_name: data.agent_name, provider: data.provider || '-', model_name: data.model_name || '-', voice_provider: data.voice_provider, voice_model: data.voice_model, voice_model_display: data.voice_model_display, context_stats: data.context_stats, compact_checkpoint: data.compact_checkpoint });
                    scrollToBottom();
                }
            } else if (has_new && streamingChatId !== myChatId && currentChatId === myChatId) {
                renderMessages(messages, false);
                updateChatSettingsDisplay({ title: data.title || 'New conversation',
            agent_name: data.agent_name, provider: data.provider || '-', model_name: data.model_name || '-', voice_provider: data.voice_provider, voice_model: data.voice_model, voice_model_display: data.voice_model_display, context_stats: data.context_stats, compact_checkpoint: data.compact_checkpoint });
                scrollToBottom();
            }
        }, pollMs);

        pollTimeout = setTimeout(async () => {
            if (pollDone) return;
            finish();
            if (currentChatId !== myChatId) return;
            const r = await fetch(_chatDetailUrl(myChatId)).catch(() => null);
            if (r && r.ok) {
                const d = await r.json();
                renderTurnState(d.active_turn, d.turns || []);
                const msgs = (d.messages || []);
                const lastAssistant = msgs.filter(m => m.role === 'assistant').pop();
                const lastPlain = lastAssistant ? _normalizeMsgPlain(lastAssistant.content) : '';
                if (lastPlain && !hasRenderedMessagePlain('assistant', lastPlain)) {
                    renderMessages(msgs, false);
                    updateChatSettingsDisplay({ title: d.title || 'New conversation', provider: d.provider || '-', model_name: d.model_name || '-', voice_provider: d.voice_provider, voice_model: d.voice_model, voice_model_display: d.voice_model_display, context_stats: d.context_stats, compact_checkpoint: d.compact_checkpoint });
                    scrollToBottom();
                }
            }
        }, timeoutMs);

        if (abortSignal) {
            abortSignal.addEventListener('abort', () => { done(); reject(new DOMException('Aborted', 'AbortError')); });
        }
    });
}

function cancelStream() {
    if (!canStopActiveWork()) return;
    const turnId = encodeURIComponent(currentActiveTurn.turn_id);
    fetch(`${API_BASE}/agent-conversations/${loadedChatId}/cancel?turn_id=${turnId}`, { method: 'POST' }).catch(() => {});
    if (streamAbortController) {
        streamAbortController.abort();
    }
}

function setSendButtonStreaming(streaming) {
    if (!sendButton) return;
    // The composer remains available for steering. Stop is an explicit,
    // separate action rather than replacing Send.
    if (modalCreate) modalCreate.disabled = streaming;
    updateTurnStopVisibility();
    if (messageInput && loadedChatId === currentChatId) {
        messageInput.disabled = chatActivationInFlight;
    }
    handleInputChange();
}

function handleAgentReplyProgress(msg) {
    // Another agent is replying while the orchestrator waits on it. Show a
    // transient line so the turn does not look frozen.
    const name = msg.agent_name || 'another agent';
    let el = document.getElementById('agentReplyProgress');
    if (msg.type === 'start' || msg.type === 'token') {
        if (!el) {
            const anchor = document.getElementById('streamingTypingIndicator')
                || document.getElementById('typingIndicator');
            if (!anchor || !anchor.parentNode) return;
            el = document.createElement('div');
            el.id = 'agentReplyProgress';
            el.className = 'agent-reply-progress';
            anchor.parentNode.insertBefore(el, anchor);
        }
        el.textContent = `Waiting for ${name}…`;
    } else if (el) {
        el.remove();
    }
}

function createTypingIndicator() {
    const div = document.createElement('div');
    div.className = 'message assistant message-waiting';
    div.id = 'typingIndicator';
    div.innerHTML = `
        <div class="message-avatar">${assistantAvatarHtml()}</div>
        <div class="message-content">
            <div class="typing-indicator">
                <div class="typing-dot"></div>
                <div class="typing-dot"></div>
                <div class="typing-dot"></div>
            </div>
        </div>
    `;
    return div;
}

function removeTypingIndicator() {
    const indicator = document.getElementById('typingIndicator');
    if (indicator) {
        indicator.remove();
    }
}

function addErrorMessage(text) {
    const div = document.createElement('div');
    div.className = 'message assistant message-error';
    div.innerHTML = `
        <div class="message-avatar">${assistantAvatarHtml()}</div>
        <div class="message-content">
            <div class="message-text">${escapeHtml(text)}</div>
        </div>
    `;
    chatMessages.appendChild(div);
    scrollToBottom();
}

// Delete Chat — when deleting the loaded or current chat, load the first remaining chat and select it
async function deleteChat(chatId) {
    const confirmed = await window.DecisionsAPI.confirm({
        title: "Delete conversation",
        message: "Delete this conversation? This cannot be undone.",
        confirmLabel: "Delete",
        danger: true,
    });
    if (!confirmed) {
        return;
    }
    const fallbackChatId = getAdjacentChatIdAfterDelete(chatId);
    const wasLoaded = (loadedChatId === chatId);
    // Abort any in-flight stream before tearing down state
    if (wasLoaded && streamAbortController) { streamAbortController.abort(); streamAbortController = null; }
    if (wasLoaded) { _streamToken++; isStreaming = false; setSendButtonStreaming(false); }
    try {
        await fetch(`${API_BASE}/agent-conversations/${chatId}?confirm=${encodeURIComponent(chatId)}`, { method: 'DELETE' });
        currentChatId = null;
        loadedChatId = null;
        chatMessages.innerHTML = '';
        _renderedMessageCount = 0;
        _optimisticUserMessages.clear();
        if (agentCurrentChatId === chatId) agentCurrentChatId = null;
        const data = await loadChats();
        if (data.chats && data.chats.length > 0) {
            const remainingIds = data.chats.map((c) => c.id);
            const nextId = (fallbackChatId != null && remainingIds.includes(fallbackChatId))
                ? fallbackChatId
                : data.chats[0].id;
            await selectChat(nextId);
        } else {
            showEmptyState();
            await saveLastChatId(null);
        }
        updateActiveChat();
        updateLoadButtonVisibility();
        syncKanbanSourceChatContext();
    } catch (error) {
        console.error('Error deleting chat:', error);
    }
}

async function renameChat(chatId) {
    const item = document.querySelector(`.chat-item[data-chat-id="${chatId}"]`);
    const titleEl = item ? item.querySelector('.chat-item-title') : null;
    const currentTitle = item?.dataset.chatTitle || '';
    const newTitle = prompt('Rename conversation', currentTitle || 'New conversation');
    if (newTitle === null) return;
    const trimmed = newTitle.trim();
    try {
        const response = await fetch(`${API_BASE}/agent-conversations/${chatId}`, {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ title: trimmed || null })
        });
        if (!response.ok) {
            const err = await response.json().catch(() => ({}));
            throw new Error(err.detail || response.statusText);
        }
        const data = await response.json();
        const displayTitle = data.title || 'New conversation';
        if (item) item.dataset.chatTitle = displayTitle;
        if (currentChatId === chatId) {
            const headerTitle = document.getElementById('chatTitle');
            if (headerTitle) {
                headerTitle.textContent = displayTitle;
                headerTitle.title = displayTitle;
                requestAnimationFrame(applyHeaderTitleMarquee);
            }
        }
        if (currentChatSettings && currentChatId === chatId) {
            currentChatSettings.title = displayTitle;
        }
    } catch (error) {
        console.error('Error renaming chat:', error);
        alert('Could not rename conversation: ' + (error.message || 'Please try again.'));
    }
}

// Copy Message
function copyMessage(button) {
    const messageText = button.closest('.message').querySelector('.message-text').textContent;
    navigator.clipboard.writeText(messageText).then(() => {
        button.textContent = 'Copied!';
        setTimeout(() => {
            button.textContent = 'Copy';
        }, 2000);
    });
}

// Scroll to Bottom — rAF-throttled to avoid forced layout reflows on every event
let _scrollRafPending = false;
function scrollToBottom() {
    if (_scrollRafPending) return;
    _scrollRafPending = true;
    requestAnimationFrame(() => {
        _scrollRafPending = false;
        chatMessages.scrollTop = chatMessages.scrollHeight;
    });
}
/** Immediate scroll (not throttled) — only for one-shot events like initial load. */
function scrollToBottomImmediate() {
    chatMessages.scrollTop = chatMessages.scrollHeight;
}

// Avatar SVGs matching website Hero (Hero.tsx): user = Volume2, assistant = brain/arcs (animated like Hero)
const AVATAR_SVG_USER = '<svg class="avatar-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><path d="M15.54 8.46a5 5 0 0 1 0 7.07"/><path d="M19.07 4.93a10 10 0 0 1 0 14.14"/></svg>';
const AVATAR_SVG_ACTIVITY = '<svg class="avatar-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="4" width="16" height="16" rx="2"/><rect x="9" y="9" width="6" height="6"/><path d="M9 2v2M15 2v2M9 20v2M15 20v2M2 9h2M2 15h2M20 9h2M20 15h2"/></svg>';

function assistantAvatarHtml() {
    return window.DecisionsAssistantIdentity?.html()
        || '<span class="assistant-avatar-fallback" aria-hidden="true"></span>';
}

function setViewedChatAppearance(chat) {
    viewedChatSkin = chat?.skin_name || null;
    viewedOracleBackground = chat?.oracle_background || null;
}

async function loadAssistantAvatarSkin(force = false) {
    const targetChatId = currentChatId;
    await window.DecisionsAssistantIdentity?.load({
        force, skinName: viewedChatSkin, oracleBackground: viewedOracleBackground,
    });
    if (targetChatId !== currentChatId) return;
    const html = assistantAvatarHtml();
    chatMessages?.querySelectorAll('.message.assistant .message-avatar').forEach((avatar) => {
        avatar.setAttribute('data-assistant-identity', '');
        avatar.innerHTML = html;
    });
}

// Utility Functions
function escapeHtml(text) {
    const div = document.createElement('div');
    div.textContent = text;
    return div.innerHTML;
}

// Load LLM models for provider (settings API)
/** Keep a saved model id visible even if it is missing from the current catalog. Never silently take the first option. */
function keepSavedModelOption(modelSelectEl, savedModel) {
    const preferred = (savedModel || '').trim();
    if (!preferred || !modelSelectEl) return;
    let opt = Array.from(modelSelectEl.options).find(o => o.value === preferred);
    if (!opt) {
        opt = document.createElement('option');
        opt.value = preferred;
        opt.textContent = preferred;
        modelSelectEl.insertBefore(opt, modelSelectEl.firstChild);
    }
    modelSelectEl.value = preferred;
}

async function loadLlmModelsInto(modelSelectEl, provider, preferredModel) {
    if (!modelSelectEl) return;
    const providerId = providerIdFromDisplay(provider || '');
    modelSelectEl.innerHTML = '<option value="">Loading...</option>';
    try {
        const response = await fetch(`/api/llms/models?type=conversational&provider=${encodeURIComponent(providerId)}`);
        const data = await response.json();
        const models = data.models || [];
        const preferred = (preferredModel || '').trim();
        let options = models.map(m => ({
            id: String(m.id || m || '').trim(),
            name: String(m.name || m.id || m || '').trim()
        })).filter(m => m.id);
        if (preferred && !options.some(m => m.id === preferred)) {
            options.unshift({ id: preferred, name: preferred });
        }
        modelSelectEl.innerHTML = options.length
            ? options.map(m => `<option value="${escapeHtml(m.id)}">${escapeHtml(m.name || m.id)}</option>`).join('')
            : (preferred
                ? `<option value="${escapeHtml(preferred)}">${escapeHtml(preferred)}</option>`
                : '<option value="">No models</option>');
        if (preferred) {
            keepSavedModelOption(modelSelectEl, preferred);
        } else if (!modelSelectEl.value && modelSelectEl.options[0] && modelSelectEl.options[0].value) {
            modelSelectEl.selectedIndex = 0;
        }
        await applyChatS2sLocksForModelSelect(modelSelectEl);
    } catch (e) {
        console.error('Error loading LLM models:', e);
        modelSelectEl.innerHTML = '<option value="">Error loading</option>';
    }
}

async function applyChatS2sLocksForModelSelect(modelSelectEl) {
    if (!window.DecisionsS2S || typeof window.DecisionsS2S.applyS2sLocks !== 'function' || !modelSelectEl) {
        return;
    }
    const model = modelSelectEl.value || '';
    // Map model select → matching voice controls on the same surface
    let voiceProvider = null;
    let voiceModel = null;
    let llmProvider = null;
    if (modelSelectEl.id === 'llmModel') {
        voiceProvider = document.getElementById('voiceProvider');
        voiceModel = document.getElementById('voiceModel');
        llmProvider = document.getElementById('llmProvider');
    } else if (modelSelectEl.id === 'emptyStateLlmModel') {
        voiceProvider = document.getElementById('emptyStateVoiceProvider');
        voiceModel = document.getElementById('emptyStateVoiceModel');
        llmProvider = document.getElementById('emptyStateLlmProvider');
    } else if (modelSelectEl.id === 'chatConfigLlmModel') {
        voiceProvider = document.getElementById('chatConfigVoiceProvider');
        voiceModel = document.getElementById('chatConfigVoiceModel');
        llmProvider = document.getElementById('chatConfigLlmProvider');
    }
    const locks = await window.DecisionsS2S.applyS2sLocks({
        model: model,
        conversationalProvider: llmProvider,
        conversationalModel: modelSelectEl,
        voiceProvider: voiceProvider,
        voiceModel: voiceModel,
        onRealtimeVoices: async function (voices, defaultVoice) {
            if (!voiceModel) return;
            const preferred = (voiceModel.value && voices.indexOf(voiceModel.value) >= 0)
                ? voiceModel.value
                : defaultVoice;
            voiceModel.innerHTML = voices.map(function (v) {
                var label = v ? v.charAt(0).toUpperCase() + v.slice(1) : v;
                return '<option value="' + v + '">' + label + '</option>';
            }).join('');
            voiceModel.value = preferred;
        },
        onRestoreVoices: async function (stash) {
            if (!voiceProvider || !voiceModel) return;
            if (stash && stash.provider) {
                voiceProvider.value = stash.provider;
                await reloadChatVoiceModels(
                    modelSelectEl.id === 'llmModel' ? 'modal'
                        : modelSelectEl.id === 'emptyStateLlmModel' ? 'emptyState'
                        : 'chatConfig',
                    stash.provider,
                    stash.model
                );
            }
        },
    });
    return locks;
}

async function loadLlmModels(provider) {
    await loadLlmModelsInto(llmModelSelect, provider);
}

