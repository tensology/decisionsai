// ── Durable multi-stage turn activity ──────────────────────────────────────

function turnIsTerminal(turn) {
    return turn && ['completed', 'failed', 'cancelled'].includes(String(turn.status || '').toLowerCase());
}

function turnHasWorkActivity(turn) {
    const events = Array.isArray(turn?.events) ? turn.events : [];
    return events.some(event => {
        const type = String(event?.event_type || '').toLowerCase();
        const metadata = event?.metadata || {};
        return type.startsWith('tool_')
            || metadata.source === 'workflow'
            || metadata.run_id != null;
    });
}

function turnHasActiveWork(turn) {
    return Boolean(turn && !turnIsTerminal(turn) && turnHasWorkActivity(turn));
}

function canStopActiveWork() {
    return loadedChatId != null && loadedChatId === currentChatId && !chatActivationInFlight
        && currentActiveTurn?.turn_id != null && turnHasActiveWork(currentActiveTurn);
}

function updateTurnStopVisibility(isViewOnly = false) {
    const stop = document.getElementById('turnStopButton');
    if (stop) stop.hidden = isViewOnly || !canStopActiveWork();
}

const ROUTINE_SHELL_TOOLS = new Set(['bash', 'sh', 'zsh', 'shell', 'run_shell', 'shell_command', 'run_terminal_cmd', 'terminal', 'exec', 'exec_command', 'run_command', 'command']);
/** Display-only: routine shell/bash tool steps are hidden from the turn readout (failures shown as one collapsed line). */
function isRoutineShellStep(event) {
    const type = String(event?.event_type || '').toLowerCase();
    if (!type.startsWith('tool_')) return false;
    const name = String(event?.metadata?.tool_name || event?.tool_name || '').toLowerCase().trim();
    return ROUTINE_SHELL_TOOLS.has(name);
}

function isFailedTurnStep(event) {
    return String(event?.event_type || '').toLowerCase() === 'tool_failed' || String(event?.status || '').toLowerCase() === 'failed';
}

function turnEventPhase(event) {
    const type = String(event?.event_type || 'turn_started');
    if (isRoutineShellStep(event) && !isFailedTurnStep(event)) return 'Running commands…';
    if (type === 'acknowledgment' || type === 'turn_started') return 'Preparing';
    if (type === 'tool_started') return event.title || 'Working';
    if (type === 'tool_completed') return 'Continuing';
    if (type === 'tool_failed') return 'Needs attention';
    if (type === 'synthesis_started') return 'Preparing answer';
    if (type === 'turn_steered') return 'Guidance received';
    if (type === 'turn_completed') return 'Completed';
    if (type === 'turn_failed') return 'Failed';
    if (type === 'turn_cancelled') return 'Stopped';
    return 'Working';
}

function turnElapsedLabel(startedAt, completedAt) {
    const start = new Date(normalizeUtcTimestampInput(startedAt) || startedAt).getTime();
    const end = completedAt ? new Date(normalizeUtcTimestampInput(completedAt) || completedAt).getTime() : Date.now();
    if (!Number.isFinite(start) || !Number.isFinite(end)) return '';
    const seconds = Math.max(0, Math.floor((end - start) / 1000));
    if (seconds < 60) return `${seconds}s`;
    const minutes = Math.floor(seconds / 60);
    return `${minutes}m ${String(seconds % 60).padStart(2, '0')}s`;
}

function turnEventStatus(event) {
    const status = String(event?.status || 'running').toLowerCase();
    return ['running', 'completed', 'failed', 'cancelled', 'skipped', 'passed'].includes(status) ? status : 'running';
}

