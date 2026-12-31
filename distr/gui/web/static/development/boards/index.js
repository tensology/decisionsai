// Owns boards rendering, interactions, and private view state.
import { bindFileDropZone, collectNoteEdits, flattenNote, noteChanged, noteFieldsHtml, parseNoteJson, serializeNote } from '../shared/ticket-modal.js?v=20261102-proposal-files';
import { createProductionBoard } from './production.js?v=20270114-deterministic1';
export function createBoards({ context, actions, el }) {
    const productionBoard = createProductionBoard({
        api: actions.api,
        escapeHtml: actions.escapeHtml,
        toast: actions.toast,
        confirmAction: actions.confirmAction,
    });
    const state = {
        kanbanViewMode: (() => {
            const requested = new URLSearchParams(window.location.search).get('view') || window.localStorage.getItem('decisions.developmentKanbanView');
            return requested === 'list' || requested === 'archived' ? requested : 'board';
        })(),
        archivedBoardDetails: {},
        archivedBoardLoads: {},
        collapsedKanbanLanes: new Set(),
        expandedKanbanLanes: new Set(),
        contextTicketKey: '',
        // Loaded context note and its parsed JSON, so unedited notes are never re-sent.
        noteOriginal: '',
        noteJson: null,
        noteMode: 'text',
        runningTicketActions: new Set(),
        workflowDraftRequest: null,
        legacyRecoveryRequest: null,
        ticketThreadRequest: null,
        planSourceRequest: null
    };
    function kanbanLanes() {
        return context.boardDetails[context.selectedBoardKey]?.lanes || [];
    }

    function getKanbanViewMode() {
        return state.kanbanViewMode;
    }

    function kanbanTicketByKey(ticketKey) {
        return (context.boardTickets[context.selectedBoardKey] || []).find((ticket) => ticket.key === ticketKey) || null;
    }

    function kanbanTicketStatusHtml(ticket) {
        const status = String(ticket.workflow_status || '').toLowerCase();
        if (!status) return '';
        const active = ['running', 'waiting', 'paused', 'queued', 'initializing'].includes(status);
        const tone = ['failed', 'error'].includes(status)
            ? 'red'
            : ['waiting', 'paused', 'queued', 'initializing'].includes(status)
              ? 'amber'
              : ['running', 'completed', 'complete', 'success'].includes(status)
                ? 'green'
                : 'grey';
        const label = actions.statusLabel(status);
        const dot = `<span aria-hidden="true"></span>`;
        return active
            ? `<button type="button" class="kanban-run-status active ${actions.escapeHtml(status)} ${tone}" data-ticket-run-status aria-label="Open ${actions.escapeHtml(label.toLowerCase())} execution details" title="${actions.escapeHtml(label)}">${dot}</button>`
            : `<span class="kanban-run-status ${actions.escapeHtml(status)} ${tone}" role="img" aria-label="${actions.escapeHtml(label)}" title="${actions.escapeHtml(label)}">${dot}</span>`;
    }

    function kanbanTicketMetaHtml(ticket) {
        const todos = Array.isArray(ticket.todos) ? ticket.todos : [];
        const done = todos.filter((item) => item.done).length;
        const bits = [];
        if (ticket.time_estimate) bits.push(`<span>${actions.escapeHtml(ticket.time_estimate)} estimate</span>`);
        if (ticket.time_spent) bits.push(`<span>${actions.escapeHtml(ticket.time_spent)} logged</span>`);
        if (todos.length) bits.push(`<span>${done}/${todos.length} to-do</span>`);
        if (Array.isArray(ticket.labels) && ticket.labels.length) bits.push(`<span>${ticket.labels.length} labels</span>`);
        return bits.length ? `<div class="development-kanban-card-meta">${bits.join('')}</div>` : '';
    }

    function kanbanDurationSeconds(value) {
        if (typeof value === 'number' && Number.isFinite(value)) return Math.max(0, Math.round(value));
        const text = String(value || '')
            .trim()
            .toLowerCase();
        if (!text) return 0;
        const clock = text.match(/^(\d+):([0-5]?\d):([0-5]?\d)$/);
        if (clock) return Number(clock[1]) * 3600 + Number(clock[2]) * 60 + Number(clock[3]);
        if (/^\d+$/.test(text)) return Number(text);
        let seconds = 0;
        let matched = false;
        for (const part of text.matchAll(/(\d+(?:\.\d+)?)\s*(hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\b/g)) {
            matched = true;
            const amount = Number(part[1]);
            const unit = part[2][0];
            seconds += unit === 'h' ? amount * 3600 : unit === 'm' ? amount * 60 : amount;
        }
        return matched ? Math.max(0, Math.round(seconds)) : 0;
    }

    function formatKanbanDuration(value) {
        const total = kanbanDurationSeconds(value);
        const hours = Math.floor(total / 3600);
        const minutes = Math.floor((total % 3600) / 60);
        const seconds = total % 60;
        return [hours, minutes, seconds].map((part) => String(part).padStart(2, '0')).join(':');
    }

    function kanbanIntakeLane(lanes) {
        return (
            lanes.find((lane) => {
                const name = String(lane.name || lane.title || '')
                    .trim()
                    .toLowerCase();
                return name === 'backlog' || name.includes('backlog');
            }) ||
            lanes[0] ||
            null
        );
    }

    function kanbanNewTicketButton(lane, lanes) {
        const intake = kanbanIntakeLane(lanes);
        if (!intake || String(intake.id || intake.key || intake.name) !== String(lane.id || lane.key || lane.name)) return '';
        return `<button type="button" class="kanban-lane-add" data-kanban-new-ticket="${actions.escapeHtml(lane.id || lane.key || lane.name)}" aria-label="New ticket">+</button>`;
    }

    function kanbanListDescriptionHtml(description) {
        if (!description) return '';
        return `<span class="development-kanban-list-description" title="${actions.escapeHtml(description)}"><span class="development-kanban-list-description-track"><span>${actions.escapeHtml(description)}</span></span></span>`;
    }

    function initializeKanbanListMarquees(root) {
        root.querySelectorAll('.development-kanban-list-description').forEach((description) => {
            const track = description.querySelector('.development-kanban-list-description-track');
            const first = track?.querySelector('span');
            if (!track || !first) return;
            window.requestAnimationFrame(() => {
                if (!description.isConnected || track.scrollWidth <= description.clientWidth + 1) return;
                const clone = first.cloneNode(true);
                clone.setAttribute('aria-hidden', 'true');
                track.appendChild(clone);
                description.classList.add('marquee');
                track.style.setProperty('--kanban-list-marquee-duration', `${Math.max(10, Math.round(first.scrollWidth / 40))}s`);
            });
        });
    }

    function kanbanCardHtml(board, lane, ticket, layout) {
        const id = ticket.id || ticket.key;
        const key = `${board.provider}:${id}`;
        const title = ticket.title || ticket.name || ticket.key || 'Untitled ticket';
        const description = ticket.description || ticket.desc || ticket.summary || '';
        const priority = ticket.priority || '';
        const complexityRaw = String(ticket.complexity || '').trim().toLowerCase();
        const complexity = complexityRaw === 'medium' ? 'moderate' : complexityRaw;
        const complexityLabel = complexity && !(complexity === 'moderate' && String(priority).toLowerCase() === 'medium')
            ? complexity
            : '';
        const source = ticket.source_provider || ticket.external_source || (board.provider !== 'decisions' ? board.provider : '');
        const showSource = source && String(source).toLowerCase() !== String(board.provider || '').toLowerCase();
        const listDescription = layout === 'list' ? kanbanListDescriptionHtml(description) : '';
        const listTime =
            layout === 'list'
                ? `<span class="kanban-list-time" title="Time logged" aria-label="Time logged ${formatKanbanDuration(ticket.time_spent)}">${formatKanbanDuration(ticket.time_spent)}</span>`
                : '';
        const runStatus = ticket.workflow_interrupted ? 'interrupted' : String(ticket.workflow_status || '').toLowerCase();
        const incomplete = ['paused', 'cancelled', 'failed', 'interrupted'].includes(runStatus);
        const statusHtml = kanbanTicketStatusHtml(ticket);
        const runLabel = incomplete ? actions.escapeHtml(actions.statusLabel(runStatus)) : '';
        const incompleteHtml = incomplete
            ? `<span class="kanban-run-incomplete" role="status" title="${runLabel}" aria-label="Incomplete run: ${runLabel}">Incomplete</span>`
            : '';
        const sbMatch = String(ticket.source_url || '').match(/^#plan-storyboard:(\d+):(\d+)$/);
        const storyboardBtn = sbMatch
            ? `<button type="button" class="kanban-storyboard-link" data-open-storyboard-item="${actions.escapeHtml(sbMatch[2])}" title="Open this storyboard chapter in Cutroom">Open storyboard</button>`
            : '';
        return `<article class="development-kanban-card${layout === 'list' ? ' list-row' : ''}" draggable="true" tabindex="0" role="button" data-kanban-ticket="${actions.escapeHtml(key)}" data-ticket-id="${actions.escapeHtml(id)}" aria-label="Open ${actions.escapeHtml(title)}">
            <div class="development-kanban-card-head"><span class="development-kanban-card-badges">${statusHtml}${showSource ? `<span class="kanban-source">${actions.escapeHtml(actions.providerName(source))}</span>` : ''}${complexityLabel ? `<span class="kanban-complexity">${actions.escapeHtml(String(complexityLabel).replaceAll('_', ' '))}</span>` : ''}${priority ? `<span class="kanban-priority ${actions.escapeHtml(String(priority).toLowerCase())}">${actions.escapeHtml(priority)}</span>` : ''}${listTime}</span><button type="button" class="development-kanban-ticket-menu" data-kanban-menu aria-label="Ticket actions" title="Ticket actions">•••</button></div>
            <div class="development-kanban-card-copy"><span class="development-kanban-card-title"><strong title="${actions.escapeHtml(title)}">${actions.escapeHtml(title)}</strong>${incompleteHtml}</span>${layout === 'list' ? listDescription : description ? `<p>${actions.escapeHtml(description)}</p>` : ''}${layout === 'list' ? '' : kanbanTicketMetaHtml(ticket)}</div>
            <footer>${storyboardBtn || (ticket.source_chat_id ? '<span class="kanban-thread-link">Thread linked</span>' : '<span></span>')}<span>${Array.isArray(ticket.files) && ticket.files.length ? `${ticket.files.length} file${ticket.files.length === 1 ? '' : 's'}` : ''}</span></footer>
        </article>`;
    }

    function renderKanbanBoardLanes(board, lanes) {
        return lanes
            .map((lane) => {
                const tickets = lane.tickets || lane.cards || [];
                const laneId = lane.id || lane.key || lane.name;
                return `<section class="development-kanban-lane" data-kanban-lane="${actions.escapeHtml(laneId)}">
                <header><strong>${actions.escapeHtml(lane.name || lane.title || 'Untitled lane')}</strong><span>${tickets.length}</span>${isCompleteLaneName(lane.name || lane.title) && tickets.length ? `<button type="button" class="kanban-lane-archive-all" data-kanban-archive-all="${actions.escapeHtml(laneId)}" title="Archive all completed tickets">Archive all</button>` : ''}${kanbanNewTicketButton(lane, lanes)}</header>
                <div class="development-kanban-card-list" data-kanban-dropzone="${actions.escapeHtml(laneId)}">${tickets.map((ticket) => kanbanCardHtml(board, lane, ticket, 'board')).join('')}</div>
            </section>`;
            })
            .join('');
    }

    function kanbanListRank(value, ranks, fallback = 2) {
        const normalized = String(value || '')
            .toLowerCase()
            .trim()
            .replaceAll('-', '_')
            .replaceAll(' ', '_');
        return ranks[normalized] ?? fallback;
    }

    function compareKanbanListTickets(a, b) {
        const complexity = {
            very_complex: 5,
            extra_high: 5,
            complex: 4,
            high: 4,
            moderate: 3,
            medium: 3,
            simple: 2,
            low: 1,
            trivial: 1
        };
        const priority = {
            highest: 6,
            urgent: 5,
            critical: 5,
            high: 4,
            medium: 3,
            normal: 3,
            low: 1,
            lowest: 0
        };
        const priorityDiff = kanbanListRank(b.priority, priority) - kanbanListRank(a.priority, priority);
        if (priorityDiff) return priorityDiff;
        const complexityDiff = kanbanListRank(b.complexity, complexity) - kanbanListRank(a.complexity, complexity);
        if (complexityDiff) return complexityDiff;
        const positionDiff = Number(a.position || 0) - Number(b.position || 0);
        return (
            positionDiff ||
            String(a.title || '').localeCompare(String(b.title || ''), undefined, {
                sensitivity: 'base'
            })
        );
    }

    function renderKanbanListLanes(board, lanes) {
        return `<div class="development-kanban-list">${lanes
            .map((lane) => {
                const tickets = [...(lane.tickets || lane.cards || [])].sort(compareKanbanListTickets);
                const laneId = String(lane.id || lane.key || lane.name);
                const laneKey = `${board.key}:${laneId}`;
                const laneName = String(lane.name || lane.title || '')
                    .trim()
                    .toLowerCase();
                const collapsedByDefault = ['done', 'complete', 'completed'].includes(laneName);
                const collapsed = state.collapsedKanbanLanes.has(laneKey) || (collapsedByDefault && !state.expandedKanbanLanes.has(laneKey));
                return `<section class="development-kanban-list-section${collapsed ? ' collapsed' : ''}" data-kanban-lane="${actions.escapeHtml(laneId)}">
                <div class="development-kanban-list-heading-row"><button type="button" class="development-kanban-list-heading" data-kanban-lane-toggle="${actions.escapeHtml(laneId)}" aria-expanded="${String(!collapsed)}"><span aria-hidden="true">›</span><strong>${actions.escapeHtml(lane.name || lane.title || 'Untitled lane')}</strong><small>${tickets.length}</small></button>${kanbanNewTicketButton(lane, lanes)}</div>
                <div class="development-kanban-list-body" data-kanban-dropzone="${actions.escapeHtml(laneId)}">${tickets.map((ticket) => kanbanCardHtml(board, lane, ticket, 'list')).join('')}</div>
            </section>`;
            })
            .join('')}</div>`;
    }

    function threadBelongsToBoard(chat, board) {
        const linked = actions.boardByKey(chat?.development_board_key);
        if (linked) return linked.key === board.key;
        if (String(chat?.development_board_key || '') === String(board.key || '')) return true;
        const projectId = Number(chat?.project_id || 0);
        return Boolean(projectId) && projectId === Number(board.project_id || board.default_project_id || 0);
    }

    function archivedThreadsForBoard(board) {
        if (!board) return [];
        return (context.archivedChats || []).filter((chat) => threadBelongsToBoard(chat, board));
    }

    function archivedTicketsByLane(detail) {
        return (detail?.lanes || [])
            .map((lane) => {
                const tickets = (lane.tickets || lane.cards || []).filter(
                    (ticket) => ticket.archived || ticket.merged_into_ticket_id
                );
                return { ...lane, tickets };
            })
            .filter((lane) => lane.tickets.length);
    }

    function ensureArchivedBoardItems(boardKey) {
        const board = actions.boardByKey(boardKey || context.selectedBoardKey);
        if (!board) return null;
        const key = board.key;
        if (state.archivedBoardLoads[key]) return state.archivedBoardLoads[key];
        if (board.provider !== 'decisions') {
            state.archivedBoardDetails[key] = { lanes: [] };
            return null;
        }
        const request = (async () => {
            try {
                const detail = await actions.api(
                    `/tickets/boards/${Number(board.local_id || board.id)}?include_archived=true`
                );
                state.archivedBoardDetails[key] = detail;
            } catch (error) {
                state.archivedBoardDetails[key] = {
                    lanes: [],
                    error: error.message || 'Could not load archived tickets.'
                };
            }
            if (state.kanbanViewMode === 'archived' && context.selectedBoardKey === key) renderKanbanWorkspace();
        })().finally(() => {
            if (state.archivedBoardLoads[key] === request) delete state.archivedBoardLoads[key];
        });
        state.archivedBoardLoads[key] = request;
        return request;
    }

    function archivedThreadCardHtml(chat) {
        const title = chat.title || 'Archived thread';
        return `<article class="development-kanban-card list-row" tabindex="0" role="button" data-archived-thread="${Number(chat.id)}" aria-label="Open ${actions.escapeHtml(title)}">
            <div class="development-kanban-card-copy"><span class="development-kanban-card-title"><strong>${actions.escapeHtml(title)}</strong></span></div>
        </article>`;
    }

    function renderKanbanArchivedList(board) {
        const cached = state.archivedBoardDetails[board.key];
        const loading = board.provider === 'decisions' && !cached && state.archivedBoardLoads[board.key];
        if (loading) return '<div class="development-kanban-empty">Loading archived items...</div>';
        if (cached?.error) return `<div class="development-kanban-empty" role="alert">${actions.escapeHtml(cached.error)}</div>`;
        const ticketLanes = archivedTicketsByLane(cached);
        const threads = archivedThreadsForBoard(board);
        const ticketSections = ticketLanes
            .map((lane) => {
                const tickets = [...lane.tickets].sort(compareKanbanListTickets);
                const laneId = String(lane.id || lane.key || lane.name);
                const laneKey = `${board.key}:${laneId}`;
                const collapsed = state.collapsedKanbanLanes.has(laneKey);
                return `<section class="development-kanban-list-section${collapsed ? ' collapsed' : ''}" data-kanban-lane="${actions.escapeHtml(laneId)}">
                <div class="development-kanban-list-heading-row"><button type="button" class="development-kanban-list-heading" data-kanban-lane-toggle="${actions.escapeHtml(laneId)}" aria-expanded="${String(!collapsed)}"><span aria-hidden="true">›</span><strong>${actions.escapeHtml(lane.name || lane.title || 'Untitled lane')}</strong><small>${tickets.length}</small></button></div>
                <div class="development-kanban-list-body">${tickets.map((ticket) => kanbanCardHtml(board, lane, ticket, 'list').replace('draggable="true"', 'draggable="false"')).join('')}</div>
            </section>`;
            })
            .join('');
        const threadLaneKey = `${board.key}:archived-threads`;
        const threadsCollapsed = state.collapsedKanbanLanes.has(threadLaneKey);
        const threadSection = threads.length
            ? `<section class="development-kanban-list-section${threadsCollapsed ? ' collapsed' : ''}">
                <div class="development-kanban-list-heading-row"><button type="button" class="development-kanban-list-heading" data-kanban-lane-toggle="archived-threads" aria-expanded="${String(!threadsCollapsed)}"><span aria-hidden="true">›</span><strong>Threads</strong><small>${threads.length}</small></button></div>
                <div class="development-kanban-list-body">${threads.map(archivedThreadCardHtml).join('')}</div>
            </section>`
            : '';
        const body = ticketSections + threadSection;
        if (!body) return '<div class="development-kanban-empty">No archived tickets or threads on this board.</div>';
        return `<div class="development-kanban-list">${body}</div>`;
    }

    function bindKanbanWorkspaceInteractions(board, lanesNode) {
        lanesNode.querySelectorAll('[data-archived-thread]').forEach((card) => {
            const openThread = () => actions.loadChat(Number(card.dataset.archivedThread));
            card.addEventListener('click', openThread);
            card.addEventListener('keydown', (event) => {
                if (event.key === 'Enter' || event.key === ' ') {
                    event.preventDefault();
                    openThread();
                }
            });
        });
        lanesNode.querySelectorAll('[data-kanban-ticket]').forEach((card) => {
            card.addEventListener('dblclick', (event) => {
                if (event.target.closest('[data-kanban-menu], [data-ticket-run-status]')) return;
                openKanbanTicketDialog(card.dataset.kanbanTicket);
            });
            card.addEventListener('contextmenu', (event) => {
                event.preventDefault();
                event.stopPropagation();
                openTicketContextMenu(event, card.dataset.kanbanTicket);
            });
            card.addEventListener('keydown', (event) => {
                if (event.key === 'Enter' || event.key === ' ') {
                    event.preventDefault();
                    openKanbanTicketDialog(card.dataset.kanbanTicket);
                }
            });
            card.addEventListener('dragstart', (event) => {
                event.dataTransfer.effectAllowed = 'move';
                event.dataTransfer.setData('text/decisions-ticket-key', card.dataset.kanbanTicket);
                card.classList.add('dragging');
            });
            card.addEventListener('dragend', () => card.classList.remove('dragging'));
            card.querySelector('[data-open-storyboard-item]')?.addEventListener('click', (event) => {
                event.preventDefault();
                event.stopPropagation();
                const itemId = Number(event.currentTarget.dataset.openStoryboardItem);
                if (itemId > 0) actions.openStoryboard?.(board.key, itemId);
            });
            card.querySelector('[data-open-storyboard-item]')?.addEventListener('dblclick', (event) => {
                event.stopPropagation();
            });
            card.querySelector('[data-kanban-menu]')?.addEventListener('click', (event) => {
                event.preventDefault();
                event.stopPropagation();
                openTicketContextMenu(event, card.dataset.kanbanTicket, event.currentTarget);
            });
            card.querySelector('[data-ticket-run-status]')?.addEventListener('click', (event) => {
                event.stopPropagation();
                openTicketRunPopover(event.currentTarget, card.dataset.kanbanTicket);
            });
        });
        lanesNode.querySelectorAll('[data-kanban-lane-toggle]').forEach((button) =>
            button.addEventListener('click', () => {
                const key = `${board.key}:${button.dataset.kanbanLaneToggle}`;
                if (button.getAttribute('aria-expanded') === 'true') {
                    state.expandedKanbanLanes.delete(key);
                    state.collapsedKanbanLanes.add(key);
                } else {
                    state.collapsedKanbanLanes.delete(key);
                    state.expandedKanbanLanes.add(key);
                }
                renderKanbanWorkspace();
            })
        );
        lanesNode.querySelectorAll('[data-kanban-new-ticket]').forEach((button) =>
            button.addEventListener('click', (event) => {
                event.stopPropagation();
                openKanbanTicketDialog('', button.dataset.kanbanNewTicket);
            })
        );
        lanesNode.querySelectorAll('[data-kanban-archive-all]').forEach((button) =>
            button.addEventListener('click', async (event) => {
                event.stopPropagation();
                const laneId = button.dataset.kanbanArchiveAll;
                const board = selectedBoard?.();
                const boardId = Number(board?.local_id || board?.id || 0);
                if (!boardId || !laneId || button.disabled) return;
                button.disabled = true;
                button.textContent = 'Archiving...';
                try {
                    const res = await actions.api(`/workflows/studio/boards/${boardId}/lanes/${encodeURIComponent(laneId)}/archive-all`, { method: 'POST' });
                    delete state.archivedBoardDetails[board.key];
                    await actions.loadBoardDetail?.(board.key, { force: true });
                    await actions.renderSidebar?.();
                    renderKanbanWorkspace();
                    actions.showToast?.(`Archived ${res.archived_count || 0} completed tickets.`);
                } catch (err) {
                    actions.showToast?.(err?.message || 'Could not archive completed tickets.');
                    button.disabled = false;
                    button.textContent = 'Archive all';
                }
            })
        );
        lanesNode.querySelectorAll('[data-kanban-dropzone]').forEach((zone) => {
            zone.addEventListener('dragover', (event) => {
                event.preventDefault();
                event.dataTransfer.dropEffect = 'move';
                zone.classList.add('drag-over');
            });
            zone.addEventListener('dragleave', () => zone.classList.remove('drag-over'));
            zone.addEventListener('drop', (event) => {
                event.preventDefault();
                zone.classList.remove('drag-over');
                moveKanbanTicket(event.dataTransfer.getData('text/decisions-ticket-key'), zone.dataset.kanbanDropzone, zone.children.length);
            });
        });
        initializeKanbanListMarquees(lanesNode);
    }

    function syncKanbanHeader(board) {
        const isVideo = String(board?.board_type || '').toLowerCase() === 'video_production';
        if (!isVideo && state.kanbanViewMode === 'stages') state.kanbanViewMode = 'board';
        const mode = state.kanbanViewMode;
        el('development-kanban-view-board').classList.toggle('active', mode === 'board');
        el('development-kanban-view-board').setAttribute('aria-pressed', String(mode === 'board'));
        el('development-kanban-view-list').classList.toggle('active', mode === 'list');
        el('development-kanban-view-list').setAttribute('aria-pressed', String(mode === 'list'));
        const stagesBtn = el('development-kanban-view-stages');
        if (stagesBtn) {
            stagesBtn.classList.toggle('hidden', !isVideo);
            stagesBtn.classList.toggle('active', mode === 'stages');
            stagesBtn.setAttribute('aria-pressed', String(mode === 'stages'));
        }
        el('development-kanban-view-label').textContent = mode === 'board' ? 'Kanban' : mode === 'stages' ? 'Shot stages' : mode === 'archived' ? 'Archived' : 'List';
        const refreshButton = el('development-kanban-refresh');
        const external = board && (board.provider === 'jira' || board.provider === 'trello');
        refreshButton.classList.toggle('hidden', !external);
        if (external) {
            refreshButton.setAttribute('aria-label', `Re-sync ${actions.providerName(board.provider)} board`);
            refreshButton.title = refreshButton.getAttribute('aria-label');
        }
        el('development-kanban-more').classList.toggle('hidden', !board);
    }

    function setKanbanViewMode(mode) {
        state.kanbanViewMode = mode === 'list' || mode === 'archived' || mode === 'stages' ? mode : 'board';
        try {
            window.localStorage.setItem('decisions.developmentKanbanView', state.kanbanViewMode);
        } catch (_) {
            /* local preference only */
        }
        actions.closeBoardContextMenu();
        if (state.kanbanViewMode === 'archived') ensureArchivedBoardItems();
        renderKanbanWorkspace();
    }

    function renderKanbanWorkspace() {
        const board = actions.boardByKey(context.selectedBoardKey);
        const lanesNode = el('development-kanban-lanes');
        syncKanbanHeader(board);
        if (!board) {
            el('development-kanban-board').textContent = 'No board selected';
            lanesNode.innerHTML = '<div class="development-kanban-empty">Select a board from the Development sidebar.</div>';
            return;
        }
        el('development-kanban-board').textContent = board.name || 'Untitled board';
        el('development-kanban-view-board')?.closest('.development-kanban-view-toggle')?.classList.remove('hidden');
        const isVideo = String(board.board_type || '').toLowerCase() === 'video_production';
        if (isVideo && state.kanbanViewMode === 'stages') {
            lanesNode.classList.remove('list-view');
            productionBoard.render(board, lanesNode, () => renderKanbanWorkspace());
            return;
        }
        const detail = context.boardDetails[board.key];
        if (!detail) {
            lanesNode.innerHTML = context.boardLoadErrors?.has(board.key)
                ? '<div class="development-kanban-empty" role="alert">Could not load this board. Reload to try again.</div>'
                : '<div class="development-kanban-empty">Loading board...</div>';
            return;
        }
        const lanes = detail.lanes || [];
        const archivedMode = state.kanbanViewMode === 'archived';
        lanesNode.classList.toggle('list-view', state.kanbanViewMode === 'list' || archivedMode);
        if (archivedMode) {
            lanesNode.innerHTML = renderKanbanArchivedList(board);
        } else {
            lanesNode.innerHTML = lanes.length
                ? state.kanbanViewMode === 'list'
                    ? renderKanbanListLanes(board, lanes)
                    : renderKanbanBoardLanes(board, lanes)
                : '<div class="development-kanban-empty">This board has no lanes yet. Edit the board to configure it.</div>';
        }
        bindKanbanWorkspaceInteractions(board, lanesNode);
    }

    function setKanbanStatus(message, type) {
        const node = el('development-kanban-status');
        node.textContent = message || '';
        node.classList.toggle('hidden', !message);
        node.classList.toggle('error', type === 'error');
    }

    function moveCachedKanbanTicket(board, ticket, laneId, position) {
        const detail = context.boardDetails[board.key];
        if (!detail) return false;
        let rawTicket = null;
        (detail.lanes || []).forEach((lane) => {
            const collection = Array.isArray(lane.tickets) ? lane.tickets : Array.isArray(lane.cards) ? lane.cards : null;
            if (!collection) return;
            const index = collection.findIndex((item) => String(item.id || item.key) === String(ticket.id));
            if (index >= 0) rawTicket = collection.splice(index, 1)[0];
        });
        const target = (detail.lanes || []).find((lane) => [lane.id, lane.key, lane.name].some((value) => String(value) === String(laneId)));
        if (!rawTicket || !target) return false;
        const collection = Array.isArray(target.tickets) ? target.tickets : Array.isArray(target.cards) ? target.cards : (target.tickets = []);
        collection.splice(Math.max(0, Math.min(Number(position) || 0, collection.length)), 0, rawTicket);
        actions.cacheBoardDetail(board, detail);
        renderKanbanWorkspace();
        return true;
    }

    async function forceRefreshKanbanBoard() {
        const board = actions.boardByKey(context.selectedBoardKey);
        if (!board) return;
        const external = board.provider === 'jira' || board.provider === 'trello';
        const button = el('development-kanban-refresh');
        if (button.classList.contains('refreshing')) return;
        button.classList.add('refreshing');
        setKanbanStatus(external ? `Re-syncing ${actions.providerName(board.provider)}...` : 'Refreshing board...');
        try {
            await actions.loadBoardTickets(board.key, {
                force: true,
                remote: external,
                throwOnError: true
            });
            setKanbanStatus('');
        } catch (error) {
            setKanbanStatus(error.message || `Could not refresh ${actions.providerName(board.provider)}.`, 'error');
        } finally {
            button.classList.remove('refreshing');
        }
    }

    function closeTicketContextMenu() {
        el('ticket-context-menu').classList.add('hidden');
        state.contextTicketKey = '';
    }

    function positionContextMenu(menu, event, anchor) {
        menu.classList.remove('hidden');
        const rect = anchor?.getBoundingClientRect();
        const x = event?.clientX || rect?.right || 12;
        const y = event?.clientY || rect?.bottom || 12;
        menu.style.left = `${Math.max(8, Math.min(x, window.innerWidth - menu.offsetWidth - 8))}px`;
        menu.style.top = `${Math.max(8, Math.min(y, window.innerHeight - menu.offsetHeight - 8))}px`;
        menu.focus({ preventScroll: true });
    }

    function openTicketContextMenu(event, ticketKey, anchor) {
        const board = actions.boardByKey(context.selectedBoardKey);
        const ticket = kanbanTicketByKey(ticketKey);
        if (!board || !ticket) return;
        actions.closeBoardContextMenu();
        state.contextTicketKey = ticketKey;
        const menu = el('ticket-context-menu');
        const local = board.provider === 'decisions';
        const threadButton = menu.querySelector('[data-ticket-menu-action="thread"]');
        threadButton.querySelector('.context-menu-label').textContent = kanbanThreadActionLabel(ticket);
        const doneButton = menu.querySelector('[data-ticket-menu-action="done"]');
        if (doneButton) doneButton.classList.toggle('hidden', !kanbanTicketCanMarkDone(board, ticket));
        menu.querySelector('[data-ticket-menu-action="delete"]').classList.toggle('hidden', !local);
        positionContextMenu(menu, event, anchor);
    }

    async function copyKanbanTicketDetails(ticket) {
        const files = Array.isArray(ticket.raw?.files) ? ticket.raw.files : [];
        const links = Array.isArray(ticket.raw?.links) ? ticket.raw.links : [];
        const extras = files
            .map((item) => item.url || item.download_url)
            .concat(links.map((item) => item.url))
            .filter(Boolean);
        const text = [ticket.ticket_title, ticket.text, extras.length ? `References:\n${extras.map((item) => `- ${item}`).join('\n')}` : '']
            .filter(Boolean)
            .join('\n\n');
        try {
            await navigator.clipboard.writeText(text);
            actions.toast('Ticket details copied.');
        } catch (_) {
            const input = document.createElement('textarea');
            input.value = text;
            input.style.position = 'fixed';
            input.style.opacity = '0';
            document.body.appendChild(input);
            input.select();
            document.execCommand('copy');
            input.remove();
            actions.toast('Ticket details copied.');
        }
    }

    async function runKanbanTicketAction(ticket, action) {
        if (!ticket?.ticket_id) return;
        const endpoints = {
            agent: `/tickets/tickets/${ticket.ticket_id}/send-to-cli`,
            project: `/tickets/tickets/${ticket.ticket_id}/send-to-project`
        };
        const labels = { agent: 'Codex', project: 'project' };
        const endpoint = endpoints[action];
        if (!endpoint) return;
        const boardKey = context.selectedBoardKey;
        const requestKey = `${boardKey}:${ticket.ticket_id}`;
        if (state.runningTicketActions.has(requestKey)) return;
        state.runningTicketActions.add(requestKey);
        const inCurrentDialog = () => el('kanban-ticket-dialog').open
            && context.selectedBoardKey === boardKey
            && el('kanban-ticket-form').dataset.ticketKey === ticket.key;
        const report = (message, error = false) => {
            if (context.selectedBoardKey === boardKey) setKanbanStatus(message, error ? 'error' : '');
            if (!inCurrentDialog()) return;
            const status = el('kanban-ticket-action-status');
            status.textContent = message;
            status.classList.toggle('hidden', !message);
            status.classList.toggle('error', error);
            status.setAttribute('role', error ? 'alert' : 'status');
        };
        if (inCurrentDialog()) el('kanban-ticket-run-agent').disabled = true;
        report(`Sending ticket to ${labels[action]}...`);
        try {
            const result = await actions.api(endpoint, {
                method: 'POST',
                body: action === 'agent' ? { backend_id: 'codex' } : {}
            });
            if (result?.success === false || ['blocked', 'failed', 'error'].includes(result?.status)) {
                throw new Error(result.error || result.detail || `Could not send ticket to ${labels[action]}.`);
            }
            const message = result.message || `Ticket sent to ${labels[action]}.`;
            report(message);
            actions.toast(message);
            await actions.loadBoardTickets(boardKey, { force: true });
        } catch (error) {
            report(error.message || `Could not send ticket to ${labels[action]}.`, true);
        } finally {
            state.runningTicketActions.delete(requestKey);
            if (inCurrentDialog()) el('kanban-ticket-run-agent').disabled = false;
        }
    }

    async function runTicketContextMenuAction(event) {
        const button = event.target.closest('[data-ticket-menu-action]');
        if (!button) return;
        const action = button.dataset.ticketMenuAction;
        const ticket = kanbanTicketByKey(state.contextTicketKey);
        closeTicketContextMenu();
        if (!ticket) return;
        if (action === 'open') openKanbanTicketDialog(ticket.key);
        else if (action === 'copy') await copyKanbanTicketDetails(ticket);
        else if (action === 'thread') {
            openKanbanTicketDialog(ticket.key);
            await createThreadFromKanbanTicket();
        } else if (action === 'done') {
            await markKanbanTicketDone(ticket);
        } else if (action === 'delete') {
            openKanbanTicketDialog(ticket.key);
            await deleteKanbanTicket();
        } else await runKanbanTicketAction(ticket, action);
    }

    async function openTicketRunPopover(anchor, ticketKey) {
        document.querySelector('.development-run-popover')?.remove();
        const ticket = kanbanTicketByKey(ticketKey);
        if (!ticket?.ticket_id) return;
        try {
            const data = await actions.api(`/tickets/tickets/${ticket.ticket_id}/active-run`);
            if (!data.active) {
                actions.toast('No active run found for this ticket.');
                return;
            }
            const popover = document.createElement('div');
            popover.className = 'development-run-popover';
            popover.innerHTML = `<header><strong>${actions.escapeHtml(data.workflow_name || data.ticket_title || ticket.ticket_title)}</strong><span>${actions.escapeHtml(data.status || 'running')}</span></header>${data.status_summary || data.current_step_name ? `<p>${actions.escapeHtml(data.status_summary || data.current_step_name)}</p>` : ''}${data.phase ? `<p>Phase: ${actions.escapeHtml(data.phase)}</p>` : ''}<footer><a href="${actions.escapeHtml(data.open_url || '/development/')}">Open run</a>${data.status === 'waiting' ? `<a href="${actions.escapeHtml(data.open_url || '/development/')}">Respond</a>` : ''}<button type="button" class="danger">Cancel run</button></footer>`;
            document.body.appendChild(popover);
            const rect = anchor.getBoundingClientRect();
            popover.style.left = `${Math.max(8, Math.min(rect.left, window.innerWidth - popover.offsetWidth - 8))}px`;
            popover.style.top = `${Math.max(8, Math.min(rect.bottom + 6, window.innerHeight - popover.offsetHeight - 8))}px`;
            popover.querySelector('button').addEventListener('click', async () => {
                const target = data.cancellation_target?.url;
                if (
                    !target ||
                    !(await actions.confirmAction({
                        title: 'Cancel run',
                        message: `Cancel the active run for “${ticket.ticket_title}”?`,
                        confirmLabel: 'Cancel run',
                        danger: true
                    }))
                )
                    return;
                try {
                    await actions.api(target, { method: 'POST', body: {} });
                    popover.remove();
                    await actions.loadBoardTickets(context.selectedBoardKey, {
                        force: true
                    });
                    actions.toast('Run cancelled.');
                } catch (error) {
                    actions.toast(error.message || 'Could not cancel the run.', 'error');
                }
            });
        } catch (error) {
            actions.toast(error.message || 'Could not load the active run.', 'error');
        }
    }

    function setKanbanTicketTab(tabName) {
        ['details', 'notes', 'attachments', 'todos'].forEach((name) => {
            el(`kanban-ticket-${name}-tab`).setAttribute('aria-selected', String(name === tabName));
            el(`kanban-ticket-${name}-panel`).hidden = name !== tabName;
        });
    }

    function ticketFileUrl(ticket, file) {
        return (
            file.url ||
            file.download_url ||
            file.preview_url ||
            (ticket?.ticket_id && file.id ? `/api/tickets/tickets/${ticket.ticket_id}/files/${file.id}/content` : '')
        );
    }

    function renderKanbanTicketRelations(ticket, editable) {
        const raw = ticket?.raw || {};
        const files = Array.isArray(raw.files) ? raw.files : [];
        const todos = Array.isArray(raw.todos) ? raw.todos : [];
        el('kanban-ticket-attachment-count').textContent = files.length ? String(files.length) : '';
        el('kanban-ticket-todo-count').textContent = todos.length ? String(todos.length) : '';
        el('kanban-ticket-attachments').innerHTML = files.length
            ? files
                  .map((item) => {
                      const name = item.filename || item.name || 'Attachment';
                      const mime = item.mime_type || item.type || '';
                      const url = ticketFileUrl(ticket, item);
                      const isImage = String(mime).startsWith('image/') || /\.(png|jpe?g|gif|webp|avif|svg)$/i.test(name);
                      return `<article class="kanban-ticket-attachment">${isImage && url ? `<img src="${actions.escapeHtml(url)}" alt="${actions.escapeHtml(name)}">` : '<span class="kanban-ticket-file-icon" aria-hidden="true">+</span>'}<span>${url ? `<a href="${actions.escapeHtml(url)}" target="_blank" rel="noopener"><strong>${actions.escapeHtml(name)}</strong></a>` : `<strong>${actions.escapeHtml(name)}</strong>`}<small>${actions.escapeHtml(mime || 'File')}</small></span>${editable ? `<button type="button" data-ticket-file-delete="${Number(item.id)}" aria-label="Delete file">×</button>` : ''}</article>`;
                  })
                  .join('')
            : '<p class="kanban-ticket-no-attachments">No files attached</p>';
        el('kanban-ticket-todos').innerHTML = todos.length
            ? todos
                  .map(
                      (item) =>
                          `<div class="kanban-ticket-todo-row${item.done ? ' done' : ''}"><label><input type="checkbox" data-ticket-todo-toggle="${Number(item.id)}"${item.done ? ' checked' : ''}${editable ? '' : ' disabled'}><span>${actions.escapeHtml(item.text || '')}</span></label>${editable ? `<button type="button" data-ticket-todo-delete="${Number(item.id)}" aria-label="Delete to-do">×</button>` : ''}</div>`
                  )
                  .join('')
            : '<p class="kanban-ticket-no-attachments">No to-do items</p>';
        [
            'kanban-ticket-upload',
            'kanban-ticket-todo-input',
            'kanban-ticket-add-todo'
        ].forEach((id) => {
            el(id).disabled = !editable;
        });
        el('kanban-ticket-dropzone').classList.toggle('hidden', !editable);
        el('kanban-ticket-todo-input').parentElement.classList.toggle('hidden', !editable);
    }

    function kanbanThreadActionLabel(ticket) {
        return ticket?.source_chat_id ? 'Open Thread' : 'Start Thread';
    }

    async function loadTicketWorkflowDraft() {
        const panel = el('kanban-ticket-workflow-draft');
        const ticket = currentKanbanDialogTicket();
        const boardKey = context.selectedBoardKey;
        const board = actions.boardByKey(boardKey);
        const boardId = Number(board?.local_id || board?.id);
        const ticketId = Number(ticket?.ticket_id);
        if (!panel.open || !el('kanban-ticket-dialog').open || board?.provider !== 'decisions' || !boardId || !ticketId) return;
        const request = {};
        state.workflowDraftRequest = request;
        const status = el('kanban-ticket-workflow-draft-status');
        const steps = el('kanban-ticket-workflow-draft-steps');
        const retry = el('kanban-ticket-workflow-draft-retry');
        const approve = el('kanban-ticket-workflow-draft-approve');
        const thread = el('kanban-ticket-workflow-draft-thread');
        const path = `/workflows/studio/boards/${boardId}/tickets/${ticketId}/workflow-draft`;
        const stillSelected = () => state.workflowDraftRequest === request
            && el('kanban-ticket-dialog').open && panel.open
            && context.selectedBoardKey === boardKey && currentKanbanDialogTicket()?.key === ticket.key;
        status.textContent = 'Loading draft…';
        steps.replaceChildren();
        approve.classList.add('hidden');
        thread.classList.add('hidden');
        retry.setAttribute('aria-disabled', 'true');
        const showRun = (result) => {
            const chatId = Number(result.chat_id);
            if (result.status !== 'launched' || !Number.isSafeInteger(chatId) || chatId < 1) return false;
            const label = result.run_status === 'running' && result.phase === 'initializing'
                ? 'Starting' : actions.statusLabel(result.run_status || 'running');
            status.textContent = result.warning || `Workflow run #${result.run_id} · ${label}`;
            steps.replaceChildren();
            thread.href = `/development/threads/${chatId}/`;
            thread.classList.remove('hidden');
            return true;
        };
        try {
            const result = await actions.api(path);
            if (!stillSelected()) return;
            if (showRun(result)) return;
            if (result.status === 'awaiting_review') {
                const draft = result.draft;
                status.textContent = `Awaiting review for ${result.project_name}.`;
                const assigned = Boolean(draft.workflow_id);
                const name = assigned ? `<strong>${actions.escapeHtml(draft.name)}</strong>` : '';
                const evidence = assigned ? '' : '<p>Record the check and result for each step.</p>';
                steps.innerHTML = `${name}<p>${actions.escapeHtml(draft.reason)}</p><ol>${draft.steps.map(
                    (step, index) => {
                        const start = assigned && index === draft.start_step_position && index > 0 ? ' (Starts here)' : '';
                        const detail = step.detail && step.detail !== step.instruction
                            ? `<p>${actions.escapeHtml(step.detail)}</p>` : '';
                        return `<li>${actions.escapeHtml(step.instruction)}${start}${detail}</li>`;
                    }
                ).join('')}</ol>${evidence}`;
                if (draft.omitted_steps > 0) {
                    const remaining = document.createElement('p');
                    remaining.textContent = `${draft.omitted_steps} additional checklist items are outside this draft.`;
                    steps.append(remaining);
                } else if (result.candidate_id && draft.checklist_revision) {
                    approve.disabled = false;
                    approve.textContent = 'Approve and launch';
                    approve.classList.remove('hidden');
                    approve.onclick = async () => {
                        if (!stillSelected() || approve.disabled || approve.classList.contains('hidden')) return;
                        approve.disabled = true;
                        approve.textContent = 'Launching…';
                        retry.setAttribute('aria-disabled', 'true');
                        status.textContent = 'Launching approved workflow…';
                        try {
                            const launched = await actions.api(`${path}/approve`, {
                                method: 'POST', body: { approved: true, candidate_id: result.candidate_id, revision: draft.checklist_revision }
                            });
                            if (stillSelected() && !showRun(launched)) status.textContent = 'Launch could not be confirmed. Refresh the draft to check its status.';
                        } catch (error) {
                            if (stillSelected()) {
                                steps.replaceChildren();
                                status.textContent = [404, 409, 422].includes(error.status)
                                    ? error.message : 'Launch could not be confirmed. Refresh the draft to check its status.';
                            }
                        } finally {
                            if (stillSelected()) {
                                approve.classList.add('hidden');
                                retry.removeAttribute('aria-disabled');
                            }
                        }
                    };
                }
            } else if (result.status === 'unconfirmed') {
                status.textContent = 'A workflow was approved, but its run could not be confirmed.';
            } else if (result.status === 'stale') {
                status.textContent = 'This draft is out of date. Ask the orchestrator to scan this board again.';
            } else if (result.status === 'blocked') {
                status.textContent = result.error;
            } else if (result.status === 'unavailable') {
                status.textContent = 'Link this ticket to an active project to review a workflow draft.';
            } else {
                status.textContent = 'There is no saved workflow draft for this ticket.';
            }
        } catch (_) {
            if (stillSelected()) status.textContent = 'Could not load the workflow draft. Try again.';
        } finally {
            if (stillSelected()) {
                retry.classList.remove('hidden');
                retry.removeAttribute('aria-disabled');
            }
        }
    }

    async function showTicketPlanSources(board, ticket) {
        const panel = el('kanban-ticket-plan-sources');
        const status = panel.querySelector('[role="status"]');
        const list = panel.querySelector('ul');
        const link = panel.querySelector('a');
        const request = {};
        state.planSourceRequest = request;
        panel.hidden = board.provider !== 'decisions' || ticket?.raw?.source_provider !== 'plan'
            || !/^plan:[1-9][0-9]*:task:.+$/.test(ticket.raw.source_external_id || '');
        if (panel.hidden) return;
        status.textContent = 'Checking Plan revisions…';
        list.replaceChildren();
        list.hidden = true;
        link.hidden = true;
        const selected = () => el('kanban-ticket-dialog').open
            && state.planSourceRequest === request && context.selectedBoardKey === board.key;
        try {
            const detail = await actions.api(`/tickets/tickets/${ticket.ticket_id}`);
            if (!selected()) return;
            const sources = detail.plan_sources;
            if (Number(detail.id) !== Number(ticket.ticket_id) || Number(detail.board_id) !== Number(board.id)
                || !sources || !['current', 'changed'].includes(sources.status)) {
                status.textContent = 'The saved Plan revisions could not be verified.';
                return;
            }
            status.textContent = sources.status === 'changed'
                ? 'Plan sources changed since this ticket was built.'
                : 'This ticket uses the current saved Plan revisions.';
            for (const source of sources.changes.slice(0, 5)) {
                const row = document.createElement('li');
                row.textContent = source.current_revision === null
                    ? `Source item #${source.item_id} is unavailable (built from revision ${source.built_revision}).`
                    : `${source.title}: revision ${source.built_revision} to ${source.current_revision}`;
                list.append(row);
            }
            if (sources.changes.length > 5) {
                const row = document.createElement('li');
                row.textContent = `${sources.changes.length - 5} more changed sources`;
                list.append(row);
            }
            list.hidden = !list.children.length;
            if (sources.status === 'changed') {
                link.href = `/development/boards/decisions/${Number(board.id)}/plan/`;
                link.hidden = false;
            }
        } catch (_) {
            if (selected()) status.textContent = 'Could not check Plan revisions. Reopen this ticket to try again.';
        }
    }

    async function loadLegacyTicketRecovery(ticket, prepare = null) {
        if (!ticket?.ticket_id) return;
        const boardKey = context.selectedBoardKey;
        const panel = el('kanban-ticket-legacy-recovery');
        const request = {};
        state.legacyRecoveryRequest = request;
        const current = () => state.legacyRecoveryRequest === request && context.selectedBoardKey === boardKey
            && el('kanban-ticket-dialog').open && currentKanbanDialogTicket()?.key === ticket.key;
        const status = el('kanban-ticket-legacy-status');
        const refresh = el('kanban-ticket-legacy-refresh');
        const approve = el('kanban-ticket-legacy-prepare');
        const thread = el('kanban-ticket-legacy-thread');
        const refreshing = document.activeElement === refresh;
        const path = `/tickets/tickets/${ticket.ticket_id}/validation`;
        refresh.disabled = approve.disabled = true;
        try {
            if (prepare) {
                await actions.api(`${path}/prepare-fresh-run`, {
                    method: 'POST',
                    headers: { 'X-Decisions-Actor': 'user', 'X-Decisions-User-Action': 'click' },
                    body: prepare,
                });
            }
            const result = await actions.api(path);
            if (!current()) return;
            const recovery = result?.validation?.legacy_recovery;
            panel.hidden = !recovery;
            if (!recovery) return;
            const waiting = !recovery.prepared && !recovery.turn_id;
            el('kanban-ticket-legacy-command-field').hidden = !waiting;
            el('kanban-ticket-legacy-command').textContent = recovery.approval_text || '';
            el('kanban-ticket-legacy-copy').classList.toggle('hidden', !waiting);
            thread.href = `/development/threads/${Number(recovery.source_chat_id)}/`;
            thread.classList.toggle('hidden', !waiting);
            refresh.classList.toggle('hidden', !waiting);
            approve.classList.toggle('hidden', waiting || recovery.prepared);
            approve.onclick = () => loadLegacyTicketRecovery(ticket, {
                turn_id: recovery.turn_id, packet_sha256: recovery.packet_sha256,
            });
            status.setAttribute('role', 'status');
            status.textContent = recovery.prepared
                ? 'Recovery prepared. The old packet will be preserved when a fresh run starts.'
                : waiting
                    ? 'Post the approval text in the linked thread, then check for approval here.'
                    : 'The linked approval matches this packet. Preparing recovery keeps the old evidence and leaves the ticket in its current lane.';
            if (prepare && recovery.prepared) panel.querySelector('summary').focus({ preventScroll: true });
            if (refreshing && !waiting && !recovery.prepared) {
                approve.disabled = false;
                approve.focus({ preventScroll: true });
            }
        } catch (error) {
            if (current() && !panel.hidden) {
                status.setAttribute('role', 'alert');
                status.textContent = error.message || 'Could not check legacy QA evidence.';
                refresh.classList.remove('hidden');
                if (prepare && error.status === 409) {
                    approve.classList.add('hidden');
                    refresh.disabled = false;
                    refresh.focus({ preventScroll: true });
                }
            }
        } finally {
            if (current()) refresh.disabled = approve.disabled = false;
        }
    }

    async function copyLegacyApproval() {
        const command = el('kanban-ticket-legacy-command');
        const status = el('kanban-ticket-legacy-status');
        try {
            await navigator.clipboard.writeText(command.textContent);
            status.textContent = 'Approval text copied. Post it in the linked thread.';
        } catch (_) {
            command.focus();
            const range = document.createRange();
            range.selectNodeContents(command);
            const selection = window.getSelection();
            selection.removeAllRanges();
            selection.addRange(range);
            status.textContent = 'Approval text selected. Copy it and post it in the linked thread.';
        }
    }

    function openKanbanTicketDialog(ticketKey, laneId) {
        const board = actions.boardByKey(context.selectedBoardKey);
        if (!board) return;
        const ticket = ticketKey ? kanbanTicketByKey(ticketKey) : null;
        const creating = !ticket;
        const externalExisting = board.provider !== 'decisions' && !creating;
        const externalEditable = externalExisting && (board.provider === 'jira' || board.provider === 'trello');
        const lanes = kanbanLanes();
        const form = el('kanban-ticket-form');
        form.dataset.ticketKey = ticket?.key || '';
        form.dataset.creating = String(creating);
        state.ticketThreadRequest = null;
        el('kanban-ticket-action-status').textContent = '';
        el('kanban-ticket-action-status').classList.add('hidden');
        el('kanban-ticket-run-agent').disabled = state.runningTicketActions.has(`${context.selectedBoardKey}:${ticket?.ticket_id}`);
        el('kanban-ticket-id').value = ticket?.id || '';
        el('kanban-ticket-provider').classList.add('hidden');
        el('kanban-ticket-heading').textContent = creating ? 'New ticket' : ticket.ticket_title;
        el('kanban-ticket-title').value = ticket?.ticket_title || '';
        el('kanban-ticket-description').value = ticket?.text || '';
        el('kanban-ticket-priority').value = ticket?.priority || 'medium';
        el('kanban-ticket-complexity').value = String(ticket?.complexity || 'moderate').toLowerCase() === 'medium' ? 'moderate' : (ticket?.complexity || 'moderate');
        el('kanban-ticket-lane').innerHTML = lanes
            .map(
                (lane) =>
                    `<option value="${actions.escapeHtml(lane.id || lane.key || lane.name)}">${actions.escapeHtml(lane.name || lane.title || 'Untitled lane')}</option>`
            )
            .join('');
        el('kanban-ticket-lane').value = String(
            ticket?.lane_id || laneId || kanbanIntakeLane(lanes)?.id || lanes[0]?.id || lanes[0]?.key || lanes[0]?.name || ''
        );
        ['kanban-ticket-title', 'kanban-ticket-description', 'kanban-ticket-priority'].forEach((id) => {
            el(id).disabled = externalExisting && !externalEditable;
        });
        el('kanban-ticket-lane').disabled = externalExisting;
        el('kanban-ticket-complexity').disabled = externalExisting;
        el('kanban-ticket-complexity-field').classList.toggle('hidden', board.provider !== 'decisions');
        el('kanban-ticket-save').classList.toggle('hidden', externalExisting && !externalEditable);
        el('kanban-ticket-delete').classList.toggle('hidden', creating || board.provider !== 'decisions');
        const createThreadButton = el('kanban-ticket-create-thread');
        createThreadButton.classList.toggle('hidden', creating);
        createThreadButton.textContent = kanbanThreadActionLabel(ticket);
        createThreadButton.disabled = false;
        const raw = ticket?.raw || {};
        const materialRows = Array.isArray(raw.attachments) && raw.attachments.length ? raw.attachments : raw.files || [];
        setKanbanTicketTab('details');
        el('kanban-ticket-tabs').classList.toggle('hidden', creating);
        el('kanban-ticket-notes-tab').classList.toggle('hidden', externalExisting);
        el('kanban-ticket-todos-tab').classList.toggle('hidden', externalExisting);
        loadKanbanTicketNote(raw.context_notes || '', externalExisting);
        if (Array.isArray(raw.attachments) && raw.attachments.length && (!Array.isArray(raw.files) || !raw.files.length)) raw.files = materialRows;
        renderKanbanTicketRelations(ticket, Boolean(ticket && board.provider === 'decisions'));
        const sourceLink = el('kanban-ticket-source-link');
        sourceLink.classList.toggle('hidden', !ticket?.external_url);
        sourceLink.href = ticket?.external_url || '#';
        const localExisting = Boolean(ticket && board.provider === 'decisions');
        state.legacyRecoveryRequest = null;
        const recovery = el('kanban-ticket-legacy-recovery');
        recovery.hidden = true;
        recovery.open = false;
        el('kanban-ticket-legacy-prepare').onclick = null;
        const workflowDraft = el('kanban-ticket-workflow-draft');
        state.workflowDraftRequest = null;
        workflowDraft.open = false;
        workflowDraft.hidden = !localExisting;
        el('kanban-ticket-workflow-draft-status').textContent = '';
        el('kanban-ticket-workflow-draft-steps').replaceChildren();
        el('kanban-ticket-workflow-draft-retry').classList.add('hidden');
        el('kanban-ticket-workflow-draft-retry').removeAttribute('aria-disabled');
        el('kanban-ticket-workflow-draft-approve').classList.add('hidden');
        el('kanban-ticket-workflow-draft-approve').onclick = null;
        el('kanban-ticket-workflow-draft-thread').classList.add('hidden');
        const detail = context.boardDetails[board.key] || {};
        el('kanban-ticket-run-agent').classList.toggle('hidden', !localExisting || !(raw.linked_project_id || detail.default_project_id || board.project_id));
        el('kanban-ticket-dialog').showModal();
        if (localExisting) void loadLegacyTicketRecovery(ticket);
        void showTicketPlanSources(board, ticket);
        if (!externalExisting || externalEditable) window.setTimeout(() => el('kanban-ticket-title').focus(), 0);
    }

    async function saveKanbanTicket(event) {
        event.preventDefault();
        const board = actions.boardByKey(context.selectedBoardKey);
        if (!board) return;
        const form = el('kanban-ticket-form');
        const creating = form.dataset.creating === 'true';
        const title = el('kanban-ticket-title').value.trim();
        if (!title) return;
        const body = {
            title,
            description: el('kanban-ticket-description').value.trim(),
            lane_id: board.provider === 'decisions' ? Number(el('kanban-ticket-lane').value) : el('kanban-ticket-lane').value,
            priority: el('kanban-ticket-priority').value
        };
        if (board.provider === 'decisions') {
            body.complexity = el('kanban-ticket-complexity').value;
            const note = currentKanbanTicketNote();
            // Only send the note when the user changed it, so stored JSON is never rewritten silently.
            if (creating || noteChanged(state.noteOriginal, note)) body.context_notes = note.trim();
        }
        try {
            if (board.provider === 'decisions') {
                const ticketId = Number(el('kanban-ticket-id').value || 0);
                await actions.api(creating ? '/tickets/tickets' : `/tickets/tickets/${ticketId}`, { method: creating ? 'POST' : 'PUT', body });
            } else if (creating) {
                await actions.api(
                    `/tickets/external-boards/${encodeURIComponent(board.provider)}/${encodeURIComponent(board.external_id || board.id)}/create-ticket`,
                    { method: 'POST', body }
                );
            } else {
                await actions.api(
                    `/tickets/external-boards/${encodeURIComponent(board.provider)}/${encodeURIComponent(board.external_id || board.id)}/update-ticket`,
                    {
                        method: 'PUT',
                        body: {
                            ...body,
                            ticket_id: String(el('kanban-ticket-id').value || '')
                        }
                    }
                );
            }
            el('kanban-ticket-dialog').close();
            await actions.loadBoardTickets(board.key, {
                force: true,
                remote: board.provider !== 'decisions'
            });
            actions.toast(creating ? 'Ticket created.' : 'Ticket updated.');
        } catch (error) {
            actions.toast(error.message || 'Could not save the ticket.', 'error');
        }
    }

    function currentKanbanDialogTicket() {
        return kanbanTicketByKey(el('kanban-ticket-form').dataset.ticketKey);
    }

    async function refreshKanbanTicketRelations(ticketKey) {
        await actions.loadBoardTickets(context.selectedBoardKey, { force: true });
        const ticket = kanbanTicketByKey(ticketKey);
        if (ticket) renderKanbanTicketRelations(ticket, actions.boardByKey(context.selectedBoardKey)?.provider === 'decisions');
    }

    function renderKanbanTicketNoteMode() {
        const structured = state.noteMode === 'fields' && state.noteJson;
        el('kanban-ticket-notes-toolbar').classList.toggle('hidden', !state.noteJson);
        el('kanban-ticket-notes-fields').classList.toggle('hidden', !structured);
        el('kanban-ticket-context-notes-field').classList.toggle('hidden', Boolean(structured));
        el('kanban-ticket-notes-mode').textContent = structured ? 'Edit as text' : 'Readable view';
    }

    function loadKanbanTicketNote(text, readOnly) {
        const parsed = parseNoteJson(text);
        state.noteOriginal = String(text || '');
        state.noteJson = parsed.kind === 'json' ? parsed.value : null;
        state.noteMode = state.noteJson ? 'fields' : 'text';
        el('kanban-ticket-context-notes').value = state.noteOriginal;
        el('kanban-ticket-context-notes').readOnly = readOnly;
        el('kanban-ticket-notes-fields').innerHTML = state.noteJson
            ? noteFieldsHtml(flattenNote(state.noteJson), actions.escapeHtml, { readOnly })
            : '';
        renderKanbanTicketNoteMode();
    }

    function currentKanbanTicketNote() {
        if (state.noteMode === 'fields' && state.noteJson) {
            return serializeNote(state.noteOriginal, state.noteJson, collectNoteEdits(el('kanban-ticket-notes-fields')));
        }
        return el('kanban-ticket-context-notes').value;
    }

    function toggleKanbanTicketNoteMode() {
        if (!state.noteJson) return;
        if (state.noteMode === 'fields') {
            el('kanban-ticket-context-notes').value = currentKanbanTicketNote();
            state.noteMode = 'text';
        } else {
            const parsed = parseNoteJson(el('kanban-ticket-context-notes').value);
            if (parsed.kind !== 'json') {
                actions.toast('The text is not valid JSON, so it stays in text view.', 'error');
                return;
            }
            // Re-base the readable view on the edited text; original stays for change detection.
            state.noteJson = parsed.value;
            el('kanban-ticket-notes-fields').innerHTML = noteFieldsHtml(flattenNote(parsed.value), actions.escapeHtml, { readOnly: el('kanban-ticket-context-notes').readOnly });
            state.noteMode = 'fields';
        }
        renderKanbanTicketNoteMode();
    }

    async function uploadKanbanTicketFiles(files) {
        const ticket = currentKanbanDialogTicket();
        if (!ticket?.ticket_id || !files?.length) return;
        try {
            for (const file of files) {
                const body = new FormData();
                body.append('file', file);
                await actions.api(`/tickets/tickets/${ticket.ticket_id}/files`, {
                    method: 'POST',
                    body
                });
            }
            el('kanban-ticket-file-input').value = '';
            await refreshKanbanTicketRelations(ticket.key);
            actions.toast(`${files.length} file${files.length === 1 ? '' : 's'} uploaded.`);
        } catch (error) {
            actions.toast(error.message || 'Could not upload the file.', 'error');
        }
    }

    async function addKanbanTicketTodo() {
        const ticket = currentKanbanDialogTicket();
        const text = el('kanban-ticket-todo-input').value.trim();
        if (!ticket?.ticket_id || !text) return;
        try {
            await actions.api(`/tickets/tickets/${ticket.ticket_id}/todos`, {
                method: 'POST',
                body: { text }
            });
            el('kanban-ticket-todo-input').value = '';
            await refreshKanbanTicketRelations(ticket.key);
        } catch (error) {
            actions.toast(error.message || 'Could not add the to-do item.', 'error');
        }
    }

    async function handleKanbanTicketRelationClick(event) {
        const ticket = currentKanbanDialogTicket();
        if (!ticket?.ticket_id) return;
        const fileDelete = event.target.closest('[data-ticket-file-delete]');
        const todoDelete = event.target.closest('[data-ticket-todo-delete]');
        try {
            if (fileDelete)
                await actions.api(`/tickets/tickets/${ticket.ticket_id}/files/${Number(fileDelete.dataset.ticketFileDelete)}`, { method: 'DELETE' });
            else if (todoDelete)
                await actions.api(`/tickets/tickets/${ticket.ticket_id}/todos/${Number(todoDelete.dataset.ticketTodoDelete)}`, { method: 'DELETE' });
            else return;
            await refreshKanbanTicketRelations(ticket.key);
        } catch (error) {
            actions.toast(error.message || 'Could not remove the item.', 'error');
        }
    }

    async function handleKanbanTicketTodoChange(event) {
        const checkbox = event.target.closest('[data-ticket-todo-toggle]');
        const ticket = currentKanbanDialogTicket();
        if (!checkbox || !ticket?.ticket_id) return;
        try {
            await actions.api(`/tickets/tickets/${ticket.ticket_id}/todos/${Number(checkbox.dataset.ticketTodoToggle)}`, {
                method: 'PUT',
                body: { done: checkbox.checked }
            });
            await refreshKanbanTicketRelations(ticket.key);
        } catch (error) {
            checkbox.checked = !checkbox.checked;
            actions.toast(error.message || 'Could not update the to-do item.', 'error');
        }
    }

    async function deleteKanbanTicket() {
        const board = actions.boardByKey(context.selectedBoardKey);
        const ticket = kanbanTicketByKey(el('kanban-ticket-form').dataset.ticketKey);
        if (!board || board.provider !== 'decisions' || !ticket) return;
        el('kanban-ticket-dialog').close();
        const linkedChatId = Number(ticket.source_chat_id || 0) || null;
        const decision = await actions.confirmAction({
            title: 'Delete ticket',
            message: `Delete “${ticket.ticket_title}” from this board? Its incoming messages will become available for another snapshot.`,
            confirmLabel: 'Delete',
            danger: true,
            checkbox: linkedChatId ? { label: 'Also delete linked thread', checked: true } : null
        });
        const confirmed = typeof decision === 'object' ? decision.confirmed : decision;
        const deleteThread = Boolean(linkedChatId && typeof decision === 'object' && decision.checked);
        if (!confirmed) {
            openKanbanTicketDialog(ticket.key);
            return;
        }
        try {
            const result = await actions.api(`/tickets/tickets/${Number(ticket.id)}${deleteThread ? '?delete_thread=true' : ''}`, { method: 'DELETE' });
            const deletedThreadId = Number(result?.deleted_thread_id || (deleteThread ? linkedChatId : 0)) || null;
            if (deletedThreadId) {
                context.chats = context.chats.filter((chat) => Number(chat.id) !== deletedThreadId);
                context.archivedChats = context.archivedChats.filter((chat) => Number(chat.id) !== deletedThreadId);
                if (Number(context.currentChat?.id) === deletedThreadId) {
                    context.currentChat = null;
                    context.currentWorkflow = null;
                    context.currentRun = null;
                }
                actions.renderSidebar();
            }
            await actions.loadBoardTickets(board.key, { force: true, remote: false });
            actions.toast(deleteThread ? 'Ticket and linked thread deleted.' : 'Ticket deleted.');
        } catch (error) {
            actions.toast(error.message || 'Could not delete the ticket.', 'error');
        }
    }

    function isCompleteLaneName(name) {
        return ['complete', 'done', 'completed', 'closed', 'shipped'].includes(String(name || '').trim().toLowerCase());
    }

    function kanbanDoneLane(lanes) {
        const list = Array.isArray(lanes) ? lanes : [];
        const named = list.find((lane) => isCompleteLaneName(lane.name || lane.title));
        if (named) return named;
        return list.length ? list[list.length - 1] : null;
    }

    function kanbanTicketCanMarkDone(board, ticket) {
        if (!board || !ticket) return false;
        const laneId = ticket.lane_id;
        if (laneId == null || laneId === '') return false;
        const lanes = (context.boardDetails[board.key] || {}).lanes || [];
        const current = lanes.find((lane) => [lane.id, lane.key, lane.name].some((value) => String(value) === String(laneId)));
        if (!current) return false;
        const target = kanbanDoneLane(lanes);
        if (!target) return false;
        const targetId = target.id || target.key || target.name;
        if (String(laneId) === String(targetId) || isCompleteLaneName(current.name || current.title)) return false;
        return true;
    }

    async function markKanbanTicketDone(ticket, boardKey) {
        const board = actions.boardByKey(boardKey || context.selectedBoardKey);
        if (!kanbanTicketCanMarkDone(board, ticket)) return;
        const lanes = (context.boardDetails[board.key] || {}).lanes || [];
        const target = kanbanDoneLane(lanes);
        const laneId = target.id || target.key || target.name;
        const collection = Array.isArray(target.tickets) ? target.tickets : Array.isArray(target.cards) ? target.cards : [];
        await moveKanbanTicket(ticket.key, laneId, collection.length, board.key);
        await actions.loadBoardTickets(board.key, { force: true, remote: false });
    }

    function linkedTicketForChat(chat) {
        if (!chat) return { board: null, ticket: null };
        const board = actions.boardByKey(chat.development_board_key) || actions.boardForProject(chat.project_id) || null;
        if (!board) return { board: null, ticket: null };
        const tickets = context.boardTickets[board.key] || [];
        const ticketId = Number(chat.development_ticket_id || chat.development?.ticket_id || 0);
        const ticketKey = String(chat.development_board_ticket_key || '');
        const ticket = tickets.find((item) => (ticketKey && item.key === ticketKey) || (ticketId && Number(item.ticket_id || item.id) === ticketId)) || null;
        return { board, ticket };
    }

    function chatHasKanbanTicketLink(chat) {
        return Boolean(chat && (chat.development_ticket_id || chat.development?.ticket_id || chat.development_board_ticket_key));
    }

    function canMarkLinkedTicketDone(chat) {
        const { board, ticket } = linkedTicketForChat(chat);
        return kanbanTicketCanMarkDone(board, ticket);
    }

    async function prepareLinkedTicketDone(chat) {
        if (!chatHasKanbanTicketLink(chat)) return false;
        const board = actions.boardByKey(chat.development_board_key) || actions.boardForProject(chat.project_id) || null;
        if (!board) return false;
        if (!context.boardDetails[board.key]) await actions.loadBoardTickets(board.key);
        return canMarkLinkedTicketDone(chat);
    }

    async function markLinkedTicketDone(chat) {
        if (!(await prepareLinkedTicketDone(chat))) return;
        const { board, ticket } = linkedTicketForChat(chat);
        await markKanbanTicketDone(ticket, board.key);
    }

    async function moveKanbanTicket(ticketKey, laneId, position, boardKey) {
        const board = actions.boardByKey(boardKey || context.selectedBoardKey);
        const ticket = (board && (context.boardTickets[board.key] || []).find((item) => item.key === ticketKey)) || kanbanTicketByKey(ticketKey);
        if (!board || !ticket || String(ticket.lane_id) === String(laneId)) return;
        const previousDetail = JSON.parse(JSON.stringify(context.boardDetails[board.key] || {}));
        moveCachedKanbanTicket(board, ticket, laneId, position);
        setKanbanStatus('Moving ticket...');
        try {
            if (board.provider === 'decisions') {
                await actions.api(`/tickets/tickets/${Number(ticket.id)}/move`, {
                    method: 'PUT',
                    headers: { 'X-Decisions-Actor': 'user' },
                    body: { lane_id: Number(laneId), position }
                });
            } else {
                await actions.api(
                    `/tickets/external-boards/${encodeURIComponent(board.provider)}/${encodeURIComponent(board.external_id || board.id)}/move-ticket`,
                    {
                        method: 'PUT',
                        body: {
                            ticket_id: String(ticket.id),
                            target_lane_id: String(laneId),
                            position
                        }
                    }
                );
            }
            setKanbanStatus('');
        } catch (error) {
            actions.cacheBoardDetail(board, previousDetail);
            renderKanbanWorkspace();
            setKanbanStatus(error.message || 'Could not move the ticket.', 'error');
            window.setTimeout(() => setKanbanStatus(''), 3500);
        }
    }

    async function createThreadFromKanbanTicket() {
        const ticket = kanbanTicketByKey(el('kanban-ticket-form').dataset.ticketKey);
        const boardKey = context.selectedBoardKey;
        const board = actions.boardByKey(boardKey);
        if (!ticket || !board || state.ticketThreadRequest) return;
        if (board.provider !== 'decisions' && ticket.source_chat_id
                && context.chats.some((chat) => Number(chat.id) === Number(ticket.source_chat_id))) {
            el('kanban-ticket-dialog').close();
            await actions.loadChat(Number(ticket.source_chat_id));
            return;
        }
        const button = el('kanban-ticket-create-thread');
        const dialog = el('kanban-ticket-dialog');
        const request = {};
        state.ticketThreadRequest = request;
        const stillSelected = () => state.ticketThreadRequest === request && dialog.open
            && context.selectedBoardKey === boardKey && el('kanban-ticket-form').dataset.ticketKey === ticket.key;
        const report = el('kanban-ticket-action-status');
        report.textContent = '';
        report.classList.add('hidden');
        report.classList.remove('error');
        report.setAttribute('role', 'status');
        button.disabled = true;
        button.textContent = ticket.source_chat_id && board.provider === 'decisions' ? 'Checking thread…' : 'Preparing...';
        try {
            if (board.provider === 'decisions') {
                const expected = ticket.source_chat_id ? `?expected_chat_id=${Number(ticket.source_chat_id)}` : '';
                const boardId = Number(board.local_id || board.id);
                const thread = await actions.api(`/tickets/boards/${boardId}/tickets/${Number(ticket.id)}/development-thread${expected}`);
                if (!stillSelected()) return;
                if (Number.isSafeInteger(thread?.chat_id) && thread.chat_id > 0
                        && (!expected || thread.chat_id === Number(ticket.source_chat_id))) {
                    dialog.close();
                    await actions.loadChat(thread.chat_id);
                    return;
                }
                if (expected || thread?.chat_id !== null) throw new Error('The ticket’s thread link could not be confirmed.');
            }
            const local = board.provider === 'decisions';
            const projectId = local
                ? ticket.raw?.linked_project_id ?? context.boardDetails[boardKey]?.default_project_id ?? board.project_id
                : board.project_id;
            const draft = await actions.api('/tickets/thread-draft', {
                method: 'POST',
                body: {
                    provider: board.provider,
                    board_id: String(board.external_id || board.local_id || board.id),
                    ticket_id: String(ticket.id),
                    project_id: projectId || undefined
                }
            });
            if (!stillSelected()) return;
            context.attachments = [];
            dialog.close();
            actions.startBoardDevelopment(boardKey, local ? { projectId: draft.project_id } : undefined);
            context.attachments.unshift({
                ...ticket,
                label: ticket.ticket_title,
                board_ticket_key: ticket.key,
                sourceLabel: `${actions.providerName(ticket.source)} · ${ticket.lane_name || 'No lane'}`,
                suppress_prompt_context: true,
                hidden_chip: true
            });
            (draft.attachments || []).forEach((item) =>
                context.attachments.push({
                    key: `file:${item.path}`,
                    label: item.name || 'Attachment',
                    text: `Attached local file: ${item.path}\nMIME type: ${item.mime_type || 'application/octet-stream'}\nUse this file as input to the requested work.`,
                    reference: item.path,
                    source: 'file',
                    kind: 'file',
                    mime_type: item.mime_type || 'application/octet-stream',
                    size: Number(item.size || 0),
                    sourceLabel: String(item.mime_type || '').startsWith('image/') ? 'Image' : 'File'
                })
            );
            el('task-prompt').value = draft.prompt || ticket.ticket_title || '';
            actions.resizePrompt();
            actions.syncTicketSelect();
            actions.renderAttachments();
            el('task-prompt').focus();
            if ((draft.warnings || []).length) actions.toast(draft.warnings[0], 'error');
        } catch (error) {
            if (stillSelected()) {
                report.textContent = error.message || 'Could not prepare the ticket thread.';
                report.setAttribute('role', 'alert');
                report.classList.remove('hidden');
                report.classList.add('error');
            }
        } finally {
            if (stillSelected()) {
                button.disabled = false;
                button.textContent = kanbanThreadActionLabel(ticket);
                button.focus({ preventScroll: true });
            }
            if (state.ticketThreadRequest === request) state.ticketThreadRequest = null;
        }
    }

    function bindEvents() {
        el('development-kanban-refresh').addEventListener('click', forceRefreshKanbanBoard);
        el('development-kanban-view-board').addEventListener('click', () => setKanbanViewMode('board'));
        el('development-kanban-view-list').addEventListener('click', () => setKanbanViewMode('list'));
        el('development-kanban-view-stages')?.addEventListener('click', () => setKanbanViewMode('stages'));
        el('development-kanban-more').addEventListener('click', (event) => {
            event.stopPropagation();
            actions.openBoardContextMenu(event, context.selectedBoardKey);
        });
        el('kanban-workspace').addEventListener('contextmenu', (event) => {
            if (event.target.closest('[data-kanban-ticket]')) return;
            event.preventDefault();
            actions.openBoardContextMenu(event, context.selectedBoardKey);
        });
        el('ticket-context-menu').addEventListener('click', runTicketContextMenuAction);
        el('kanban-ticket-form').addEventListener('submit', saveKanbanTicket);
        el('kanban-ticket-workflow-draft').addEventListener('toggle', loadTicketWorkflowDraft);
        el('kanban-ticket-legacy-refresh').addEventListener('click', () => loadLegacyTicketRecovery(currentKanbanDialogTicket()));
        el('kanban-ticket-legacy-copy').addEventListener('click', copyLegacyApproval);
        el('kanban-ticket-workflow-draft-retry').addEventListener('click', (event) => {
            if (event.currentTarget.getAttribute('aria-disabled') !== 'true') loadTicketWorkflowDraft();
        });
        el('kanban-ticket-details-tab').addEventListener('click', () => setKanbanTicketTab('details'));
        el('kanban-ticket-notes-tab').addEventListener('click', () => setKanbanTicketTab('notes'));
        el('kanban-ticket-attachments-tab').addEventListener('click', () => setKanbanTicketTab('attachments'));
        el('kanban-ticket-todos-tab').addEventListener('click', () => setKanbanTicketTab('todos'));
        el('kanban-ticket-create-thread').addEventListener('click', createThreadFromKanbanTicket);
        el('kanban-ticket-run-agent').addEventListener('click', () => runKanbanTicketAction(currentKanbanDialogTicket(), 'agent'));
        el('kanban-ticket-delete').addEventListener('click', deleteKanbanTicket);
        el('kanban-ticket-notes-mode').addEventListener('click', toggleKanbanTicketNoteMode);
        bindFileDropZone(el('kanban-ticket-dropzone'), uploadKanbanTicketFiles, el('kanban-ticket-file-input'));
        el('kanban-ticket-file-input').addEventListener('change', (event) => uploadKanbanTicketFiles(Array.from(event.target.files || [])));
        el('kanban-ticket-add-todo').addEventListener('click', addKanbanTicketTodo);
        el('kanban-ticket-attachments').addEventListener('click', handleKanbanTicketRelationClick);
        el('kanban-ticket-todos').addEventListener('click', handleKanbanTicketRelationClick);
        el('kanban-ticket-todos').addEventListener('change', handleKanbanTicketTodoChange);
    }
    return {
        bindEvents,
        canMarkLinkedTicketDone,
        closeTicketContextMenu,
        kanbanCardHtml,
        forceRefreshKanbanBoard,
        getKanbanViewMode,
        markLinkedTicketDone,
        openKanbanTicketDialog,
        prepareLinkedTicketDone,
        renderKanbanWorkspace,
        setKanbanViewMode
    };
}
