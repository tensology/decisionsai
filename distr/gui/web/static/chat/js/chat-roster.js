// ---------------------------------------------------------------------------
// Multi-agent roster: primary star, manual order (drag), profile editing and deletion.
// Group chats live in chat-groups.js.
// ---------------------------------------------------------------------------
let agentDragState = null;
let sidebarOrderSaving = false;
let _agentAdvancedBaseline = null;

function agentIdForChat(chatId) {
    const row = chatList && chatList.querySelector(`.chat-item[data-chat-id="${chatId}"]`);
    const id = row && row.dataset.agentId;
    return id ? Number(id) : null;
}

async function makeAgentPrimary(agentId, chatId) {
    try {
        const res = await fetch(`${API_BASE}/agents/${agentId}/primary`, { method: 'POST' });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || 'Could not make this agent primary');
        primaryAgentData = data.primary_agent || primaryAgentData;
        await loadChat(chatId);   // load its chat, context and history into the live runtime
        await loadChats();
    } catch (error) {
        showChatSnackbar(error.message || 'Could not make this agent primary', 'error');
    }
}

// Explicit load = make this agent the primary you're talking to.
async function loadAgentChat(chatId) {
    const agentId = agentIdForChat(chatId);
    if (agentId != null) return makeAgentPrimary(agentId, chatId);
    return loadChat(chatId);
}

function bindAgentDrag(row) {
    row.draggable = true;
    row.setAttribute('aria-keyshortcuts', 'Alt+ArrowUp Alt+ArrowDown');
    row.addEventListener('keydown', (e) => {
        if (e.target !== row || !e.altKey || !['ArrowUp', 'ArrowDown'].includes(e.key)) return;
        e.preventDefault();
        e.stopPropagation();
        const after = e.key === 'ArrowDown';
        const target = after ? row.nextElementSibling : row.previousElementSibling;
        if (target?.matches('.chat-item')) void moveSidebarChat(row, target, after);
    });
    row.addEventListener('dragstart', (e) => {
        if (sidebarOrderSaving || e.target.closest('button')) {
            e.preventDefault();
            return;
        }
        agentDragState = row;
        row.classList.add('agent-dragging');
        e.dataTransfer.effectAllowed = 'move';
        e.dataTransfer.setData('application/x-decisions-chat-id', row.dataset.chatId);
    });
    row.addEventListener('dragend', () => {
        row.classList.remove('agent-dragging');
        chatList.querySelectorAll('.drop-before, .drop-after').forEach(el => el.classList.remove('drop-before', 'drop-after'));
        agentDragState = null;
    });
    row.addEventListener('dragover', (e) => {
        if (!agentDragState || row === agentDragState) return;
        e.preventDefault();
        e.dataTransfer.dropEffect = 'move';
        const rect = row.getBoundingClientRect();
        const after = e.clientY > rect.top + rect.height / 2;
        chatList.querySelectorAll('.drop-before, .drop-after').forEach(el => el.classList.remove('drop-before', 'drop-after'));
        row.classList.add(after ? 'drop-after' : 'drop-before');
    });
    row.addEventListener('drop', (e) => {
        if (!agentDragState) return;
        e.preventDefault();
        const dragged = agentDragState;
        const rect = row.getBoundingClientRect();
        const after = e.clientY > rect.top + rect.height / 2;
        agentDragState = null;
        dragged.classList.remove('agent-dragging');
        chatList.querySelectorAll('.drop-before, .drop-after').forEach(el => el.classList.remove('drop-before', 'drop-after'));
        void moveSidebarChat(dragged, row, after);
    });
}

async function moveSidebarChat(dragged, target, after) {
    if (sidebarOrderSaving || dragged === target) return;
    const insertionPoint = after ? target.nextElementSibling : target;
    if (dragged === insertionPoint || dragged.nextElementSibling === insertionPoint) return;
    const previous = [...chatList.children];
    const keepFocus = document.activeElement === dragged;
    sidebarOrderSaving = true;
    ++sidebarLoadSequence;
    chatList.insertBefore(dragged, insertionPoint);
    if (keepFocus) dragged.focus();
    const chatIds = [...chatList.querySelectorAll(':scope > .chat-item')].map(row => Number(row.dataset.chatId));
    try {
        const response = await fetch(`${API_BASE}/agent-conversations/sidebar/order`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ chat_ids: chatIds }),
        });
        if (!response.ok) throw new Error('Could not save the order');
    } catch (error) {
        chatList.append(...previous);
        if (keepFocus) dragged.focus();
        showChatSnackbar(error.message, 'error');
    } finally {
        sidebarOrderSaving = false;
        await loadChats();
    }
}

