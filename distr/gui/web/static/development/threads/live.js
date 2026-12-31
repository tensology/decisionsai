// Owns the selected thread socket, reconnect delay and coalesced refresh timer.
import { createEventCursor } from './transcript/execution-state.js';
const TERMINAL_DELTA_STATUSES = new Set(['completed', 'completed_noop', 'failed', 'cancelled', 'stopped', 'blocked', 'waiting']);

export function createThreadLiveUpdates({
    token,
    isActive,
    refresh,
    onStreamToken,
    onThreadSteps,
    onSubagentUpdate,
    onExecutionDelta,
    onChangesUpdated,
    onConnectionState,
}) {
    let socket = null,
        reconnect = null,
        refreshTimer = null;
    function disconnect() {
        clearTimeout(reconnect);
        clearTimeout(refreshTimer);
        reconnect = refreshTimer = null;
        if (socket) {
            socket.onclose = null;
            socket.close();
            socket = null;
        }
    }
    function scheduleRefresh(id, delayMs = 120) {
        clearTimeout(refreshTimer);
        refreshTimer = setTimeout(() => {
            if (isActive(id)) refresh();
        }, delayMs);
    }
    function connect(chatId) {
        const id = Number(chatId);
        if (!id || !isActive(id)) return;
        if (socket?.chatId === id && socket.readyState <= WebSocket.OPEN) return;
        disconnect();
        const query = new URLSearchParams({ chat_id: String(id) });
        if (token) query.set('internal_token', token);
        const current = new WebSocket(`${location.protocol === 'https:' ? 'wss:' : 'ws:'}//${location.host}/api/ws?${query}`);
        current.chatId = id;
        socket = current;
        const cursor = createEventCursor();
        current.onopen = () => {
            if (socket === current && isActive(id)) {
                current.send(JSON.stringify({ subscribe: id }));
                onConnectionState?.(id, 'connected');
                scheduleRefresh(id);
            }
        };
        current.onmessage = (event) => {
            if (socket !== current || !isActive(id)) return;
            try {
                const message = JSON.parse(event.data);
                if (message.type === 'pong' || Number(message.chat_id || id) !== id) return;
                const decision = cursor.accept(message);
                if (!decision.accept) return;
                if (decision.gap) { scheduleRefresh(id); return; }
                try {
                    window.dispatchEvent(new CustomEvent('decisionsai-thread-event', {
                        detail: { chatId: id, event: String(message.event || ''), message },
                    }));
                } catch (_) { /* Optional event bus for secondary panels. */ }
                if (message.event === 'stream_token' && message.token) {
                    onStreamToken?.(id, String(message.token));
                    return;
                }
                if (message.event === 'thread_steps' && Array.isArray(message.steps)) {
                    onThreadSteps?.(id, message.steps);
                    return;
                }
                if (message.event === 'development_subagent_updated' && message.subagent) {
                    onSubagentUpdate?.(id, message.kind || 'updated', message.subagent);
                    return;
                }
                if (message.event === 'execution_delta' && message.execution) {
                    onExecutionDelta?.(id, message.execution);
                    const status = String(message.execution.status || '').toLowerCase();
                    if (TERMINAL_DELTA_STATUSES.has(status)) {
                        scheduleRefresh(id, 120);
                        window.setTimeout(() => {
                            if (isActive(id)) refresh();
                        }, 700);
                    }
                    return;
                }
                if (message.event === 'changes_updated' && message.changes) {
                    onChangesUpdated?.(id, message.changes);
                    return;
                }
                // Automatic sounds belong to new Incoming proposals. Thread
                // progress and completion refresh the UI without a chime.
                scheduleRefresh(id, 120);
            } catch (_) {
                /* Recover malformed transport messages through the next durable refresh. */
                scheduleRefresh(id);
            }
        };
        current.onclose = () => {
            if (socket !== current) return;
            socket = null;
            if (isActive(id)) {
                onConnectionState?.(id, 'reconnecting');
                reconnect = setTimeout(() => connect(id), 1800);
            }
        };
    }
    return { connect, disconnect };
}
