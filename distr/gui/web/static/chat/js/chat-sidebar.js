let sidebarSkins = null;
let viewedChatSkin = null;
let viewedOracleBackground = null;
let sidebarReadRequest = null;
let sidebarLoadSequence = 0;
let _chatClickTimer = null;

window.cancelPendingChatSelect = function () {
    clearTimeout(_chatClickTimer);
    _chatClickTimer = null;
    if (typeof _selectSeq === 'number') ++_selectSeq;
};

async function acknowledgeChatRead(chatId, replyId) {
    if (chatId !== currentChatId || document.visibilityState !== 'visible' || !document.hasFocus() || replyId == null) return;
    const key = `${chatId}:${replyId}`;
    if (sidebarReadRequest === key) return;
    sidebarReadRequest = key;
    try {
        const response = await fetch(`${API_BASE}/agent-conversations/${chatId}/read`, {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({reply_id: replyId})
        });
        if (!response.ok) throw new Error('Could not save read state');
        const saved = await response.json();
        document.querySelector(`.chat-item[data-chat-id="${chatId}"] .chat-unread-dot`)?.toggleAttribute('hidden', !saved.unread);
        if (Number(chatId) === Number(primaryAgentData?.main_conversation_id)) {
            primaryAgentUnread = Boolean(saved.unread);
            renderPrimaryAgentBadge();
        }
    } catch (e) { console.warn('Chat read state failed:', e); }
    finally { if (sidebarReadRequest === key) sidebarReadRequest = null; }
}

let _loadChatsInFlight = null;
let _loadChatsLastAt = 0;

window.addEventListener('focus', () => {
    if (Date.now() - _loadChatsLastAt > 1500) loadChats();
});
document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible' && Date.now() - _loadChatsLastAt > 1500) loadChats();
});

// Load Chats (from database via settings API; returns { chats, last_chat_id, agent_current_chat_id } for restore on refresh)
async function loadChats() {
    if (_loadChatsInFlight) return _loadChatsInFlight;
    const sequence = ++sidebarLoadSequence;
    _loadChatsLastAt = Date.now();
    _loadChatsInFlight = (async () => {
        try {
            const skinsReq = sidebarSkins === null
                ? fetch('/api/skins').then(r => r.ok ? r.json() : null).catch(() => null)
                : Promise.resolve(null);
            const chatsReq = fetch(`${API_BASE}/agent-conversations`);
            const primaryReq = fetch(`${API_BASE}/agents/primary`).then(r => r.ok ? r.json() : null).catch(() => null);

            const [skinsData, response, primaryJson] = await Promise.all([skinsReq, chatsReq, primaryReq]);
            if (skinsData && Array.isArray(skinsData.skins)) {
                sidebarSkins = skinsData.skins;
            }
            if (!response.ok) throw new Error('Failed to load chats');
            const data = await response.json();
            const rows = data.chats !== undefined ? data.chats : (Array.isArray(data) ? data : []);
            const chats = rows.filter((chat) => chat.development !== true);
            data.chats = chats;
            const nextPrimary = primaryJson ? (primaryJson.primary_agent || null) : primaryAgentData;
            if (sequence !== sidebarLoadSequence) return data;
            primaryAgentData = nextPrimary;
            const primaryRow = chats.find(chat => chat.id === primaryAgentData?.main_conversation_id);
            primaryAgentUnread = Boolean(primaryRow?.unread);
            renderPrimaryAgent();
            refreshPrimaryAgentActivity();
            renderChatList(sortAgentChats(chats));
            applyChatsData(data);
            const viewed = chats.find(chat => chat.id === currentChatId);
            if (viewed && (viewedChatSkin !== (viewed.skin_name || null)
                || viewedOracleBackground !== (viewed.oracle_background || null))) {
                setViewedChatAppearance(viewed);
                void loadAssistantAvatarSkin(true);
            }
            if (viewed?.unread) acknowledgeChatRead(viewed.id, viewed.latest_reply_id);
            return data;
        } catch (error) {
            console.error('Error loading chats:', error);
            if (sequence === sidebarLoadSequence && !chatList.querySelector('.chat-item')) renderChatList([]);
            return { chats: [], last_chat_id: null, agent_current_chat_id: null };
        } finally {
            _loadChatsInFlight = null;
        }
    })();
    return _loadChatsInFlight;
}

// Persist loaded chat ID to DB (Settings.last_chat_id) so refresh restores it (same as native)
async function saveLastChatId(chatId) {
    try {
        await fetch('/api/last-agent-conversation', {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ last_chat_id: chatId })
        });
    } catch (error) {
        console.error('Error saving last_chat_id:', error);
    }
}

function focusMessageInput() {
    if (!messageInput || messageInput.disabled) return;
    if (emptyState && emptyState.style.display !== 'none') return;
    messageInput.focus();
}

function measureChatTitleTextWidth(titleEl) {
    if (!titleEl) return 0;
    const style = window.getComputedStyle(titleEl);
    const probe = document.createElement('span');
    probe.textContent = titleEl.textContent || '';
    probe.style.cssText = [
        'position:absolute',
        'visibility:hidden',
        'white-space:nowrap',
        `font:${style.font}`,
        `letter-spacing:${style.letterSpacing}`,
    ].join(';');
    document.body.appendChild(probe);
    const width = probe.offsetWidth;
    probe.remove();
    return width;
}

function applyTitleMarquee(wrapEl, titleEl, { wrapClass, titleClass } = {}) {
    if (!wrapEl || !titleEl) return;
    const wrapMarqueeClass = wrapClass || 'chat-item-title-wrap--marquee';
    const titleMarqueeClass = titleClass || 'chat-item-title--marquee';
    titleEl.classList.remove(titleMarqueeClass);
    wrapEl.classList.remove(wrapMarqueeClass);
    titleEl.style.removeProperty('--marquee-distance');
    const textWidth = measureChatTitleTextWidth(titleEl);
    const available = wrapEl.clientWidth;
    if (textWidth <= available + 1) return;
    titleEl.classList.add(titleMarqueeClass);
    wrapEl.classList.add(wrapMarqueeClass);
    titleEl.style.setProperty('--marquee-distance', `${textWidth - available}px`);
}