async function deleteAgent(agentId) {
    const row = chatList.querySelector(`.chat-item[data-agent-id="${agentId}"]`);
    const name = row ? (row.dataset.agentName || 'this agent') : 'this agent';
    const agentCount = chatList ? chatList.querySelectorAll('.chat-item[data-agent-id]').length : 0;
    if (row && row.classList.contains('is-primary-agent') && agentCount <= 1) {
        showChatSnackbar('Cannot delete the last remaining agent.', 'error');
        return false;
    }
    const confirmed = await window.DecisionsAPI.confirm({
        title: 'Delete agent',
        message: `Delete ${name}, its conversations and its memory? This cannot be undone.`,
        confirmLabel: 'Delete agent',
        danger: true,
    });
    if (!confirmed) return false;
    const res = await fetch(`${API_BASE}/agents/${agentId}`, { method: 'DELETE' });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) { showChatSnackbar(data.detail || 'Could not delete the agent', 'error'); return false; }
    const removed = (data.deleted_chat_ids || []).map(Number);
    if (removed.includes(Number(currentChatId))) {
        currentChatId = null;
        if (removed.includes(Number(loadedChatId))) loadedChatId = null;
        chatMessages.innerHTML = '';
        _renderedMessageCount = 0;
    }
    const listData = await loadChats();
    if (currentChatId == null) {
        const next = (listData.chats || []).find(chat => chat.is_primary) || (listData.chats || [])[0];
        if (next) await selectChat(next.id); else showEmptyState();
    }
    if (typeof window.DecisionsGroups?.refresh === 'function') window.DecisionsGroups.refresh();
    return true;
}

function fillAgentAdvanced(chatData) {
    const box = document.getElementById('chatConfigAgent');
    if (!box) return;
    const agentId = chatData && chatData.agent_id != null ? Number(chatData.agent_id) : null;
    box.dataset.agentId = agentId == null ? '' : String(agentId);
    document.getElementById('chatConfigAdvancedTab').hidden = agentId == null;
    const del = document.getElementById('chatConfigDeleteAgent');
    del.hidden = agentId == null;
    del.disabled = true;
    if (agentId == null) { _agentAdvancedBaseline = null; return; }
    const row = chatList.querySelector(`.chat-item[data-agent-id="${agentId}"]`);
    const values = {
        name: chatData.agent_name || '',
        role: chatData.agent_role || '',
    };
    document.getElementById('chatConfigAgentName').value = values.name;
    document.getElementById('chatConfigAgentRole').value = values.role;
    const isPrimary = Boolean(row && row.classList.contains('is-primary-agent'));
    const agentCount = chatList ? chatList.querySelectorAll('.chat-item[data-agent-id]').length : 0;
    const blocked = isPrimary && agentCount <= 1;
    del.disabled = blocked;
    del.title = blocked ? 'Cannot delete the last remaining agent' : '';
    _agentAdvancedBaseline = values;
}

// null = nothing to save, true = saved, false = failed (keep the modal open).
async function saveAgentAdvanced() {
    const box = document.getElementById('chatConfigAgent');
    if (!box?.dataset.agentId || !_agentAdvancedBaseline) return null;
    const current = {
        name: document.getElementById('chatConfigAgentName').value.trim(),
        role: document.getElementById('chatConfigAgentRole').value.trim(),
    };
    const patch = {};
    Object.keys(current).forEach(key => { if (current[key] !== _agentAdvancedBaseline[key]) patch[key] = current[key]; });
    if (!Object.keys(patch).length) return null;
    const res = await fetch(`${API_BASE}/agents/${box.dataset.agentId}`, {
        method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(patch)
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
        if (chatConfigStatus) chatConfigStatus.textContent = data.detail || 'Could not save the agent.';
        return false;
    }
    _agentAdvancedBaseline = current;
    return true;
}
