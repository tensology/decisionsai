export function formatSeconds(value, alwaysHours) {
    const seconds = Math.max(0, Math.floor(Number(value || 0)));
    const hours = Math.floor(seconds / 3600);
    const minutes = Math.floor((seconds % 3600) / 60);
    const remainder = seconds % 60;
    if (alwaysHours || hours) return `${String(hours).padStart(2, '0')}:${String(minutes).padStart(2, '0')}:${String(remainder).padStart(2, '0')}`;
    return `${String(minutes).padStart(2, '0')}:${String(remainder).padStart(2, '0')}`;
}

export function threadTimeSeconds(time) {
    let seconds = Number(time?.seconds ?? time?.accumulated_seconds ?? 0);
    if (time && !time.paused && time.__clientReceivedAt) {
        seconds += Math.max(0, Math.floor((Date.now() - time.__clientReceivedAt) / 1000));
    }
    return seconds;
}

export function timerSnapshot(time) {
    return time ? { ...time, __clientReceivedAt: Date.now() } : null;
}

export function threadTimeLabel(time, alwaysHours) {
    return formatSeconds(threadTimeSeconds(time), alwaysHours);
}

export function elapsedLabel(run) {
    const serverSeconds = Number(run?.elapsed_seconds);
    const receivedAt = run.__clientReceivedAt || (run.__clientReceivedAt = Date.now());
    const seconds = Number.isFinite(serverSeconds) ? Math.max(0, Math.floor(serverSeconds + (Date.now() - receivedAt) / 1000)) : 0;
    const hours = Math.floor(seconds / 3600);
    const minutes = Math.floor((seconds % 3600) / 60);
    const remainder = seconds % 60;
    return hours
        ? `${hours}:${String(minutes).padStart(2, '0')}:${String(remainder).padStart(2, '0')}`
        : `${String(minutes).padStart(2, '0')}:${String(remainder).padStart(2, '0')}`;
}

export function parseThreadTime(value) {
    const match = String(value || '')
        .trim()
        .match(/^(\d+):([0-5]\d):([0-5]\d)$/);
    if (!match) return null;
    return Number(match[1]) * 3600 + Number(match[2]) * 60 + Number(match[3]);
}

const THREAD_TIMER_AUTO_PAUSE_MS = 2000;

export function createThreadTimeController({
    state,
    el,
    api,
    toast,
    isActiveAgentRun,
    updateElapsedTime,
    closeThreadHeaderMenu,
    renderSidebar,
}) {
    async function loadThreadTime() {
        if (!state.currentChat) {
            state.threadTime = null;
            updateElapsedTime();
            return;
        }
        const chatId = Number(state.currentChat.id);
        try {
            const time = await api(`/workflows/studio/tasks/${chatId}/time`);
            if (Number(state.currentChat?.id) !== chatId) return;
            state.threadTime = timerSnapshot(time);
            updateElapsedTime();
        } catch (_) {
            if (Number(state.currentChat?.id) === chatId) state.threadTime = null;
        }
    }

    function openTimeDialog() {
        if (!state.currentChat) return;
        closeThreadHeaderMenu();
        el('time-editor-value').textContent = threadTimeLabel(state.threadTime, true);
        el('time-play-button').disabled = Boolean(state.threadTime && !state.threadTime.paused);
        el('time-pause-button').disabled = Boolean(!state.threadTime || state.threadTime.paused);
        el('time-dialog').showModal();
    }

    function clearAutoPauseThreadTime() {
        if (state.autoPauseTimer) {
            window.clearTimeout(state.autoPauseTimer);
            state.autoPauseTimer = null;
        }
    }

    async function updateThreadTime(action, options = {}) {
        if (!state.currentChat) return;
        if (action === 'play') clearAutoPauseThreadTime();
        if (action === 'pause' || action === 'reset') clearAutoPauseThreadTime();
        try {
            if (action === 'reset')
                state.threadTime = timerSnapshot(
                    await api(`/workflows/studio/tasks/${state.currentChat.id}/time`, {
                        method: 'PATCH',
                        body: { seconds: 0 }
                    })
                );
            else state.threadTime = timerSnapshot(await api(`/workflows/studio/tasks/${state.currentChat.id}/time/${action}`, { method: 'POST', body: {} }));
            if (el('time-editor-value')) el('time-editor-value').textContent = threadTimeLabel(state.threadTime, true);
            if (el('time-play-button')) el('time-play-button').disabled = !state.threadTime.paused;
            if (el('time-pause-button')) el('time-pause-button').disabled = state.threadTime.paused;
            updateElapsedTime();
            if (!options.quiet) {
                toast(action === 'reset' ? 'Thread timer stopped and reset.' : action === 'play' ? 'Time logging resumed.' : 'Thread timer stopped.');
            }
        } catch (error) {
            if (!options.quiet) toast(error.message || 'Could not update thread time.', 'error');
        }
    }

    function scheduleAutoPauseThreadTime(reason = 'response') {
        // Time-lapse pause: keep the elapsed label visible, but stop ticking shortly
        // after the harness reply lands. Never clears or hides #run-elapsed.
        clearAutoPauseThreadTime();
        const chatId = Number(state.currentChat?.id || 0);
        if (!chatId) return;
        if (!state.threadTime || state.threadTime.paused) return;
        if (isActiveAgentRun(state.currentRun)) return;
        state.autoPauseTimer = window.setTimeout(() => {
            state.autoPauseTimer = null;
            if (Number(state.currentChat?.id) !== chatId) return;
            if (!state.threadTime || state.threadTime.paused) return;
            if (isActiveAgentRun(state.currentRun)) return;
            updateThreadTime('pause', { quiet: true, reason });
        }, THREAD_TIMER_AUTO_PAUSE_MS);
    }

    async function updateSidebarThreadTime(chatId, action = null) {
        const chat = state.chats.find((item) => Number(item.id) === Number(chatId));
        if (!chat) return;
        const command = action || (chat.development_time_running ? 'pause' : 'play');
        try {
            const time = timerSnapshot(
                command === 'reset'
                    ? await api(`/workflows/studio/tasks/${chatId}/time`, { method: 'PATCH', body: { seconds: 0 } })
                    : await api(`/workflows/studio/tasks/${chatId}/time/${command}`, { method: 'POST', body: {} })
            );
            chat.development_time_running = !time.paused;
            chat.development_time_seconds = Number(time.seconds || 0);
            if (Number(state.currentChat?.id) === Number(chatId)) {
                state.threadTime = time;
                updateElapsedTime();
            }
            renderSidebar();
            toast(command === 'reset' ? 'Thread timer stopped and reset.' : command === 'play' ? 'Time logging resumed.' : 'Thread timer stopped.');
        } catch (error) {
            toast(error.message || 'Could not update thread time.', 'error');
        }
    }

    return {
        loadThreadTime,
        openTimeDialog,
        updateThreadTime,
        clearAutoPauseThreadTime,
        scheduleAutoPauseThreadTime,
        updateSidebarThreadTime,
    };
}