function applyChatTitleMarqueeForWrap(wrapEl) {
    applyTitleMarquee(wrapEl, wrapEl ? wrapEl.querySelector('.chat-item-title') : null);
}

function applyHeaderTitleMarquee() {
    const wrap = document.querySelector('.chat-settings-title-wrap');
    const titleEl = document.getElementById('chatTitle');
    applyTitleMarquee(wrap, titleEl, {
        wrapClass: 'chat-settings-title-wrap--marquee',
        titleClass: 'chat-settings-title--marquee',
    });
}

function applySidebarTitleMarquees() {

}

let _titleMarqueeResizeTimer = null;
window.addEventListener('resize', () => {
    clearTimeout(_titleMarqueeResizeTimer);
    _titleMarqueeResizeTimer = setTimeout(() => {
        applySidebarTitleMarquees();
        applyHeaderTitleMarquee();
    }, 150);
});

function getAdjacentChatIdAfterDelete(chatId) {
    const item = document.querySelector(`.chat-item[data-chat-id="${chatId}"]`);
    if (!item) return null;
    let sibling = item.previousElementSibling;
    while (sibling && !sibling.classList.contains('chat-item')) {
        sibling = sibling.previousElementSibling;
    }
    if (sibling) return parseInt(sibling.getAttribute('data-chat-id'), 10);
    sibling = item.nextElementSibling;
    while (sibling && !sibling.classList.contains('chat-item')) {
        sibling = sibling.nextElementSibling;
    }
    if (sibling) return parseInt(sibling.getAttribute('data-chat-id'), 10);
    return null;
}

// The sidebar order covers both agent conversations and older standalone chats.
function sortAgentChats(chats) {
    const rank = (chat, field) => chat[field] ?? Number.MAX_SAFE_INTEGER;
    return [...chats].sort((a, b) => rank(a, 'sidebar_rank') - rank(b, 'sidebar_rank')
        || rank(a, 'agent_rank') - rank(b, 'agent_rank'));
}

function renderChatList(chats) {
    if (agentDragState || sidebarOrderSaving) return;
    
    if (chats.length === 0) {
        chatList.innerHTML = '<div style="padding: 12px; color: #8e8ea0; text-align: center; font-size: 14px;">No agents yet</div>';
        return;
    }
    const existing = new Map([...chatList.querySelectorAll(':scope > .chat-item')].map(row => [row.dataset.chatId, row]));
    const rows = chats.map(chat => {
        const id = String(chat.id);
        const row = existing.get(id);
        const identity = JSON.stringify([chat.agent_id, chat.is_primary, chat.is_orchestrator]);
        if (row?.dataset.identity !== identity) return createChatItem(chat);
        updateChatItem(row, chat);
        return row;
    });
    const keep = new Set(rows);
    for (const child of [...chatList.children]) {
        if (!keep.has(child)) child.remove();
    }
    rows.forEach((row, index) => {
        if (chatList.children[index] !== row) chatList.insertBefore(row, chatList.children[index] || null);
    });
    updateActiveChat();
    requestAnimationFrame(applySidebarTitleMarquees);
}

function createChatItem(chat) {
    const div = document.createElement('div');
    div.className = 'chat-item';
    div.setAttribute('data-chat-id', String(chat.id));
    div.dataset.identity = JSON.stringify([chat.agent_id, chat.is_primary, chat.is_orchestrator]);
    div.setAttribute('title', 'Click to view. Use Load to activate the agent.');
    div.setAttribute('tabindex', '0');
    div.setAttribute('role', 'option');
    div.setAttribute('aria-selected', chat.id === currentChatId ? 'true' : 'false');
    if (chat.id === currentChatId) {
        div.classList.add('active');
    }
    
    div.innerHTML = `
        <span class="chat-thread-avatar" aria-hidden="true"></span>
        <span class="chat-item-title-wrap">
            <span class="chat-item-title"></span>
            <span class="chat-item-preview"></span>
        </span>
        <span class="chat-unread-dot" ${chat.unread ? '' : 'hidden'} aria-label="Unread replies"></span>
        ${chat.agent_id != null ? `<button type="button" class="agent-star${chat.is_primary || chat.is_orchestrator ? ' is-primary' : ''}" aria-pressed="${chat.is_primary || chat.is_orchestrator ? 'true' : 'false'}" aria-label="${chat.is_primary || chat.is_orchestrator ? 'Orchestrator' : 'Set as orchestrator'}" title="${chat.is_primary || chat.is_orchestrator ? 'Orchestrator' : 'Set as orchestrator'}">${chat.is_primary || chat.is_orchestrator ? '★' : '☆'}</button>` : ''}
    `;
    if (chat.agent_id != null) {
        div.dataset.agentId = String(chat.agent_id);
        if (chat.is_primary) div.classList.add('is-primary-agent');
        const star = div.querySelector('.agent-star');
        star.addEventListener('click', (e) => {
            e.preventDefault();
            e.stopPropagation();
            if (!chat.is_primary) makeAgentPrimary(chat.agent_id, chat.id);
        });
        star.addEventListener('dblclick', (e) => { e.preventDefault(); e.stopPropagation(); });
    }

    bindAgentDrag(div);
    updateChatItem(div, chat);
    div.addEventListener('click', (e) => {
        // Lock immediately, before the single-vs-double-click delay, so a typed
        // message cannot submit against the previously selected chat.
        if (currentChatId !== chat.id && typeof closeTTSPlayer === 'function') closeTTSPlayer();
        currentChatId = chat.id;
        showChatView(false);
        updateLoadButtonVisibility();
        clearTimeout(_chatClickTimer);
        _chatClickTimer = setTimeout(() => {
            _chatClickTimer = null;
            selectChat(chat.id);
        }, 220);
    });
    div.addEventListener('dblclick', (e) => {
        e.preventDefault();
        clearTimeout(_chatClickTimer);
        _chatClickTimer = null;
        selectChat(chat.id).then(() => focusMessageInput());
    });
    div.addEventListener('contextmenu', (e) => {
        e.preventDefault();
        showChatContextMenu(e, chat.id);
    });
    paintLayaThreadState(div, chat.id);
    return div;
}