function turnEventStepHtml(event, turnStatus = '') {
    const rawStatus = turnEventStatus(event);
    const terminalStatus = String(turnStatus || '').toLowerCase();
    const status = rawStatus === 'running' && ['completed', 'failed', 'cancelled'].includes(terminalStatus)
        ? terminalStatus
        : rawStatus;
    const summary = String(event?.summary || '').trim();
    const detail = String(event?.detail || '').trim();
    const shellFailure = isRoutineShellStep(event) && status === 'failed';
    const title = shellFailure ? 'Command failed' : String(event?.title || turnEventPhase(event)).trim();
    const icon = status === 'running'
        ? '<span class="turn-step-spinner" aria-hidden="true"></span>'
        : status === 'failed'
            ? '<span class="turn-step-mark turn-step-mark--failed" aria-hidden="true">!</span>'
            : status === 'cancelled'
                ? '<span class="turn-step-mark" aria-hidden="true">■</span>'
                : '<span class="turn-step-mark turn-step-mark--complete" aria-hidden="true">✓</span>';
    return `
        <details class="turn-step turn-step--${status}" data-turn-event-id="${escapeHtml(event.event_id || '')}">
            <summary>${icon}<span class="turn-step-title">${escapeHtml(title)}</span><span class="turn-step-time">${escapeHtml(_formatTimestamp(event.timestamp))}</span></summary>
            ${summary && summary !== title ? `<div class="turn-step-summary">${formatMessage(summary)}</div>` : ''}
            ${detail && detail !== summary ? `<div class="turn-step-detail">${formatMessage(detail)}</div>` : ''}
        </details>`;
}

function createTurnPanel(turn) {
    const events = Array.isArray(turn?.events) ? turn.events : [];
    const ack = events.find(event => event.event_type === 'acknowledgment');
    const latest = events[events.length - 1] || {};
    const visibleSteps = events.filter(event => !['turn_started', 'acknowledgment', 'pre_tool_message', 'turn_completed'].includes(event.event_type)
        && (!isRoutineShellStep(event) || isFailedTurnStep(event)));
    const panel = document.createElement('section');
    panel.className = `turn-panel turn-panel--${escapeHtml(turn.status || 'running')}`;
    panel.id = `turnPanel-${Number(turn.turn_id)}`;
    panel.dataset.turnId = String(turn.turn_id);
    panel.dataset.lastSequence = String(turn.last_sequence || 0);
    panel.dataset.startedAt = turn.started_at || '';
    panel.dataset.completedAt = turn.completed_at || '';
    panel.setAttribute('aria-label', 'Agent activity');
    panel.innerHTML = `
        <div class="turn-panel-head">
            <div class="turn-panel-copy">
                <span class="turn-panel-kicker">${turnIsTerminal(turn) ? 'Activity' : 'Working'}</span>
                <strong class="turn-panel-ack">${escapeHtml(ack?.summary || ack?.title || 'Preparing your response…')}</strong>
            </div>
            <div class="turn-panel-state">
                <span class="turn-panel-phase">${escapeHtml(turnEventPhase(latest))}</span>
                <span class="turn-panel-elapsed">${escapeHtml(turnElapsedLabel(turn.started_at, turn.completed_at))}</span>
            </div>
        </div>
        <details class="turn-panel-details"${visibleSteps.some(event => event.status === 'failed' && !isRoutineShellStep(event)) ? ' open' : ''}>
            <summary><span>${visibleSteps.length} step${visibleSteps.length === 1 ? '' : 's'}</span><span class="turn-panel-chevron" aria-hidden="true">⌄</span></summary>
            <div class="turn-step-list">${visibleSteps.map(event => turnEventStepHtml(event, turn.status)).join('')}</div>
        </details>
        <span class="sr-only turn-panel-announcement" aria-live="polite"></span>`;
    return panel;
}

function insertTurnPanel(panel, turnId) {
    if (!chatMessages || !panel) return;
    const anchor = [...chatMessages.querySelectorAll(`[data-turn-chat-id="${Number(turnId)}"]`)]
        .find(node => node.classList.contains('user'));
    if (anchor && anchor.parentNode === chatMessages) {
        insertDomNodeAfter(panel, anchor);
        return;
    }
    // No user row (compacted/stale): keep a live running turn next to the
    // in-flight bubble. Never append under the last message — that became the
    // orange composer "footer line" on refresh.
    if (!panel.classList.contains('turn-panel--running')) return;
    const liveAnchor = document.getElementById('streamingAssistantActivity')
        || document.getElementById('streamingAssistantMessage')
        || document.getElementById('typingIndicator');
    if (liveAnchor && liveAnchor.parentNode === chatMessages) {
        chatMessages.insertBefore(panel, liveAnchor);
    }
}

