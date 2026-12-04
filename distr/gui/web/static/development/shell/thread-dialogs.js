import { escapeHtml } from './http.js';
import { providerName } from './board-storage.js';
import { formatSeconds, parseThreadTime, threadTimeSeconds, timerSnapshot } from './time-helpers.js';

export function createThreadDialogsController({
    state,
    el,
    api,
    toast,
    confirmAction,
    boardByKey,
    boardForProject,
    loadBoardTickets,
    renderSidebar,
    syncHeader,
    showEmptyTask,
    refreshShell,
}) {
    function openRenameThreadDialog(chatId) {
        const chat = state.chats.concat(state.archivedChats).find((item) => Number(item.id) === Number(chatId));
        if (!chat) return;
        el('thread-rename-id').value = String(chat.id);
        el('thread-rename-name').value = chat.title || '';
        el('thread-rename-dialog').showModal();
        window.setTimeout(() => el('thread-rename-name').select(), 0);
    }

    async function renameThread(event) {
        event.preventDefault();
        const id = Number(el('thread-rename-id').value || 0);
        const chat = state.chats.concat(state.archivedChats).find((item) => Number(item.id) === id);
        const title = el('thread-rename-name').value.trim();
        if (!id || !chat || !title) return;
        try {
            const updated = await api(`/workflows/studio/tasks/${id}`, {
                method: 'PATCH',
                body: { title }
            });
            const projected = {
                ...updated,
                development_board_key: updated.board_key,
                development_board_provider: updated.board_provider,
                development_ticket_id: updated.ticket_id,
                development_board_ticket_key: updated.board_ticket_key
            };
            Object.assign(chat, projected);
            if (Number(state.currentChat?.id) === id) Object.assign(state.currentChat, projected);
            el('thread-rename-dialog').close();
            renderSidebar();
            syncHeader();
            toast('Thread renamed.');
        } catch (error) {
            toast(error.message || 'Could not rename the thread.', 'error');
        }
    }

    async function openThreadDialog(chatId) {
        const chat = state.chats.concat(state.archivedChats).find((item) => Number(item.id) === Number(chatId));
        if (!chat) return;
        el('thread-dialog-id').value = String(chat.id);
        const selectedBoard = boardByKey(chat.development_board_key) || boardForProject(chat.project_id);
        el('thread-board-name').value = selectedBoard ? `${selectedBoard.name} · ${providerName(selectedBoard.provider)}` : 'No board';
        if (selectedBoard) await loadBoardTickets(selectedBoard.key);
        const tickets = selectedBoard ? state.boardTickets[selectedBoard.key] || [] : [];
        const currentTicketId = Number(chat.development_ticket_id || 0) || null;
        const currentTicketKey = String(chat.development_board_ticket_key || '');
        const ticketSelect = el('thread-ticket');
        ticketSelect.innerHTML =
            `<option value="">${currentTicketId || currentTicketKey ? 'Keep current ticket' : 'No ticket'}</option>` +
            tickets
                .map((ticket) => {
                    const ownedElsewhere = ticket.source_chat_id && Number(ticket.source_chat_id) !== Number(chat.id);
                    return `<option value="${escapeHtml(ticket.key)}"${ownedElsewhere ? ' disabled' : ''}>${escapeHtml(ticket.ticket_title)}${ticket.lane_name ? ` · ${escapeHtml(ticket.lane_name)}` : ''}${ownedElsewhere ? ' · linked to another thread' : ''}</option>`;
                })
                .join('');
        const selectedTicket = tickets.find((ticket) => (currentTicketId && Number(ticket.ticket_id) === currentTicketId) || ticket.key === currentTicketKey);
        ticketSelect.value = selectedTicket?.key || '';
        ticketSelect.disabled = !selectedBoard || !tickets.length;
        let time = null;
        try {
            time = timerSnapshot(await api(`/workflows/studio/tasks/${chat.id}/time`));
        } catch (_) {
            time = null;
        }
        const seconds = Math.max(0, Math.floor(threadTimeSeconds(time)));
        el('thread-dialog').dataset.timeSeconds = String(seconds);
        el('thread-time-value').value = formatSeconds(seconds, true);
        el('thread-dialog').showModal();
        window.setTimeout(() => (ticketSelect.disabled ? el('thread-time-value') : ticketSelect).focus(), 0);
    }

    async function saveThread(event) {
        event.preventDefault();
        const id = Number(el('thread-dialog-id').value || 0);
        const chat = state.chats.concat(state.archivedChats).find((item) => Number(item.id) === id);
        if (!id || !chat) return;
        const seconds = parseThreadTime(el('thread-time-value').value);
        if (seconds === null) {
            el('thread-time-value').setCustomValidity('Enter time as hours:minutes:seconds.');
            el('thread-time-value').reportValidity();
            return;
        }
        el('thread-time-value').setCustomValidity('');
        const selectedBoard = boardByKey(chat.development_board_key) || boardForProject(chat.project_id);
        const tickets = selectedBoard ? state.boardTickets[selectedBoard.key] || [] : [];
        const ticket = tickets.find((item) => item.key === el('thread-ticket').value) || null;
        try {
            const updated = await api(`/workflows/studio/tasks/${id}`, {
                method: 'PATCH',
                body: {
                    title: chat.title,
                    project_id: chat.project_id || selectedBoard?.project_id || null,
                    board_key: selectedBoard?.key || null,
                    board_provider: selectedBoard?.provider || null,
                    ticket_id: ticket?.ticket_id || chat.development_ticket_id || null,
                    board_ticket_key: ticket?.key || chat.development_board_ticket_key || null,
                    board_ticket_title: ticket?.ticket_title || chat.development_board_ticket_title || chat.title,
                    board_ticket_lane: ticket?.lane_name || null
                }
            });
            if (seconds !== Number(el('thread-dialog').dataset.timeSeconds || 0)) {
                const time = timerSnapshot(
                    await api(`/workflows/studio/tasks/${id}/time`, {
                        method: 'PATCH',
                        body: { seconds }
                    })
                );
                if (Number(state.currentChat?.id) === id) state.threadTime = time;
            }
            const item = state.chats.find((row) => Number(row.id) === id);
            const projected = {
                ...updated,
                development_board_key: updated.board_key,
                development_board_provider: updated.board_provider,
                development_ticket_id: updated.ticket_id,
                development_board_ticket_key: updated.board_ticket_key
            };
            if (item) Object.assign(item, projected);
            if (Number(state.currentChat?.id) === id) Object.assign(state.currentChat, projected);
            el('thread-dialog').close();
            renderSidebar();
            syncHeader();
            toast('Thread updated.');
        } catch (error) {
            toast(error.message || 'Could not update the thread.', 'error');
        }
    }

    async function deleteThread(id) {
        const chat = state.chats.concat(state.archivedChats).find((item) => Number(item.id) === id);
        if (!id || !chat) return;
        const linkedTicketId = Number(chat.development_ticket_id || chat.development?.ticket_id || 0) || null;
        const decision = await confirmAction({
            title: 'Delete thread',
            message: `Delete “${chat.title}” and its thread data? This cannot be undone.`,
            confirmLabel: 'Delete',
            danger: true,
            checkbox: linkedTicketId ? { label: 'Also delete linked ticket', checked: true } : null
        });
        const confirmed = typeof decision === 'object' ? decision.confirmed : decision;
        if (!confirmed) return;
        const deleteLinkedTicket = !linkedTicketId || (typeof decision === 'object' && decision.checked);
        try {
            await api(`/workflows/studio/tasks/${id}?delete_linked_ticket=${deleteLinkedTicket ? 'true' : 'false'}`, { method: 'DELETE' });
            if (Number(state.currentChat?.id) === id) showEmptyTask({ preserveProject: true });
            await refreshShell({ preserveConversation: true });
            toast(deleteLinkedTicket && linkedTicketId ? 'Thread and linked ticket deleted.' : 'Thread deleted.');
        } catch (error) {
            toast(error.message || 'Could not delete the thread.', 'error');
        }
    }

    return {
        openRenameThreadDialog,
        renameThread,
        openThreadDialog,
        saveThread,
        deleteThread,
    };
}