function updateChatItem(row, chat) {
    row.dataset.chatTitle = chat.title || 'New conversation';
    row.dataset.agentName = chat.agent_name || '';
    const title = row.querySelector('.chat-item-title');
    const preview = row.querySelector('.chat-item-preview');
    const name = chat.agent_name || chat.voice_name || chat.voice_model || 'Assistant';
    const message = chat.latest_message || 'No messages yet';
    if (title.textContent !== name) title.textContent = name;
    if (preview.textContent !== message) preview.textContent = message;
    row.querySelector('.chat-unread-dot').toggleAttribute('hidden', !chat.unread);
    const starBtn = row.querySelector('.agent-star');
    if (starBtn) {
        const isOrch = Boolean(chat.is_primary || chat.is_orchestrator);
        starBtn.classList.toggle('is-primary', isOrch);
        starBtn.setAttribute('aria-pressed', isOrch ? 'true' : 'false');
        starBtn.setAttribute('aria-label', isOrch ? 'Orchestrator' : 'Set as orchestrator');
        starBtn.setAttribute('title', isOrch ? 'Orchestrator' : 'Set as orchestrator');
        starBtn.textContent = isOrch ? '★' : '☆';
    }
    const avatar = row.querySelector('.chat-thread-avatar');
    const skin = (sidebarSkins || []).find(item => item.folder_name === chat.skin_name);
    const key = JSON.stringify([skin, chat.oracle_background, name[0]]);
    if (avatar.dataset.appearance !== key) {
        avatar.dataset.appearance = key;
        const fallback = document.createElement('span');
        fallback.textContent = (chat.agent_name || chat.voice_name || 'A')[0];
        const media = primaryAvatarMedia(chat.skin_name, chat.oracle_background, name);
        avatar.replaceChildren(fallback);
        if (media.matches('img, video')) {
            media.draggable = false;
            media.addEventListener('error', () => media.remove());
            avatar.append(media);
        }
    }
}

// Laya submissions: live thread pop-up + in-progress/failed state (events stream).
// Never changes currentChatId / selection and never focuses the row.
function paintLayaThreadState(row, chatId) {
    if (!row) return;
    const old = row.querySelector('.laya-live-state');
    if (old) old.remove();
    const api = window.DecisionsLayaThreads;
    const html = api ? api.badgeHtml(chatId) : '';
    row.classList.toggle('laya-live-active', !!(api && api.isActive(chatId)));
    row.classList.toggle('laya-live-failed', !!(api && api.isFailed(chatId)));
    if (!html) return;
    const wrap = row.querySelector('.chat-item-title-wrap');
    if (wrap) wrap.insertAdjacentHTML('afterend', html);
    else row.insertAdjacentHTML('beforeend', html);
}

window.addEventListener('decisionsai-laya-thread', (ev) => {
    const rec = ev && ev.detail;
    if (!rec || !chatList || !(rec.threadId > 0)) return;
    let row = chatList.querySelector(`.chat-item[data-chat-id="${rec.threadId}"]`);
    if (!row && rec.created) {
        const placeholder = chatList.querySelector(':scope > div:not(.chat-item)');
        if (placeholder && !chatList.querySelector('.chat-item')) placeholder.remove();
        row = createChatItem({ id: rec.threadId, title: rec.title || 'New thread' });
        chatList.insertBefore(row, chatList.firstChild);
        updateActiveChat();
        requestAnimationFrame(applySidebarTitleMarquees);
    }
    paintLayaThreadState(row, rec.threadId);
});

function bindChatListKeyboard() {
    if (!chatList || !window.DecisionsListKeyboard) return;
    window.DecisionsListKeyboard.bind({
        listEl: chatList,
        namespace: 'chat',
        rowSelector: '.chat-item',
        getRowId: (row) => parseInt(row.getAttribute('data-chat-id'), 10),
        getSelectedId: () => currentChatId,
        selectOnNavigate: true,
        onSelect: (id) => { selectChat(id); },
        onEnter: () => { focusMessageInput(); },
        onDelete: (id) => { deleteChat(id); },
        pageGuard: () => !!chatList,
    });
}
bindChatListKeyboard();

function showChatContextMenu(e, chatId) {
    const groupMenu = document.getElementById('groupContextMenu');
    if (groupMenu) {
        groupMenu.style.display = 'none';
        groupMenu.removeAttribute('data-group-id');
    }
    contextMenuChatId = chatId;
    if (!chatContextMenu) return;
    chatContextMenu.setAttribute('data-chat-id', String(chatId));
    const row = chatList && chatList.querySelector(`.chat-item[data-chat-id="${chatId}"]`);
    const agentId = agentIdForChat(chatId);
    const isOrchestrator = Boolean(row && (row.classList.contains('is-primary-agent') || row.querySelector('.agent-star.is-primary')));
    const isViewing = Number(currentChatId) === Number(chatId);
    const isLoaded = Number(loadedChatId) === Number(chatId);

    const setHidden = (action, hide) => {
        const item = chatContextMenu.querySelector(`[data-action="${action}"]`);
        if (item) {
            item.hidden = Boolean(hide);
            item.style.display = hide ? 'none' : '';
        }
    };
    const agentCount = chatList ? chatList.querySelectorAll('.chat-item[data-agent-id]').length : 0;
    setHidden('view', isViewing);
    setHidden('load', isLoaded);
    setHidden('set_orchestrator', agentId == null || isOrchestrator);
    setHidden('delete', agentId != null && isOrchestrator && agentCount <= 1);

    const deleteItem = chatContextMenu.querySelector('[data-action="delete"]');
    if (deleteItem) {
        const label = Array.from(deleteItem.childNodes).find(node => node.nodeType === Node.TEXT_NODE);
        if (label) label.textContent = agentId != null ? 'Delete agent' : 'Delete';
    }

    // Hide any leading, trailing, or consecutive separators after conditional hiding.
    const children = Array.from(chatContextMenu.children);
    let sawVisibleItem = false;
    let lastVisibleSep = null;
    for (const child of children) {
        if (child.tagName === 'HR') {
            if (!sawVisibleItem || lastVisibleSep) {
                child.hidden = true;
            } else {
                child.hidden = false;
                lastVisibleSep = child;
            }
        } else if (!child.hidden) {
            sawVisibleItem = true;
            lastVisibleSep = null;
        }
    }
    if (lastVisibleSep) lastVisibleSep.hidden = true;

    chatContextMenu.style.display = 'block';
    const rect = chatContextMenu.getBoundingClientRect();
    chatContextMenu.style.left = Math.max(8, Math.min(e.clientX, window.innerWidth - rect.width - 8)) + 'px';
    chatContextMenu.style.top = Math.max(8, Math.min(e.clientY, window.innerHeight - rect.height - 8)) + 'px';
}