function syncTurnPreToolMessages(turn, panel) {
    if (!chatMessages || !turn || turn.turn_id == null) return;
    const turnId = Number(turn.turn_id);
    [...chatMessages.querySelectorAll(`.message.pre-tool-message[data-pre-tool-turn-id="${turnId}"]`)]
        .forEach(node => node.remove());
    const events = (Array.isArray(turn.events) ? turn.events : []).filter(
        ev => ev && ev.event_type === 'pre_tool_message' && String(ev.summary || '').trim()
    );
    if (!events.length) return;
    const userAnchor = [...chatMessages.querySelectorAll(`[data-turn-chat-id="${turnId}"]`)]
        .find(node => node.classList.contains('user'));
    let insertAfter = userAnchor && userAnchor.parentNode === chatMessages ? userAnchor : null;
    events.forEach(ev => {
        const bubble = createMessageElement({
            role: 'assistant',
            content: String(ev.summary || '').trim(),
            timestamp: ev.timestamp || turn.started_at,
            chat_row_id: turnId,
        });
        bubble.classList.add('pre-tool-message');
        bubble.dataset.preToolTurnId = String(turnId);
        bubble.dataset.preToolEventId = String(ev.event_id || '');
        if (panel && panel.parentNode === chatMessages) {
            chatMessages.insertBefore(bubble, panel);
        } else if (insertAfter) {
            insertDomNodeAfter(bubble, insertAfter);
            insertAfter = bubble;
        }
    });
}

function upsertTurnPanel(turn) {
    if (!turn || turn.turn_id == null || !chatMessages) return;
    const prior = document.getElementById(`turnPanel-${Number(turn.turn_id)}`);
    if (!turnHasWorkActivity(turn)) {
        if (prior) prior.remove();
        syncTurnPreToolMessages(turn, null);
        return;
    }
    const replacement = createTurnPanel(turn);
    if (prior) {
        const priorDetails = prior.querySelector('.turn-panel-details');
        const replacementDetails = replacement.querySelector('.turn-panel-details');
        if (priorDetails?.open && replacementDetails) replacementDetails.open = true;
        const openSteps = new Set(
            [...prior.querySelectorAll('.turn-step[open]')]
                .map(step => step.dataset.turnEventId)
                .filter(Boolean)
        );
        replacement.querySelectorAll('.turn-step').forEach(step => {
            if (openSteps.has(step.dataset.turnEventId)) step.open = true;
        });
        prior.remove();
    }
    insertTurnPanel(replacement, turn.turn_id);
    syncTurnPreToolMessages(turn, replacement);
    // Durable activity supersedes legacy tool/workflow cards for the same turn.
    [...chatMessages.querySelectorAll(`.message.activity[data-turn-chat-id="${Number(turn.turn_id)}"]`)]
        .forEach(node => node.remove());
}

function updateTurnComposerState() {
    const active = turnHasActiveWork(currentActiveTurn);
    updateTurnStopVisibility();
    if (messageInput && loadedChatId === currentChatId && !chatActivationInFlight) {
        messageInput.disabled = false;
        const agentName = currentChatSettings?.agent_name || document.querySelector(`.chat-item[data-chat-id="${currentChatId}"]`)?.dataset.agentName;
        messageInput.placeholder = active ? 'Steer…' : (agentName ? `Message ${agentName}` : 'Send message…');
    } else if (messageInput && chatActivationInFlight) {
        messageInput.disabled = true;
        messageInput.placeholder = 'Loading agent…';
    }
    if (sendButton) {
        sendButton.title = active ? 'Steer active work' : 'Send';
        sendButton.setAttribute('aria-label', active ? 'Steer active work' : 'Send message');
        sendButton.disabled = chatActivationInFlight || loadedChatId !== currentChatId || !messageInput.value.trim();
    }
}

