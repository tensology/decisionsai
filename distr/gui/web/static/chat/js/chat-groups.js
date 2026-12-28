/* Group chats: several agents and the owner in one thread. Replies stream per agent
 * (several at once); read-aloud plays one agent at a time in its own voice. */
(function () {
    const API = '/api';
    const state = {
        groups: [],
        openId: null,
        openMembers: [],
        mentionIdx: 0,
        mentionRange: null,
        streaming: false,
        activeStreamGroupId: null,
        abortController: null,
        loadSeq: 0,
        skins: null,
        speak: localStorage.getItem('decisions.groupSpeak') === '1',
        editId: null,
        contextMenuGroupId: null,
        lastListSig: '',
        rendered: 0,
        currentAudio: null,
        currentAudioUrl: null,
    };
    const $ = id => document.getElementById(id);
    const els = {};

    function esc(text) {
        const div = document.createElement('div');
        div.textContent = text == null ? '' : String(text);
        return div.innerHTML;
    }

    async function skins() {
        if (state.skins) return state.skins;
        try {
            const res = await fetch('/api/skins');
            state.skins = res.ok ? ((await res.json()).skins || []) : [];
        } catch (_) { state.skins = []; }
        return state.skins;
    }

    function avatar(name, skinName, cls = 'group-avatar') {
        const span = document.createElement('span');
        span.className = cls;
        span.setAttribute('aria-hidden', 'true');
        span.textContent = (name || 'A').slice(0, 1);
        const skin = (state.skins || []).find(s => s.folder_name === skinName);
        const file = skin && (skin.preview_image || skin.idle_animation);
        if (file) {
            const img = document.createElement('img');
            const thumb = String(file).toLowerCase().endsWith('.webm') ? '?thumb=1' : '';
            img.src = `/api/skins/${encodeURIComponent(skin.folder_name)}/preview/${encodeURIComponent(file)}${thumb}`;
            img.alt = '';
            img.addEventListener('error', () => img.remove());
            span.append(img);
        }
        return span;
    }

    // ---- sidebar list --------------------------------------------------
    async function refresh() {
        try {
            const res = await fetch(`${API}/groups`);
            if (!res.ok) return;
            state.groups = (await res.json()).groups || [];
        } catch (_) { return; }
        await skins();
        renderList();
        if (state.openId && !state.streaming) refreshOpenQuietly();
    }

    function renderList() {
        const sig = JSON.stringify({
            openId: state.openId,
            skinsCount: (state.skins || []).length,
            groups: state.groups.map(g => [
                g.id,
                g.title,
                g.latest_message || '',
                (g.members || []).map(m => [m.id, m.name, m.skin_name]),
            ]),
        });
        if (sig === state.lastListSig && els.list.children.length) return;
        state.lastListSig = sig;
        const prevScrollTop = els.list.scrollTop;
        els.list.replaceChildren();
        if (!state.groups.length) {
            const empty = document.createElement('div');
            empty.className = 'group-list-empty';
            empty.textContent = 'No groups yet';
            els.list.append(empty);
            return;
        }
        for (const group of state.groups) {
            const row = document.createElement('div');
            row.className = 'chat-item group-item' + (group.id === state.openId ? ' active' : '');
            row.setAttribute('role', 'option');
            row.setAttribute('aria-selected', group.id === state.openId ? 'true' : 'false');
            row.setAttribute('tabindex', '0');
            row.dataset.groupId = String(group.id);
            const stack = document.createElement('span');
            stack.className = 'group-avatar-stack';
            (group.members || []).slice(0, 3).forEach(m => stack.append(avatar(m.name, m.skin_name)));
            const wrap = document.createElement('span');
            wrap.className = 'chat-item-title-wrap';
            wrap.innerHTML = `<span class="chat-item-title">${esc(group.title)}</span><span class="chat-item-preview">${esc(group.latest_message || 'No messages yet')}</span>`;
            row.append(stack, wrap);
            row.addEventListener('click', () => open(group.id));
            row.addEventListener('keydown', e => {
                if (e.key === 'Enter' || e.key === ' ') {
                    e.preventDefault();
                    open(group.id);
                }
            });
            row.addEventListener('contextmenu', e => {
                e.preventDefault();
                e.stopPropagation();
                showGroupContextMenu(e, group);
            });
            els.list.append(row);
        }
        els.list.scrollTop = prevScrollTop;
    }

    function showGroupContextMenu(e, group) {
        if (!els.contextMenu || !group) return;
        const chatMenu = $('chatContextMenu');
        if (chatMenu) {
            chatMenu.style.display = 'none';
            chatMenu.removeAttribute('data-chat-id');
        }
        state.contextMenuGroupId = group.id;
        els.contextMenu.setAttribute('data-group-id', String(group.id));
        els.contextMenu.style.display = 'block';
        const rect = els.contextMenu.getBoundingClientRect();
        const x = Number.isFinite(e?.clientX) ? e.clientX : 16;
        const y = Number.isFinite(e?.clientY) ? e.clientY : 16;
        els.contextMenu.style.left = Math.max(8, Math.min(x, window.innerWidth - rect.width - 8)) + 'px';
        els.contextMenu.style.top = Math.max(8, Math.min(y, window.innerHeight - rect.height - 8)) + 'px';
    }

    function hideGroupContextMenu() {
        state.contextMenuGroupId = null;
        if (!els.contextMenu) return;
        els.contextMenu.style.display = 'none';
        els.contextMenu.removeAttribute('data-group-id');
    }

    async function removeGroup(group) {
        if (!group) return;
        const ok = await window.DecisionsAPI.confirm({
            title: 'Remove group',
            message: `Remove “${group.title}” from the sidebar? The agents are not affected.`,
            confirmLabel: 'Remove',
            danger: true,
        });
        if (!ok) return;
        const res = await fetch(`${API}/groups/${group.id}`, { method: 'DELETE' });
        if (!res.ok) {
            notice('Could not remove group.');
            return;
        }
        if (state.openId === group.id) close();
        refresh();
    }

    // ---- streaming / speech control ------------------------------------
    function setStreamingUi(streaming) {
        state.streaming = Boolean(streaming);
        if (els.stop) els.stop.hidden = !state.streaming;
        if (els.send) {
            els.send.hidden = state.streaming;
            els.send.disabled = state.streaming || !els.input.value.trim();
        }
    }

    function abortStream() {
        if (state.abortController) {
            state.abortController.abort();
            state.abortController = null;
        }
        state.activeStreamGroupId = null;
        setStreamingUi(false);
    }

    function stopSpeech() {
        speechQueue.length = 0;
        speaking = false;
        if (state.currentAudio) {
            try { state.currentAudio.pause(); } catch (_) {}
            state.currentAudio = null;
        }
        if (state.currentAudioUrl) {
            try { URL.revokeObjectURL(state.currentAudioUrl); } catch (_) {}
            state.currentAudioUrl = null;
        }
    }

    // ---- open / close ---------------------------------------------------
    async function open(groupId) {
        if (state.openId !== groupId) {
            abortStream();
            stopSpeech();
        }
        closeMentions();
        state.openId = groupId;
        if (typeof window.cancelPendingChatSelect === 'function') window.cancelPendingChatSelect();
        document.body.classList.add('group-mode');
        els.view.hidden = false;
        document.querySelectorAll('#chatList .chat-item.active').forEach(el => el.classList.remove('active'));
        renderList();
        await load();
        els.input.focus();
    }

    function close() {
        abortStream();
        stopSpeech();
        closeMentions();
        state.openId = null;
        state.openMembers = [];
        document.body.classList.remove('group-mode');
        els.view.hidden = true;
        renderList();
    }

    function renderMembersHeader(data) {
        state.openMembers = Array.isArray(data.members) ? data.members : [];
        els.title.textContent = data.title || 'Group';
        els.members.replaceChildren(...state.openMembers.map(m => {
            const chip = document.createElement('span');
            chip.className = 'group-member' + (m.is_orchestrator ? ' is-orchestrator' : '');
            chip.title = m.is_orchestrator ? `${m.name} (orchestrator)` : m.name;
            chip.append(avatar(m.name, m.skin_name, 'group-avatar group-avatar--sm'), document.createTextNode(m.name));
            return chip;
        }));
    }

    function renderGroupMessages(messages, { scrollToBottom = true } = {}) {
        els.messages.replaceChildren();
        if (!messages || !messages.length) {
            const empty = document.createElement('p');
            empty.className = 'group-empty-state';
            empty.textContent = 'Start the conversation below. Use @name to ask a specific agent, or @all to ask everyone.';
            els.messages.append(empty);
            state.rendered = 0;
            return;
        }
        messages.forEach(addMessage);
        state.rendered = messages.length;
        if (scrollToBottom) scroll();
    }

    async function load() {
        const targetId = state.openId;
        if (!targetId) return;
        const seq = ++state.loadSeq;
        try {
            const res = await fetch(`${API}/groups/${targetId}`);
            if (!res.ok) {
                if (res.status === 404 && state.openId === targetId) close();
                return;
            }
            const data = await res.json();
            await skins();
            if (seq !== state.loadSeq || state.openId !== targetId) return;
            renderMembersHeader(data);
            renderGroupMessages(data.messages || [], { scrollToBottom: true });
        } catch (_) {
            if (seq === state.loadSeq && state.openId === targetId) {
                notice('Could not load group messages.');
            }
        }
    }

    async function refreshOpenQuietly() {
        const targetId = state.openId;
        if (!targetId || state.streaming) return;
        const seq = ++state.loadSeq;
        try {
            const res = await fetch(`${API}/groups/${targetId}`);
            if (!res.ok || seq !== state.loadSeq || state.openId !== targetId || state.streaming) return;
            const data = await res.json();
            if (seq !== state.loadSeq || state.openId !== targetId || state.streaming) return;
            renderMembersHeader(data);
            const nearBottom = (els.messages.scrollHeight - els.messages.scrollTop - els.messages.clientHeight) < 80;
            const msgs = data.messages || [];
            if (msgs.length !== state.rendered) {
                renderGroupMessages(msgs, { scrollToBottom: nearBottom });
            }
        } catch (_) { /* next poll */ }
    }

    // ---- messages -------------------------------------------------------
    function format(text) {
        return typeof window.formatMessage === 'function' ? window.formatMessage(text) : esc(text).replace(/\n/g, '<br>');
    }

    function removeEmptyHint() {
        els.messages.querySelector('.group-empty-state')?.remove();
    }

    function addMessage(msg) {
        removeEmptyHint();
        const row = document.createElement('div');
        const isUser = msg.role === 'user';
        row.className = `message ${isUser ? 'user' : 'assistant'} group-message` + (msg.error ? ' group-message--error' : '');
        if (!isUser) {
            row.dataset.agentId = String(msg.agent_id || '');
            row.append(avatar(msg.agent_name, msg.skin_name, 'group-avatar group-avatar--msg'));
        }
        const content = document.createElement('div');
        content.className = 'message-content';
        content.innerHTML = (isUser ? '' : `<span class="group-message-name">${esc(msg.agent_name)}</span>`) +
            `<div class="message-text">${format(msg.content || '')}</div>`;
        row.append(content);
        els.messages.append(row);
        return row;
    }

    function notice(text) {
        removeEmptyHint();
        const p = document.createElement('p');
        p.className = 'group-notice';
        p.textContent = text;
        els.messages.append(p);
        scroll();
    }

    function scroll() { els.messages.scrollTop = els.messages.scrollHeight; }

    async function send() {
        const text = els.input.value.trim();
        const targetGroupId = state.openId;
        if (!text || state.streaming || !targetGroupId) return;
        closeMentions();
        els.input.value = '';
        autosize();
        const controller = new AbortController();
        state.abortController = controller;
        state.activeStreamGroupId = targetGroupId;
        setStreamingUi(true);
        const live = new Map();   // agent_id -> {row, text}
        let accepted = false;
        try {
            const res = await fetch(`${API}/groups/${targetGroupId}/messages`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ message: text }),
                signal: controller.signal,
            });
            if (!res.ok || !res.body) {
                const data = await res.json().catch(() => ({}));
                throw new Error(data.detail || 'The group could not answer.');
            }
            const reader = res.body.getReader();
            const decoder = new TextDecoder();
            let buffer = '';
            const processLine = rawLine => {
                const line = rawLine.trim();
                if (!line) return;
                let event;
                try {
                    event = JSON.parse(line);
                } catch (_) {
                    return;
                }
                if (state.openId !== targetGroupId || state.activeStreamGroupId !== targetGroupId) return;
                if (event.type === 'message') accepted = true;
                handle(event, live);
            };
            for (;;) {
                const { value, done } = await reader.read();
                if (done) break;
                buffer += decoder.decode(value, { stream: true });
                let nl;
                while ((nl = buffer.indexOf('\n')) >= 0) {
                    const line = buffer.slice(0, nl);
                    buffer = buffer.slice(nl + 1);
                    processLine(line);
                }
            }
            buffer += decoder.decode();
            if (buffer.trim()) processLine(buffer);
        } catch (error) {
            if (error && error.name === 'AbortError') {
                for (const item of live.values()) {
                    item.row.classList.remove('group-message--typing');
                    item.row.querySelector('.group-tool-status')?.remove();
                }
                if (state.openId === targetGroupId) notice('Stopped.');
            } else {
                if (!accepted && state.openId === targetGroupId && !els.input.value.trim()) {
                    els.input.value = text;
                    autosize();
                }
                if (state.openId === targetGroupId) notice(error.message || 'The group could not answer.');
            }
        } finally {
            if (state.abortController === controller) {
                state.abortController = null;
                state.activeStreamGroupId = null;
                setStreamingUi(false);
            }
            refresh();
        }
    }

    function handle(event, live) {
        if (event.type === 'message') {
            addMessage(event);
            state.rendered += 1;
        } else if (event.type === 'start') {
            const row = addMessage({ role: 'agent', agent_id: event.agent_id, agent_name: event.agent_name, skin_name: event.skin_name, content: '' });
            row.classList.add('group-message--typing');
            live.set(event.agent_id, { row, text: '' });
        } else if (event.type === 'tool_progress') {
            const item = live.get(event.agent_id);
            if (item) {
                let status = item.row.querySelector('.group-tool-status');
                if (!status) {
                    status = document.createElement('div');
                    status.className = 'group-tool-status';
                    const textEl = item.row.querySelector('.message-text');
                    if (textEl && textEl.parentNode) textEl.parentNode.insertBefore(status, textEl);
                }
                status.textContent = `Using ${event.tool || 'tool'}…`;
            }
        } else if (event.type === 'reset_stream') {
            const item = live.get(event.agent_id);
            if (item) {
                item.text = '';
                item.row.classList.add('group-message--typing');
                item.row.querySelector('.message-text').textContent = '';
            }
        } else if (event.type === 'token') {
            const item = live.get(event.agent_id);
            if (!item) return;
            item.text += event.text;
            item.row.classList.remove('group-message--typing');
            item.row.querySelector('.message-text').textContent = item.text;
        } else if (event.type === 'done') {
            const item = live.get(event.agent_id);
            if (item) {
                item.row.classList.remove('group-message--typing');
                item.row.querySelector('.group-tool-status')?.remove();
                item.row.classList.toggle('group-message--error', Boolean(event.error));
                item.row.querySelector('.message-text').innerHTML = format(event.content);
                live.delete(event.agent_id);
            } else {
                addMessage({
                    role: 'agent',
                    agent_id: event.agent_id,
                    agent_name: event.agent_name,
                    skin_name: event.skin_name,
                    content: event.content,
                    error: event.error,
                });
            }
            state.rendered += 1;
            if (state.speak && !event.error) speak(event);
        } else if (event.type === 'cancelled') {
            for (const item of live.values()) {
                item.row.classList.remove('group-message--typing');
                item.row.querySelector('.group-tool-status')?.remove();
                if (!item.text.trim()) item.row.remove();
            }
            live.clear();
            notice('Stopped.');
        } else if (event.type === 'capped') {
            const msg = event.reason === 'time_budget'
                ? 'Paused because the group turn reached its time limit. Send another message to continue.'
                : `Paused after ${event.limit} agent replies. Send another message to continue.`;
            notice(msg);
        } else if (event.type === 'error') {
            notice(event.message);
        }
        scroll();
    }

    // ---- read aloud: one agent at a time, each in its own voice ---------
    const speechQueue = [];
    let speaking = false;
    function speak(reply) {
        speechQueue.push(reply);
        if (!speaking) nextSpeech();
    }
    async function nextSpeech() {
        const reply = speechQueue.shift();
        if (!reply) { speaking = false; return; }
        speaking = true;
        try {
            const res = await fetch(`${API}/agent-conversations/tts/generate`, {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ text: reply.content, provider: reply.voice_provider || null, voice: reply.voice_model || null })
            });
            if (!res.ok) throw new Error('tts');
            const url = URL.createObjectURL(await res.blob());
            const audio = new Audio(url);
            state.currentAudio = audio;
            state.currentAudioUrl = url;
            const cleanup = () => {
                if (state.currentAudio === audio) state.currentAudio = null;
                if (state.currentAudioUrl === url) state.currentAudioUrl = null;
                URL.revokeObjectURL(url);
                nextSpeech();
            };
            audio.addEventListener('ended', cleanup);
            audio.addEventListener('error', cleanup);
            await audio.play();
        } catch (_) { nextSpeech(); }
    }

    // ---- create / edit members -----------------------------------------
    async function openPicker(editGroup) {
        state.editId = editGroup ? editGroup.id : null;
        $('newGroupTitle').textContent = editGroup ? 'Edit group' : 'New group';
        $('newGroupSave').textContent = editGroup ? 'Save' : 'Create group';
        $('newGroupName').closest('.form-group').hidden = false;
        $('newGroupName').value = editGroup ? (editGroup.title || '') : '';
        $('newGroupError').hidden = true;
        const res = await fetch(`${API}/agents`);
        const agents = res.ok ? ((await res.json()).agents || []) : [];
        await skins();
        const chosen = new Set((editGroup ? editGroup.members : []).map(m => m.id));
        const box = $('newGroupAgents');
        if (!agents.length) {
            const empty = document.createElement('p');
            empty.className = 'group-notice';
            empty.textContent = 'No agents yet. Create an agent first.';
            box.replaceChildren(empty);
            $('newGroupSave').disabled = true;
        } else {
            $('newGroupSave').disabled = false;
            box.replaceChildren(...agents.map(agent => {
                const label = document.createElement('label');
                label.className = 'group-agent-pick';
                const input = document.createElement('input');
                input.type = 'checkbox';
                input.value = String(agent.id);
                input.checked = chosen.has(agent.id);
                label.append(input, avatar(agent.name, agent.skin_name, 'group-avatar group-avatar--sm'), document.createTextNode(agent.name));
                return label;
            }));
        }
        $('newGroupModal').style.display = 'flex';
        setTimeout(() => $('newGroupName')?.focus(), 0);
    }

    function closePicker() { $('newGroupModal').style.display = 'none'; }

    async function savePicker() {
        const ids = Array.from($('newGroupAgents').querySelectorAll('input:checked')).map(i => Number(i.value));
        const error = $('newGroupError');
        if (!ids.length) { error.textContent = 'Choose at least one agent.'; error.hidden = false; return; }
        const editing = state.editId;
        const title = $('newGroupName').value.trim();
        const res = await fetch(editing ? `${API}/groups/${editing}` : `${API}/groups`, {
            method: editing ? 'PATCH' : 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(editing ? { title, agent_ids: ids } : { agent_ids: ids, title }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) { error.textContent = data.detail || 'Could not save the group.'; error.hidden = false; return; }
        closePicker();
        await refresh();
        open(data.group.id);
    }

    function closeMentions() {
        if (els.mentionMenu) els.mentionMenu.hidden = true;
        state.mentionRange = null;
        state.mentionIdx = 0;
    }

    function insertMention(member) {
        if (!member || !state.mentionRange) return;
        const val = els.input.value;
        const { start, end } = state.mentionRange;
        const tag = `@${member.name} `;
        els.input.value = val.slice(0, start) + tag + val.slice(end);
        const caret = start + tag.length;
        els.input.focus();
        els.input.setSelectionRange(caret, caret);
        closeMentions();
        autosize();
        els.send.disabled = state.streaming || !els.input.value.trim();
    }

    function updateMentions() {
        if (!els.mentionMenu || !state.openMembers.length) { closeMentions(); return; }
        const caret = els.input.selectionStart ?? els.input.value.length;
        const before = els.input.value.slice(0, caret);
        const match = before.match(/(?:^|\s)(@([^\s@]*))$/);
        if (!match) { closeMentions(); return; }
        const prefix = (match[2] || '').toLowerCase();
        const candidates = [...state.openMembers];
        if (state.openMembers.length > 1) {
            candidates.push({ id: 'all', name: 'all', is_all: true });
        }
        const matches = candidates.filter(m => String(m.name || '').toLowerCase().includes(prefix));
        if (!matches.length) { closeMentions(); return; }
        const start = caret - match[1].length;
        state.mentionRange = { start, end: caret, matches };
        state.mentionIdx = Math.min(state.mentionIdx, matches.length - 1);
        els.mentionMenu.replaceChildren(...matches.map((m, idx) => {
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'group-mention-option' + (idx === state.mentionIdx ? ' is-selected' : '');
            btn.setAttribute('role', 'option');
            btn.setAttribute('aria-selected', idx === state.mentionIdx ? 'true' : 'false');
            if (m.is_all) {
                const badge = document.createElement('span');
                badge.className = 'group-avatar group-avatar--sm';
                badge.setAttribute('aria-hidden', 'true');
                badge.textContent = '@';
                btn.append(badge, document.createTextNode('all'));
                const tag = document.createElement('span');
                tag.className = 'group-mention-tag';
                tag.textContent = 'Everyone';
                btn.append(tag);
            } else {
                btn.append(avatar(m.name, m.skin_name, 'group-avatar group-avatar--sm'), document.createTextNode(m.name));
                if (m.is_orchestrator) {
                    const tag = document.createElement('span');
                    tag.className = 'group-mention-tag';
                    tag.textContent = 'Orchestrator';
                    btn.append(tag);
                }
            }
            btn.addEventListener('mousedown', e => { e.preventDefault(); insertMention(m); });
            return btn;
        }));
        els.mentionMenu.hidden = false;
    }

    function autosize() {
        els.input.style.height = 'auto';
        els.input.style.height = Math.min(els.input.scrollHeight, 200) + 'px';
    }

    function init() {
        Object.assign(els, {
            list: $('groupList'),
            view: $('groupView'),
            title: $('groupViewTitle'),
            members: $('groupViewMembers'),
            messages: $('groupMessages'),
            input: $('groupInput'),
            send: $('groupSendButton'),
            stop: $('groupStopButton'),
            speaker: $('groupSpeakerToggle'),
            del: $('groupDeleteBtn'),
            back: $('groupBackBtn'),
            contextMenu: $('groupContextMenu'),
        });
        if (!els.list || !els.view) return;
        if (els.contextMenu) {
            document.addEventListener('click', hideGroupContextMenu);
            document.addEventListener('contextmenu', e => {
                if (!e.target.closest('.group-item')) hideGroupContextMenu();
            });
            for (const type of ['wheel', 'touchmove']) {
                document.addEventListener(type, e => {
                    if (!els.contextMenu.contains(e.target)) hideGroupContextMenu();
                }, { passive: true });
            }
            window.addEventListener('resize', hideGroupContextMenu);
            window.addEventListener('blur', hideGroupContextMenu);
            els.contextMenu.addEventListener('click', e => e.stopPropagation());
            document.addEventListener('keydown', e => {
                if (els.contextMenu.style.display !== 'block') return;
                if (e.key === 'Escape' || e.key === 'Tab') {
                    hideGroupContextMenu();
                    if (e.key === 'Escape') e.preventDefault();
                } else if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
                    e.preventDefault();
                    const items = [...els.contextMenu.querySelectorAll('[role="menuitem"]')];
                    if (!items.length) return;
                    const index = items.indexOf(document.activeElement);
                    const next = index < 0 ? (e.key === 'ArrowDown' ? 0 : items.length - 1)
                        : (index + (e.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length;
                    items[next].focus();
                }
            });
            els.contextMenu.querySelectorAll('.chat-context-menu-item').forEach(btn => {
                btn.addEventListener('click', e => {
                    e.preventDefault();
                    e.stopPropagation();
                    const action = btn.getAttribute('data-action');
                    const idStr = els.contextMenu.getAttribute('data-group-id');
                    const id = idStr ? parseInt(idStr, 10) : null;
                    hideGroupContextMenu();
                    if (id == null || Number.isNaN(id)) return;
                    const group = state.groups.find(g => g.id === id);
                    if (!group) return;
                    if (action === 'open') open(group.id);
                    else if (action === 'edit') openPicker(group);
                    else if (action === 'remove') removeGroup(group);
                });
            });
        }
        const wrapper = els.input?.closest('.input-wrapper');
        if (wrapper && !$('groupMentionMenu')) {
            const menu = document.createElement('div');
            menu.id = 'groupMentionMenu';
            menu.className = 'group-mention-menu';
            menu.hidden = true;
            menu.setAttribute('role', 'listbox');
            menu.setAttribute('aria-label', 'Mention group member');
            wrapper.appendChild(menu);
            els.mentionMenu = menu;
        } else {
            els.mentionMenu = $('groupMentionMenu');
        }
        $('newGroupBtn').addEventListener('click', () => openPicker(null));
        $('groupAddMemberBtn').addEventListener('click', () => {
            const group = state.groups.find(g => g.id === state.openId);
            if (group) openPicker(group);
        });
        if (els.del) {
            els.del.addEventListener('click', () => {
                const group = state.groups.find(g => g.id === state.openId);
                if (group) removeGroup(group);
            });
        }
        if (els.back) {
            els.back.addEventListener('click', () => {
                if (typeof window.cancelPendingChatSelect === 'function') window.cancelPendingChatSelect();
                close();
                document.body.classList.remove('chat-has-active-thread');
            });
        }
        if (els.stop) els.stop.addEventListener('click', abortStream);
        $('newGroupClose').addEventListener('click', closePicker);
        $('newGroupCancel').addEventListener('click', closePicker);
        $('newGroupSave').addEventListener('click', savePicker);
        $('newGroupName')?.addEventListener('keydown', e => {
            if (e.key === 'Enter') { e.preventDefault(); savePicker(); }
            if (e.key === 'Escape') { e.preventDefault(); closePicker(); }
        });
        $('newGroupModal')?.addEventListener('keydown', e => {
            if (e.key === 'Escape') { e.preventDefault(); closePicker(); }
        });
        els.input.addEventListener('input', () => {
            autosize();
            updateMentions();
            els.send.disabled = state.streaming || !els.input.value.trim();
        });
        els.input.addEventListener('blur', () => {
            setTimeout(() => {
                if (document.activeElement !== els.input) closeMentions();
            }, 120);
        });
        els.input.addEventListener('keydown', e => {
            if (els.mentionMenu && !els.mentionMenu.hidden && state.mentionRange?.matches?.length) {
                const count = state.mentionRange.matches.length;
                if (e.key === 'ArrowDown') {
                    e.preventDefault();
                    state.mentionIdx = (state.mentionIdx + 1) % count;
                    updateMentions();
                    return;
                }
                if (e.key === 'ArrowUp') {
                    e.preventDefault();
                    state.mentionIdx = (state.mentionIdx - 1 + count) % count;
                    updateMentions();
                    return;
                }
                if (e.key === 'Enter' || e.key === 'Tab') {
                    e.preventDefault();
                    insertMention(state.mentionRange.matches[state.mentionIdx]);
                    return;
                }
                if (e.key === 'Escape') {
                    e.preventDefault();
                    closeMentions();
                    return;
                }
            }
            if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send(); }
        });
        els.send.addEventListener('click', send);
        els.speaker.setAttribute('aria-pressed', state.speak ? 'true' : 'false');
        els.speaker.addEventListener('click', () => {
            state.speak = !state.speak;
            localStorage.setItem('decisions.groupSpeak', state.speak ? '1' : '0');
            els.speaker.setAttribute('aria-pressed', state.speak ? 'true' : 'false');
            if (!state.speak) stopSpeech();
        });
        // Picking an agent (or creating one) leaves the group view.
        const leave = e => { if (state.openId && e.target.closest('.chat-item, #primaryAgentCard, #newChatBtn')) close(); };
        $('chatList')?.addEventListener('click', leave, true);
        $('primaryAgentCard')?.addEventListener('click', leave, true);
        $('newChatBtn')?.addEventListener('click', leave, true);
        refresh();
        window.addEventListener('decisionsai-event', (ev) => {
            const t = ev && ev.detail && ev.detail.type;
            if (
                document.visibilityState === 'visible' &&
                (t === 'chat.groups.updated' || t === 'chat.roster.updated' || t === 'chat.message.received' || t === 'chat.message.sent' || t === 'sse.reconnected')
            ) {
                refresh();
            }
        });
        setInterval(() => {
            if (window.DecisionsAISSE && typeof window.DecisionsAISSE.isConnected === 'function' && window.DecisionsAISSE.isConnected()) {
                return;
            }
            if (document.visibilityState === 'visible') refresh();
        }, 15000);
    }

    window.DecisionsGroups = { refresh, open, close };
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init); else init();
})();