function hideChatContextMenu() {
    if (chatMoreButton) chatMoreButton.setAttribute('aria-expanded', 'false');
    contextMenuChatId = null;
    if (chatContextMenu) {
        chatContextMenu.style.display = 'none';
        chatContextMenu.removeAttribute('data-chat-id');
    }
}

// Create New conversation
async function createNewChat() {
    if (_createChatGuard) return;
    _createChatGuard = true;
    newChatBtn.disabled = true;
    try {
        // Inherit provider/model/voice from current chat settings if loaded, else Settings defaults
        let provider = null, modelName = null, voiceProvider = null, voiceModel = null;
        if (currentChatSettings?.provider) {
            provider = currentChatSettings.provider;
            modelName = currentChatSettings.model_name || null;
            voiceProvider = currentChatSettings.voice_provider || null;
            voiceModel = currentChatSettings.voice_model || null;
        } else {
            const ep = document.getElementById('emptyStateLlmProvider');
            if (ep) {
                provider = document.getElementById('emptyStateLlmProvider')?.value?.trim() || null;
                modelName = document.getElementById('emptyStateLlmModel')?.value?.trim() || null;
                voiceProvider = document.getElementById('emptyStateVoiceProvider')?.value?.trim() || null;
                voiceModel = document.getElementById('emptyStateVoiceModel')?.value?.trim() || null;
            } else {
                const d = await fetchDefaultsForNewChat();
                provider = d.provider;
                modelName = d.model_name || null;
                voiceProvider = d.voice_provider || null;
                voiceModel = d.voice_model || null;
            }
        }
        const response = await fetch(`${API_BASE}/agent-conversations`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ title: null, provider, model_name: modelName, voice_provider: voiceProvider, voice_model: voiceModel })
        });
        if (!response.ok) throw new Error('Failed to create chat');
        const data = await response.json();
        await loadChats();
        await loadChat(data.id);
    } catch (error) {
        console.error('Error creating chat:', error);
    } finally {
        _createChatGuard = false;
        newChatBtn.disabled = false;
    }
}

const INITIAL_CHAT_MESSAGE_LIMIT = 80;
let _chatHasMoreMessages = false;
let _chatTotalMessages = 0;
let _lastChatLoadedId = null;
let _lastChatLoadedAt = 0;

function _chatDetailUrl(chatId, includeFullHistory = false) {
    if (includeFullHistory || (!_chatHasMoreMessages && _renderedMessageCount > INITIAL_CHAT_MESSAGE_LIMIT)) {
        return `${API_BASE}/agent-conversations/${chatId}`;
    }
    return `${API_BASE}/agent-conversations/${chatId}?limit=${INITIAL_CHAT_MESSAGE_LIMIT}`;
}

function renderLoadEarlierMessagesControl(chatId) {
    const existing = document.getElementById('loadEarlierMessagesBar');
    if (existing) existing.remove();
    if (!_chatHasMoreMessages || !chatMessages) return;
    const olderCount = Math.max(0, (_chatTotalMessages || 0) - _renderedMessageCount);
    const bar = document.createElement('div');
    bar.id = 'loadEarlierMessagesBar';
    bar.style.cssText = 'display:flex;justify-content:center;padding:8px 0 12px;';
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'btn btn-secondary btn-sm';
    btn.textContent = olderCount > 0 ? `Load earlier messages (${olderCount} older)` : 'Load earlier messages';
    btn.addEventListener('click', async () => {
        btn.disabled = true;
        btn.textContent = 'Loading earlier messages…';
        try {
            const prevHeight = chatMessages.scrollHeight;
            const prevTop = chatMessages.scrollTop;
            const resp = await fetch(`${API_BASE}/agent-conversations/${chatId}`);
            if (!resp.ok) throw new Error('Failed to load full history');
            const fullData = await resp.json();
            if (currentChatId !== chatId) return;
            _chatHasMoreMessages = false;
            _chatTotalMessages = Array.isArray(fullData.messages) ? fullData.messages.length : 0;
            renderMessages(fullData.messages, false, true);
            if (typeof syncChatSteps === 'function') syncChatSteps(chatId, fullData.development_steps || fullData.steps || [], { focus: fullData.development_steps_focus || '', started_at: fullData.development_steps_started_at || null });
            renderTurnState(fullData.active_turn, fullData.turns || []);
            const delta = chatMessages.scrollHeight - prevHeight;
            chatMessages.scrollTop = Math.max(0, prevTop + delta);
        } catch (err) {
            console.error('Error loading earlier messages:', err);
            btn.disabled = false;
            btn.textContent = 'Load earlier messages';
        }
    });
    bar.appendChild(btn);
    chatMessages.insertBefore(bar, chatMessages.firstChild);
}