function scheduleTurnElapsedUpdates() {
    if (turnElapsedTimer) clearInterval(turnElapsedTimer);
    turnElapsedTimer = null;
    if (!turnHasActiveWork(currentActiveTurn)) return;
    turnElapsedTimer = setInterval(() => {
        document.querySelectorAll('.turn-panel:not(.turn-panel--completed):not(.turn-panel--failed):not(.turn-panel--cancelled)').forEach(panel => {
            const elapsed = panel.querySelector('.turn-panel-elapsed');
            if (elapsed) elapsed.textContent = turnElapsedLabel(panel.dataset.startedAt, panel.dataset.completedAt);
        });
    }, 1000);
}

function renderTurnState(activeTurn, turns) {
    chatTurnStateById.clear();
    currentActiveTurn = activeTurn && !turnIsTerminal(activeTurn) ? activeTurn : null;
    updatePrimaryAgentActivity(currentChatId, Boolean(currentActiveTurn));
    const durableTurns = Array.isArray(turns) ? turns : [];
    durableTurns.forEach(turn => {
        chatTurnStateById.set(Number(turn.turn_id), turn);
        upsertTurnPanel(turn);
    });
    updateTurnComposerState();
    scheduleTurnElapsedUpdates();
}

function handleChatTurnEvent(msg) {
    if (Number(msg.chat_id) !== Number(currentChatId)) return;
    const event = {
        chat_id: msg.chat_id,
        turn_id: msg.turn_id,
        sequence: msg.sequence,
        event_id: msg.event_id,
        event_type: msg.event_type,
        status: msg.status,
        title: msg.title,
        summary: msg.summary,
        detail: msg.detail,
        metadata: msg.metadata || {},
        timestamp: msg.timestamp,
        completed_at: msg.completed_at
    };
    const cached = chatTurnStateById.get(Number(event.turn_id));
    let turn = cached
        ? { ...cached, events: [...(cached.events || [])] }
        : { turn_id: Number(event.turn_id), status: 'running', active: true, started_at: event.timestamp, events: [] };
    const index = turn.events.findIndex(item => item.event_id === event.event_id);
    if (index < 0 && Number(event.sequence || 0) <= Number(turn.last_sequence || 0)) return;
    if (index >= 0) turn.events[index] = event;
    else turn.events.push(event);
    turn.events.sort((a, b) => Number(a.sequence || 0) - Number(b.sequence || 0));
    turn.last_sequence = Math.max(Number(turn.last_sequence || 0), Number(event.sequence || 0));
    const wasTerminal = turnIsTerminal(turn);
    const terminal = ['turn_completed', 'turn_failed', 'turn_cancelled'].includes(event.event_type);
    if (terminal) {
        turn.status = event.status;
        turn.active = false;
        turn.completed_at = event.completed_at || event.timestamp;
        currentActiveTurn = null;
    } else if (!wasTerminal) {
        turn.status = 'running';
        turn.active = true;
        currentActiveTurn = turn;
    }
    chatTurnStateById.set(Number(turn.turn_id), turn);
    updatePrimaryAgentActivity(msg.chat_id, !turnIsTerminal(turn));
    upsertTurnPanel(turn);
    if (event.event_type === 'pre_tool_message') {
        const liveStream = document.getElementById('streamingAssistantMessage');
        if (liveStream) liveStream.remove();
    }
    updateTurnComposerState();
    scheduleTurnElapsedUpdates();
    const announcement = document.querySelector(`#turnPanel-${Number(turn.turn_id)} .turn-panel-announcement`);
    if (announcement && (event.event_type === 'acknowledgment' || event.event_type === 'tool_failed')) {
        announcement.textContent = event.summary || event.title || '';
    }
    scrollToBottom();
}

function refreshTurnStateAfterResponse(chatId) {
    fetch(`${API_BASE}/agent-conversations/${Number(chatId)}?limit=20`)
        .then(response => response.ok ? response.json() : null)
        .then(data => {
            if (data && Number(currentChatId) === Number(chatId)) {
                renderTurnState(data.active_turn, data.turns || []);
            }
        })
        .catch(() => {});
}