// Select Chat: show messages and UI for this chat, but do NOT load into agent.
// Called on single click. Use loadChat() to also hot-swap the agent.
async function selectChat(chatId) {
    if (document.body.classList.contains('group-mode')) return;
    const seq = ++_selectSeq;
    if (currentChatId !== chatId && typeof closeTTSPlayer === 'function') closeTTSPlayer();
    currentChatId = chatId;
    // Lock the composer during the async chat fetch. Until the selected chat's
    // messages arrive, it is not safe to submit against the previous chat.
    showChatView(false);
    updateLoadButtonVisibility();
    removeTypingIndicator();
    const staleStream = document.getElementById('streamingAssistantMessage');
    if (staleStream) staleStream.remove();
    const staleActivity = document.getElementById('streamingAssistantActivity');
    if (staleActivity) staleActivity.remove();
    _renderedMessageCount = 0;
    _chatHasMoreMessages = false;
    _chatTotalMessages = 0;
    updateActiveChat();
    try {
        const response = await fetch(`${API_BASE}/agent-conversations/${chatId}?limit=${INITIAL_CHAT_MESSAGE_LIMIT}`);
        const data = await response.json();
        // Discard if a newer selectChat/loadChat has already taken over
        if (seq !== _selectSeq || document.body.classList.contains('group-mode')) return;
        setViewedChatAppearance(data);
        const avatarReady = loadAssistantAvatarSkin(true);
        _chatHasMoreMessages = Boolean(data.has_more_messages);
        _chatTotalMessages = Number(data.total_messages || (data.messages || []).length || 0);
        _lastChatLoadedId = Number(chatId);
        _lastChatLoadedAt = Date.now();
        await avatarReady;
        if (seq !== _selectSeq || document.body.classList.contains('group-mode')) return;
        renderMessages(data.messages, false, true);
        if (typeof syncChatSteps === 'function') syncChatSteps(chatId, data.development_steps || data.steps || [], { focus: data.development_steps_focus || '', started_at: data.development_steps_started_at || null });
        renderLoadEarlierMessagesControl(chatId);
        renderTurnState(data.active_turn, data.turns || []);
        restoreLiveChatState(chatId, data.messages);
        acknowledgeChatRead(chatId, data.latest_reply_id);
        updateChatSettingsDisplay({
            title: data.title || 'New conversation',
            agent_name: data.agent_name,
            provider: data.provider || '-',
            model_name: data.model_name || '-',
            voice_provider: data.voice_provider,
            voice_model: data.voice_model, voice_model_display: data.voice_model_display, context_stats: data.context_stats, compact_checkpoint: data.compact_checkpoint
        });
        showChatView(loadedChatId === chatId);
        updateLoadButtonVisibility();
        startChatWebSocket();
        requestAnimationFrame(() => { chatMessages.scrollTop = chatMessages.scrollHeight; });
        void saveLastChatId(chatId);
        scheduleRefreshChatHeaderStats();
        syncKanbanSourceChatContext();
    } catch (error) {
        console.error('Error selecting chat:', error);
    }
}

// Load Chat: select + load into agent (hot-swap LLM/voice/history). Called only by explicit Load actions.
// Options: { skipLoadInAgent: true } - skip POST load-in-agent (use when chat was just created and agent already has it)
async function loadChat(chatId, options = {}) {
    // Abort any in-flight stream from a previous chat so its poll doesn't stomp this one
    if (streamAbortController) { streamAbortController.abort(); streamAbortController = null; }
    _streamToken++;       // invalidate any pending poll/stream resolve from old chat
    _selectSeq++;         // invalidate any pending selectChat render
    const seq = _selectSeq;
    chatActivationInFlight = !options.skipLoadInAgent;
    currentChatId = chatId;
    loadedChatId = chatId;
    streamingChatId = null;
    _lastStreamFinalizedPlain = null;
    isStreaming = false;
    setSendButtonStreaming(false);
    removeTypingIndicator();
    const staleStream = document.getElementById('streamingAssistantMessage');
    if (staleStream) staleStream.remove();
    const staleActivity = document.getElementById('streamingAssistantActivity');
    if (staleActivity) staleActivity.remove();
    _renderedMessageCount = 0;
    updateActiveChat();
    if (typeof closeTTSPlayer === 'function') closeTTSPlayer();
    // Lock sidebar so user can't click another chat while this one is loading into agent
    chatList.classList.add('chat-list--locked');
    try {
        const response = await fetch(`${API_BASE}/agent-conversations/${chatId}?limit=${INITIAL_CHAT_MESSAGE_LIMIT}`);
        const data = await response.json();
        if (seq !== _selectSeq) return; // superseded by another navigation
        setViewedChatAppearance(data);
        const avatarReady = loadAssistantAvatarSkin(true);
        _chatHasMoreMessages = Boolean(data.has_more_messages);
        _chatTotalMessages = Number(data.total_messages || (data.messages || []).length || 0);
        _lastChatLoadedId = Number(chatId);
        _lastChatLoadedAt = Date.now();
        await avatarReady;
        if (seq !== _selectSeq) return;
        renderMessages(data.messages, false, true);
        if (typeof syncChatSteps === 'function') syncChatSteps(chatId, data.development_steps || data.steps || [], { focus: data.development_steps_focus || '', started_at: data.development_steps_started_at || null });
        renderLoadEarlierMessagesControl(chatId);
        renderTurnState(data.active_turn, data.turns || []);
        restoreLiveChatState(chatId, data.messages);
        acknowledgeChatRead(chatId, data.latest_reply_id);
        updateChatSettingsDisplay({
            title: data.title || 'New conversation',
            agent_name: data.agent_name,
            provider: data.provider || '-',
            model_name: data.model_name || '-',
            voice_provider: data.voice_provider,
            voice_model: data.voice_model, voice_model_display: data.voice_model_display, context_stats: data.context_stats, compact_checkpoint: data.compact_checkpoint
        });
        showChatView(true);
        updateLoadButtonVisibility();
        startChatWebSocket();
        setTimeout(() => { chatMessages.scrollTop = chatMessages.scrollHeight; }, 300);
        await saveLastChatId(chatId);
        if (options.skipLoadInAgent) {
            loadedChatSkippedLoadInAgent = true;
            agentCurrentChatId = chatId;
            updateActiveChat();
        } else {
            loadedChatSkippedLoadInAgent = false;
            try {
                const loadRes = await fetch(`${API_BASE}/agent-conversations/${chatId}/load-in-agent`, { method: 'POST' });
                if (!loadRes.ok) {
                    const err = await loadRes.json().catch(() => ({}));
                    throw new Error(err.detail || err.error || 'Load in agent failed');
                }
                agentCurrentChatId = chatId;
                updateActiveChat();
            } catch (e) {
                console.warn('Load-in-agent failed:', e);
                loadedChatId = null;
                showChatSnackbar('Agent not loaded', 'error');
            }
        }
        scheduleRefreshChatHeaderStats();
    } catch (error) {
        console.error('Error loading chat:', error);
    } finally {
        chatActivationInFlight = false;
        syncKanbanSourceChatContext();
        chatList.classList.remove('chat-list--locked');
        updateTurnComposerState();
        updateLoadButtonVisibility();
    }
}

function applyChatsData(data) {
    if (!data) return;
    agentCurrentChatId = data.agent_current_chat_id != null ? Number(data.agent_current_chat_id) : null;
    if (isNaN(agentCurrentChatId)) agentCurrentChatId = null;
    // Star = loaded = live agent. Always keep loadedChatId in lockstep with the live chat.
    const chats = data.chats || [];
    if (agentCurrentChatId != null && chats.some(c => c.id === agentCurrentChatId)) {
        loadedChatId = agentCurrentChatId;
    } else if (agentCurrentChatId == null) {
        loadedChatId = null;
    }
    updateActiveChat();
    syncKanbanSourceChatContext();
}

function updateActiveChat() {
    // One starred, loaded, live agent at a time. The star is that agent — not a viewing highlight.
    if (loadedChatId != null && agentCurrentChatId != null && loadedChatId !== agentCurrentChatId) {
        loadedChatId = agentCurrentChatId;
    } else if (agentCurrentChatId != null && loadedChatId == null) {
        loadedChatId = agentCurrentChatId;
    }
    const liveId = loadedChatId;
    document.getElementById('primaryAgentCard')?.classList.toggle('active', currentChatId === primaryAgentData?.main_conversation_id);
    document.querySelectorAll('#chatList .chat-item').forEach(item => {
        const id = parseInt(item.getAttribute('data-chat-id'), 10);
        item.classList.toggle('active', id === currentChatId);
        item.setAttribute('aria-selected', id === currentChatId ? 'true' : 'false');
        const isLive = liveId != null && id === liveId;
        item.classList.toggle('loaded', isLive);
        item.classList.toggle('in-agent', isLive);
        item.classList.toggle('is-primary-agent', isLive && item.dataset.agentId);
        const star = item.querySelector('.agent-star');
        if (star) {
            star.classList.toggle('is-primary', isLive);
            star.setAttribute('aria-pressed', isLive ? 'true' : 'false');
            star.setAttribute('aria-label', isLive ? 'Active agent' : 'Make this the active agent');
            star.title = isLive ? 'Active agent' : 'Make this the active agent';
            star.textContent = isLive ? '★' : '☆';
        }
    });
}

let _emptyStateAgentWatchTimer = null;

function isEmptyStateVisible() {
    return !!(emptyState && emptyState.style.display !== 'none');
}

function stopEmptyStateAgentWatch() {
    if (_emptyStateAgentWatchTimer) {
        clearInterval(_emptyStateAgentWatchTimer);
        _emptyStateAgentWatchTimer = null;
    }
}

/** Voice/PTT can create the first chat while the welcome screen is still showing — adopt it into the feed. */
async function tryAdoptAgentFirstChat(data) {
    if (!isEmptyStateVisible() || currentChatId != null) return false;
    const chats = Array.isArray(data?.chats) ? data.chats : [];
    const agentId = data?.agent_current_chat_id != null ? Number(data.agent_current_chat_id) : null;
    let chatId = null;
    if (agentId != null && !Number.isNaN(agentId) && chats.some((c) => c.id === agentId)) {
        chatId = agentId;
    }
    if (chatId == null) return false;
    stopEmptyStateAgentWatch();
    hideEmptyStateAgentLoading();
    await loadChat(chatId, { skipLoadInAgent: true });
    return true;
}

var _emptyStateSseBound = false;
function startEmptyStateAgentWatch() {
    stopEmptyStateAgentWatch();
    if (!isEmptyStateVisible()) return;
    if (!_emptyStateSseBound) {
        _emptyStateSseBound = true;
        window.addEventListener('decisionsai-event', async (ev) => {
            const t = ev && ev.detail && ev.detail.type;
            if (!isEmptyStateVisible() || currentChatId != null) return;
            if (t === 'chat.roster.updated' || t === 'chat.message.received' || t === 'sse.reconnected') {
                try {
                    const data = await loadChats();
                    await tryAdoptAgentFirstChat(data);
                } catch (e) {
                    console.debug('Empty-state agent SSE watch:', e);
                }
            }
        });
    }
    _emptyStateAgentWatchTimer = setInterval(async () => {
        if (!isEmptyStateVisible() || currentChatId != null) {
            stopEmptyStateAgentWatch();
            return;
        }
        if (window.DecisionsAISSE && typeof window.DecisionsAISSE.isConnected === 'function' && window.DecisionsAISSE.isConnected()) {
            return;
        }
        try {
            const data = await loadChats();
            await tryAdoptAgentFirstChat(data);
        } catch (e) {
            console.debug('Empty-state agent watch:', e);
        }
    }, 3000);
}

function showChatView(isLoaded) {
    stopEmptyStateAgentWatch();
    document.body.classList.add('chat-has-active-thread');
    emptyState.style.display = 'none';
    chatMessages.style.display = 'flex';
    if (chatSettingsHeader) chatSettingsHeader.style.display = 'flex';
    inputContainer.style.display = 'block';
    setViewOnlyChrome(!isLoaded);
    // Keep the composer visible for viewed chats, but only the loaded chat can receive replies.
    if (!isStreaming) {
        messageInput.disabled = !isLoaded || chatActivationInFlight;
        messageInput.placeholder = chatActivationInFlight
            ? 'Loading agent...'
            : (isLoaded ? 'Send message...' : 'Load this agent to reply...');
        sendButton.disabled = !isLoaded || chatActivationInFlight || !messageInput.value.trim();
    }
}

function updateLoadButtonVisibility() {
    const show = currentChatId != null && loadedChatId !== currentChatId;
    if (inputLoadButton) {
        inputLoadButton.style.display = show ? 'inline-flex' : 'none';
        inputLoadButton.disabled = !show;
    }
    setViewOnlyChrome(show);
}

function setViewOnlyChrome(isViewOnly) {
    if (chatSettingsHeader) chatSettingsHeader.classList.toggle('view-only', Boolean(isViewOnly));
    if (inputContainer) inputContainer.classList.toggle('view-only', Boolean(isViewOnly));
    updateTurnStopVisibility(isViewOnly);
    const headerControls = [
        configureChatButton,
        contextRing
    ];
    headerControls.forEach(el => { if (el) el.disabled = Boolean(isViewOnly); });
    if (speakerToggle) speakerToggle.disabled = Boolean(isViewOnly);
    if (inputLoadButton) {
        inputLoadButton.style.display = isViewOnly && currentChatId != null ? 'inline-flex' : 'none';
        inputLoadButton.disabled = !isViewOnly || currentChatId == null;
    }
}

function showEmptyState() {
    setViewedChatAppearance();
    if (typeof closeTTSPlayer === 'function') closeTTSPlayer();
    stopChatWebSocket();
    document.body.classList.remove('chat-has-active-thread');
    emptyState.style.display = 'flex';
    chatMessages.style.display = 'none';
    chatSettingsHeader.style.display = 'none';
    inputContainer.style.display = 'block';
    setViewOnlyChrome(false);
    // Ensure input is usable (may have been disabled during a stream)
    messageInput.disabled = false;
    messageInput.placeholder = 'Send message...';
    sendButton.disabled = !messageInput.value.trim();
    isStreaming = false;
    setSendButtonStreaming(false);
    hideEmptyStateAgentLoading();
    loadEmptyStateDropdowns();
    syncKanbanSourceChatContext();
    startEmptyStateAgentWatch();
}

function showEmptyStateAgentLoading() {
    const setup = document.getElementById('emptyStateSetup');
    const loading = document.getElementById('emptyStateAgentLoading');
    if (setup) setup.style.display = 'none';
    if (loading) loading.style.display = 'block';
}

function hideEmptyStateAgentLoading() {
    const setup = document.getElementById('emptyStateSetup');
    const loading = document.getElementById('emptyStateAgentLoading');
    if (setup) setup.style.display = 'block';
    if (loading) loading.style.display = 'none';
}

/** Populates empty-state form (shared markup with New chat modal) and reveals it. */
async function loadEmptyStateDropdowns() {
    const loader = document.getElementById('emptyStateLoader');
    const form = document.getElementById('emptyStateForm');
    const prompt = document.getElementById('emptyStatePrompt');
    if (loader) loader.style.display = '';
    if (form) form.style.display = 'none';
    if (prompt) prompt.style.display = 'none';

    const llmProviderEl = document.getElementById('emptyStateLlmProvider');
    const llmModelEl = document.getElementById('emptyStateLlmModel');
    const voiceProviderEl = document.getElementById('emptyStateVoiceProvider');
    const voiceModelEl = document.getElementById('emptyStateVoiceModel');
    if (!llmProviderEl || !llmModelEl || !voiceProviderEl || !voiceModelEl) {
        // Reveal anyway: a missing element must not leave the spinner forever.
        revealEmptyStateForm();
        return;
    }
    // Safety net. "Loading chat settings..." used to spin forever when a fetch
    // never settled, with no error in the console to explain it.
    const revealTimer = setTimeout(revealEmptyStateForm, 12000);
    try {
        await _ensureTTSProviders();
        const withTimeout = (url, ms = 8000) => {
            const controller = new AbortController();
            const timer = setTimeout(() => controller.abort(), ms);
            return fetch(url, { signal: controller.signal }).finally(() => clearTimeout(timer));
        };
        const [providersRes, modelsRes, generalRes] = await Promise.all([
            withTimeout('/api/llms/available-providers'),
            withTimeout(`${API_BASE}/models`),
            withTimeout('/api/general')
        ]);
        const providersData = providersRes.ok ? await providersRes.json() : { providers: [] };
        const modelsData = modelsRes.ok ? await modelsRes.json() : {};
        const generalData = generalRes.ok ? await generalRes.json() : {};
        const providers = providersData.providers || [];
        llmProviderEl.innerHTML = providers.length ? providers.map(p => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.name)}</option>`).join('') : '<option value="">No providers</option>';
        const preferredProvider = (modelsData.provider || 'ollama').toLowerCase();
        const hasPreferred = providers.some(p => p.id === preferredProvider);
        const llmProvider = hasPreferred ? preferredProvider : (providers[0] ? providers[0].id : '');
        if (llmProvider) {
            llmProviderEl.value = llmProvider;
            await loadEmptyStateLlmModels(llmProvider);
            const defaultModel = (modelsData.model || '').trim();
            if (defaultModel) {
                keepSavedModelOption(llmModelEl, defaultModel);
            } else if (llmModelEl.options[0] && llmModelEl.options[0].value) llmModelEl.selectedIndex = 0;
        }
        populateChatVoiceProviderSelect(voiceProviderEl);
        const vpResolved = resolvedVoiceProviderForChat(generalData);
        const vpOpts = [...voiceProviderEl.options].map(o => o.value);
        if (vpOpts.includes(vpResolved)) {
            voiceProviderEl.value = vpResolved;
        } else if (voiceProviderEl.options[0] && voiceProviderEl.options[0].value) {
            voiceProviderEl.selectedIndex = 0;
        }
        await loadEmptyStateVoiceModels(voiceProviderEl.value);
        const voiceKey = getVoiceSettingsKey(voiceProviderEl.value);
        const defaultVoice = (generalData[voiceKey] || '').trim();
        if (defaultVoice && voiceModelEl.options.length) {
            const opt = Array.from(voiceModelEl.options).find(o => o.value === defaultVoice);
            if (opt) voiceModelEl.value = defaultVoice;
            else if (voiceModelEl.options[0] && voiceModelEl.options[0].value) voiceModelEl.selectedIndex = 0;
        } else if (voiceModelEl.options[0] && voiceModelEl.options[0].value) voiceModelEl.selectedIndex = 0;
        if (typeof updateChatVoiceButtons === 'function') updateChatVoiceButtons('emptyState');
        await applyChatS2sLocksForModelSelect(llmModelEl);
    } catch (e) {
        console.error('Error loading empty-state dropdowns:', e);
    } finally {
        clearTimeout(revealTimer);
    }
    await loadEmptyStateSkins();
    toggleEmptyStateOllamaPullBtn();
    toggleKiloPromo('emptyStateLlmProvider');
    revealEmptyStateForm();
}

function revealEmptyStateForm() {
    const loader = document.getElementById('emptyStateLoader');
    const form = document.getElementById('emptyStateForm');
    const prompt = document.getElementById('emptyStatePrompt');
    if (loader) loader.style.display = 'none';
    if (form) form.style.display = '';
    if (prompt) prompt.style.display = '';
    if (!loadedChatId && !currentChatId) {
        messageInput.disabled = false;
        messageInput.placeholder = 'Send message...';
        sendButton.disabled = !messageInput.value.trim();
    }
    if (typeof injectInfoIcons === 'function') injectInfoIcons();
}

let _emptyStateSkinSelection = null;

async function loadEmptyStateSkins() {
    const grid = document.getElementById('emptyStateSkinGrid');
    if (!grid) return;
    try {
        const res = await fetch('/api/skins');
        if (!res.ok) return;
        const data = await res.json();
        _emptyStateSkinSelection = data.selected_skin || 'oracle';
        await renderSkinCards(grid, data.skins || [], _emptyStateSkinSelection, skin => {
            _emptyStateSkinSelection = skin;
        }, document.getElementById('emptyStateOracleBackground'));
    } catch (e) {
        console.error('Error loading skins for empty state:', e);
    }
}

function applySelectedSkin() {
    if (!_emptyStateSkinSelection) return;
    fetch('/api/skins/select', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ skin_name: _emptyStateSkinSelection })
    }).then(function(response) {
        if (response.ok) return loadAssistantAvatarSkin(true);
    }).catch(function(e) { console.error('Failed to apply skin:', e); });
}

function toggleEmptyStateOllamaPullBtn() {
    const btn = document.getElementById('emptyStateOllamaPullBtn');
    const provider = document.getElementById('emptyStateLlmProvider');
    if (!btn || !provider) return;
    btn.style.display = (provider.value === 'ollama') ? '' : 'none';
}

async function pullOllamaModelFromEmptyState() {
    if (typeof openChatOllamaBrowser === 'function') { openChatOllamaBrowser(); return; }
    window.open('/settings#llms', '_blank');
}

async function loadEmptyStateLlmModels(provider) {
    const el = document.getElementById('emptyStateLlmModel');
    if (!el) return;
    const providerId = providerIdFromDisplay(provider || '');
    el.innerHTML = '<option value="">Loading…</option>';
    try {
        const response = await fetch(`/api/llms/models?type=conversational&provider=${encodeURIComponent(providerId)}`);
        const data = await response.json();
        const models = data.models || [];
        el.innerHTML = models.length ? models.map(m => `<option value="${escapeHtml(m.id || m)}">${escapeHtml(m.name || m.id || m)}</option>`).join('') : '<option value="">No models</option>';
        await applyChatS2sLocksForModelSelect(el);
    } catch (e) {
        el.innerHTML = '<option value="">Error loading</option>';
    }
}

async function loadEmptyStateVoiceModels(provider) {
    const el = document.getElementById('emptyStateVoiceModel');
    if (!el) return;
    await _ensureTTSProviders();
    if (!provider) {
        el.innerHTML = '<option value="">Select provider</option>';
        return;
    }
    const prov = _ttsProviders && _ttsProviders.find(p => p.id === provider);
    if (prov && Array.isArray(prov.voices) && prov.voices.length) {
        populateChatVoiceModelSelectForEl(el, provider);
        return;
    }
    el.innerHTML = '<option value="">Loading…</option>';
    try {
        const response = await fetch(`/api/voices/${encodeURIComponent(provider)}`);
        const data = await response.json();
        const voices = Array.isArray(data) ? data : (data.voices || data.chats || []);
        el.innerHTML = voices.length ? voices.map(chatVoiceOptionHtml).join('') : '<option value="">No voices</option>';
    } catch (e) {
        el.innerHTML = '<option value="">Error loading</option>';
    }
}

function toggleKiloPromo(providerSelectId, containerSelector) {
    const providerEl = document.getElementById(providerSelectId);
    if (!providerEl) return;
    const hasKilo = Array.from(providerEl.options).some(o => o.value.toLowerCase() === 'kilocode');
    const container = providerEl.closest(containerSelector || '.empty-state-form, .modal-body');
    if (!container) return;
    const kiloWrap = container.querySelector('.empty-state-kilo-wrap');
    const keyHint = container.querySelector('.empty-state-key-hint-wrap');
    if (kiloWrap) kiloWrap.style.display = hasKilo ? 'none' : '';
    if (keyHint) keyHint.style.display = '';
}

