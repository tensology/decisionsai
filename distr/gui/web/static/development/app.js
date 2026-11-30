import { installTooltipPortal } from '../shared/tooltip_portal.js?v=20261123-sidebar-read';
import { createReports } from './reports/index.js?v=20261114-reports-cache1';
import { createThreadLiveUpdates } from './threads/live.js?v=20261114-thread-stream1';
import { createThreadSession } from './threads/session.js?v=20261115-workflow-display';
import { createCatalogLoader } from './shell/catalog.js';
import { installNavigationGuard } from './shell/navigation-guard.js';
import { catalogModels, providerLabel } from './shared/models.js';
import { createPlanning } from './planning/index.js?v=20261130-stencil-comparisons';
import { seedPlanHistory } from './planning/back.js?v=20261102-verify';
import { planCrumbs, renderPlanCrumbs, clearPlanCrumbs } from './planning/breadcrumb.js?v=20261111-nav-apply-chrome4';
import { setOverflowLabel } from './shared/overflow-names.js?v=20261111-overflow-names3';
import { rememberBoardThread, boardLastThread, rememberBoardSection, boardLastSection, boardViewOptions, boardViewSwitchHtml, projectClickTarget } from './planning/view-switch.js?v=20261111-nav-apply-chrome3';

import { createSidebar } from './sidebar/index.js?v=20261125-jira-badge';

import { createAutomations } from './automations/index.js?v=20261113-calendar-page1';

import { createIncoming } from './incoming/index.js?v=20261118-message-copy';
import { fileDropZoneHtml, proposalThreadToast } from './shared/ticket-modal.js?v=20261111-thread-recovery';

import { createWorkflows } from './workflows/index.js?v=20261120-wfplan';

import { createBoards } from './boards/index.js?v=20261123-menu-consistency';

import { createTerminals, terminalProjectActionIcon } from './terminals/index.js?v=20261110-startup-only1';

import { createThreadsTranscript } from './threads/transcript/index.js?v=20261120-ux4';
import { openSourceReply } from './threads/source-reply.js?v=20261112-recipient-select';

import { createThreadsComposer } from './threads/composer/index.js?v=20261112-human-review';

import { createThreadCliMode } from './threads/cli-mode.js?v=20261111-nav-apply-chrome12';

import { createThreadsInspector } from './threads/inspector/index.js?v=20261110-queue1';

// Composition root: shared catalog and thread context, feature interfaces, navigation.

const state = {
    projects: [],
    boards: [],
    selectedBoardKey: '',
    boardScopedDraft: false,
    boardTickets: {},
    boardDetails: {},
    boardTicketLoads: {},
    boardLoadErrors: new Set(),
    chats: [],
    archivedChats: [],
    workflows: [],
    runs: [],
    inbox: [],
    automations: [],
    artifacts: [],
    plans: [],
    doctor: null,
    activeArtifactIndex: null,
    currentChat: null,
    currentWorkflow: null,
    currentWorkflowRun: null,
    currentRun: null,
    guidanceRunId: null,
    guidanceScope: 'workflow',
    steeringMemory: null,
    chatLoadToken: 0,
    threadTime: null,
    turnRoutes: {},
    controlState: { channels: {}, interactions: [], commands: [], controls: {} },
    currentTab: 'run',
    selectedProjectId: null,
        draft: {
        project_id: null,
        title: '',
        route_mode: 'auto',
        provider: '',
        model_name: '',
        backend: '',
        execution_profile: 'code',
        autonomy_level: 'full',
        permission_mode: 'standard',
        reasoning_effort: 'medium',
        service_tier: 'standard',
        ticket_id: null,
        workflow_id: null
    },
    attachments: [],
    contextSource: 'project',
    projectContext: null,
    providers: [],
    modelCatalogs: {},
    cliModelCatalogs: {},
    cliModelMessages: {},
    skills: [],
    modelMenuPane: '',
    polling: null,
    busy: false,
    editingCommandId: null,
    workspaceMode: 'chat',
    routingAssessment: null,
    elapsedTimer: null,
    autoPauseTimer: null,
    projectTickets: {},
    projectTicketLoads: {},
    ready: false,
    routeLoading: false,
    planOpenToken: 0,
    planBoardView: false,
    pickingNewThread: false,
    changeReview: null,
    changeReviewLoading: false,
    selectedChangePath: '',
    usePlaywright: false
};

const el = (id) => document.getElementById(id);

const token = document.querySelector('meta[name="decisionsai-internal-api-token"]')?.content || '';

document.addEventListener('decisions:assistant-identity-changed', () => {
    window.DecisionsAssistantIdentity?.apply(document.getElementById('message-list'));
    window.DecisionsAssistantIdentity?.apply(document.getElementById('plan-messages'));
});

const developmentModePaths = {
    plan: '/development/plan/',
    incoming: '/development/incoming/',
    automations: '/development/automations/',
    automation_rules: '/development/automation-rules/',
    calendar: '/development/calendar/',
    workflows: '/development/workflows/',
    terminals_home: '/development/terminals/',
    reports: '/development/reports/'
};

function developmentBoardPath(boardKey, view) {
    const [provider, ...identityParts] = String(boardKey || '').split(':');
    const identity = identityParts.join(':');
    if (!provider || !identity) return '/development/';
    return `/development/boards/${encodeURIComponent(provider)}/${encodeURIComponent(identity)}/${view ? `${encodeURIComponent(view)}/` : ''}`;
}

function developmentRoute() {
    const url = new URL(window.location.href);
    const query = url.searchParams;
    const ticketId = Number(query.get('ticket_id') || 0) || null;
    const legacyBoard = String(query.get('board') || '');
    if (query.get('chat')) {
        const chatId = Number(query.get('chat') || 0);
        return { kind: 'thread', chatId, path: `/development/threads/${chatId}/` };
    }
    if (query.get('new') === '1') return { kind: 'new', path: '/development/new/' };
    if (legacyBoard) {
        const legacyView = query.get('edit_board') === '1' ? 'settings' : String(query.get('view') || '');
        return {
            kind: 'board',
            boardKey: legacyBoard,
            view: legacyView,
            path: developmentBoardPath(legacyBoard, legacyView)
        };
    }
    const legacyView = String(query.get('view') || '');
    if (legacyView) {
        const mode = legacyView === 'automations' ? 'automations' : legacyView === 'automation_rules' ? 'automation_rules' : legacyView;
        return {
            kind: 'workspace',
            mode,
            path: developmentModePaths[mode] || '/development/'
        };
    }

    const parts = url.pathname
        .split('/')
        .filter(Boolean)
        .map((part) => decodeURIComponent(part));
    if (parts[0] === 'calendar') {
        const automationId = query.get('automation');
        const path = automationId
            ? `/development/calendar/?${new URLSearchParams({ automation: automationId })}`
            : '/development/calendar/';
        return automationId
            ? { kind: 'workspace', mode: 'calendar', automationId, path }
            : { kind: 'workspace', mode: 'calendar', path };
    }
    if (parts[0] !== 'development' || parts.length === 1)
        return query.get('recent') === '1'
            ? { kind: 'recent', path: '/development/?recent=1' }
            : { kind: 'home', path: '/development/' };
    if (parts[1] === 'new') return { kind: 'new', path: '/development/new/' };
    if (parts[1] === 'threads' && Number(parts[2])) {
        const chatId = Number(parts[2]);
        return { kind: 'thread', chatId, path: `/development/threads/${chatId}/` };
    }
    if (parts[1] === 'workflows' && Number(parts[2])) {
        const workflowId = Number(parts[2]);
        return { kind: 'workspace', mode: 'workflows', workflowId, path: `/development/workflows/${workflowId}/` };
    }
    if (parts[1] === 'terminals' && Number(parts[2])) {
        const projectId = Number(parts[2]);
        return {
            kind: 'project_terminals',
            projectId,
            path: `/development/terminals/${projectId}/`
        };
    }
    if (parts[1] === 'boards' && parts[2] && parts[3]) {
        const boardKey = `${parts[2]}:${parts[3]}`;
        const view = parts[4] || '';
        const boardPath = developmentBoardPath(boardKey, view);
        return {
            kind: 'board',
            boardKey,
            view,
            ticketId,
            path: ticketId ? `${boardPath}?ticket_id=${ticketId}` : boardPath
        };
    }
    const mode =
        parts[1] === 'scheduled-actions' || parts[1] === 'automations'
            ? 'automations'
            : parts[1] === 'automation-rules'
              ? 'automation_rules'
              : parts[1] === 'calendar'
                ? 'calendar'
              : parts[1] === 'terminals'
                ? 'terminals_home'
                : parts[1];
    if (mode === 'incoming' && query.has('proposal_key')) {
        const proposalKey = query.get('proposal_key');
        const path = `/development/incoming/?${new URLSearchParams({ proposal_key: proposalKey })}`;
        return { kind: 'workspace', mode, proposalKey, path };
    }
    if ((mode === 'automations' || mode === 'automation_rules' || mode === 'calendar') && query.get('automation')) {
        const automationId = query.get('automation');
        const path = `${developmentModePaths[mode]}?${new URLSearchParams({ automation: automationId })}`;
        return { kind: 'workspace', mode, automationId, path };
    }
    return developmentModePaths[mode] ? { kind: 'workspace', mode, path: developmentModePaths[mode] } : { kind: 'home', path: '/development/' };
}

let acceptedLocation = window.location.pathname + window.location.search + window.location.hash;
function setDevelopmentLocation(path, options) {
    const target = new URL(path, window.location.origin);
    const location = target.pathname + target.search + target.hash;
    acceptedLocation = location;
    if (`${window.location.pathname}${window.location.search}${window.location.hash}` === location) return;
    window.history[options?.replace ? 'replaceState' : 'pushState']({}, '', location);
}

function escapeHtml(value) {
    return String(value == null ? '' : value)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#039;');
}

function safeArtifactUri(value) {
    const uri = String(value || '').trim();
    if (/^https?:\/\//i.test(uri) || /^\/(?:api|static)\//.test(uri) || /^data:image\/(?:png|jpeg|webp|gif);base64,/i.test(uri)) return uri;
    return '';
}

function apiErrorText(value) {
    if (typeof value === 'string') return value;
    if (Array.isArray(value)) return value.map(apiErrorText).filter(Boolean).join('; ');
    if (value && typeof value === 'object') {
        const location = Array.isArray(value.loc) ? value.loc.slice(1).join('.') : '';
        const message = apiErrorText(value.msg || value.message || value.detail);
        if (message) return location ? `${location}: ${message}` : message;
        try {
            return JSON.stringify(value);
        } catch (_) {
            return 'Request failed.';
        }
    }
    return value == null ? '' : String(value);
}

async function api(path, options) {
    const config = Object.assign({}, options || {});
    config.headers = Object.assign({}, config.headers || {});
    if (token) config.headers['X-DecisionsAI-Internal-Token'] = token;
    if (config.body && typeof config.body !== 'string' && !(config.body instanceof FormData)) {
        config.headers['Content-Type'] = 'application/json';
        config.body = JSON.stringify(config.body);
    }
    const response = await fetch(path.startsWith('/api') ? path : `/api${path}`, config);
    const text = await response.text();
    let data = {};
    if (text) {
        try {
            data = JSON.parse(text);
        } catch (_) {
            data = { detail: text };
        }
    }
    if (!response.ok) {
        const error = new Error(apiErrorText(data.detail) || apiErrorText(data.error) || apiErrorText(data.message) || `Request failed (${response.status})`);
        error.status = response.status;
        error.data = data;
        throw error;
    }
    return data;
}

async function terminalActionApi(path, options, timeoutMs) {
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), timeoutMs || 8000);
    try {
        return await api(path, Object.assign({}, options || {}, { signal: controller.signal }));
    } catch (error) {
        if (error?.name === 'AbortError') {
            throw new Error('The terminal action timed out. Its status has been refreshed.');
        }
        throw error;
    } finally {
        window.clearTimeout(timeout);
    }
}

function toast(message, type) {
    const node = el('studio-toast');
    node.textContent = message;
    node.className = `studio-toast${type === 'error' ? ' error' : type === 'success' ? ' success' : ''}`;
    window.clearTimeout(toast.timer);
    toast.timer = window.setTimeout(() => node.classList.add('hidden'), 3200);
}

async function confirmAction(options) {
    if (!window.DecisionsAPI || typeof window.DecisionsAPI.confirm !== 'function') {
        toast('Confirmation controls are unavailable. Nothing was changed.', 'error');
        return false;
    }
    return window.DecisionsAPI.confirm(options);
}

function projectById(projectId) {
    const id = Number(projectId || 0);
    return state.projects.find((project) => Number(project.id) === id) || null;
}

function workflowForChat(chatId, thread = null) {
    const chat = state.chats.concat(state.archivedChats).find((item) => Number(item.id) === Number(chatId));
    const metadataWorkflowId = Number(chat?.development_workflow_id || 0);
    if (metadataWorkflowId) {
        return state.workflows.find((workflow) => Number(workflow.id) === metadataWorkflowId) || null;
    }
    const matches = state.workflows.filter((workflow) => Number(workflow.chat_id) === Number(chatId));
    const linked = matches.sort((a, b) => Number(b.id) - Number(a.id))[0];
    if (linked || Number(thread?.id) !== Number(chatId)) return linked || null;
    const active = state.runs.find((run) => Number(run.chat_id) === Number(chatId) && Number(run.workflow_id) > 0);
    const event = thread.messages?.findLast((message) => message.role === 'workflow' && Number(message.workflow_event?.workflow_id) > 0);
    const workflowId = Number(active?.workflow_id || event?.workflow_event?.workflow_id);
    return workflowId > 0 ? { id: workflowId } : null;
}

function directExecutionForChat(chat) {
    const execution = chat?.direct ? chat : chat?.development?.execution || chat?.development_execution || null;
    if (!execution || typeof execution !== 'object' || (!execution.job_id && !execution.execution_session_id && !execution.status)) return null;
    return {
        ...execution,
        id: execution.execution_session_id || execution.id || execution.job_id,
        direct: true,
        __clientReceivedAt: Date.now()
    };
}

function runForWorkflow(workflowId, chatId = null, runId = null) {
    return state.runs.find((run) => Number(run.workflow_id) === Number(workflowId)
        && (chatId == null || Number(run.chat_id) === Number(chatId))
        && (runId == null || Number(run.run_id ?? run.id) === Number(runId))) || null;
}

function workflowRunId(run) {
    if (!run || run.direct) return null;
    const value = run.run_id ?? run.id;
    const parsed = Number(value);
    return Number.isInteger(parsed) && parsed > 0 ? parsed : null;
}

function isActiveAgentRun(run) {
    return Boolean(run && ['initializing', 'queued', 'running', 'waiting', 'paused'].includes(String(run.status || '').toLowerCase()));
}

function isProcessingAgentRun(run) {
    return Boolean(run && ['initializing', 'queued', 'running'].includes(String(run.status || '').toLowerCase()));
}

function threadIsProcessing(chat) {
    if (window.DecisionsLayaThreads?.isActive(chat?.id)) return true;
    const isCurrent = Number(state.currentChat?.id) === Number(chat?.id);
    if (isCurrent && state.busy) return true;
    const run = (isCurrent && state.currentRun) || directExecutionForChat(chat);
    const settled = Boolean(run && ['completed', 'failed', 'blocked', 'cancelled'].includes(String(run.status || '').toLowerCase()));
    if (settled) {
        const workflow = workflowForChat(chat?.id);
        return Boolean(workflow && isProcessingAgentRun(runForWorkflow(workflow.id, chat?.id)));
    }
    if (isCurrent && state.currentChat?.active_turn?.active) return true;
    if (isProcessingAgentRun(run)) return true;
    const workflow = workflowForChat(chat?.id);
    return Boolean(workflow && isProcessingAgentRun(runForWorkflow(workflow.id, chat?.id)));
}

const READY_REVIEW_STATUSES = ['completed', 'failed', 'blocked'];

function threadRunSnapshot(chat) {
    const isCurrent = Number(state.currentChat?.id) === Number(chat?.id);
    const run = (isCurrent && state.currentRun) || directExecutionForChat(chat);
    if (run?.status) return { status: String(run.status).toLowerCase(), completedAt: run.completed_at || run.completedAt || null };
    const workflow = workflowForChat(chat?.id);
    const wfRun = workflow ? runForWorkflow(workflow.id, chat?.id) : null;
    if (wfRun?.status) return { status: String(wfRun.status).toLowerCase(), completedAt: wfRun.completed_at || wfRun.completedAt || null };
    const exec = chat?.development_execution || chat?.development?.execution || {};
    if (exec?.status) return { status: String(exec.status).toLowerCase(), completedAt: exec.completed_at || null };
    return { status: '', completedAt: null };
}

function threadIsReadyUnaddressed(chat) {
    if (!chat || threadIsProcessing(chat)) return false;
    const { status, completedAt } = threadRunSnapshot(chat);
    if (!READY_REVIEW_STATUSES.includes(status)) return false;
    // The running server may not yet serialize ready_acknowledged_at. A missing
    // field is unknown, not unaddressed — otherwise every completed thread lights
    // the folder orange. Only an explicit null/older stamp means unaddressed.
    if (!Object.prototype.hasOwnProperty.call(chat, 'ready_acknowledged_at')) return false;
    const ack = chat.ready_acknowledged_at;
    if (!ack) return true;
    if (!completedAt) return false;
    const ackMs = Date.parse(ack);
    const readyMs = Date.parse(completedAt);
    if (Number.isNaN(ackMs) || Number.isNaN(readyMs)) return !ack;
    return ackMs < readyMs;
}

async function acknowledgeReadyThread(chat, { render = true } = {}) {
    if (!threadIsReadyUnaddressed(chat) || !chat?.id) return true;
    try {
        const data = await api(`/agent-conversations/${Number(chat.id)}/acknowledge-ready`, { method: 'POST', body: {} });
        const ack = data?.ready_acknowledged_at;
        if (data?.acknowledged === false || !ack) return false;
        chat.ready_acknowledged_at = ack;
        if (Number(state.currentChat?.id) === Number(chat.id)) state.currentChat.ready_acknowledged_at = ack;
        state.chats = state.chats.map((row) => (Number(row.id) === Number(chat.id) ? { ...row, ready_acknowledged_at: ack } : row));
        if (render) sidebar.renderSidebar();
        return true;
    } catch (_) {
        return false;
    }
}

function threadRowContentHtml(chat, pinned = false) {
    const title = escapeHtml(chat?.title || 'New thread');
    const pin = pinned ? '<span class="pin-mark" aria-label="Pinned">●</span>' : '';
    const spinner = threadIsProcessing(chat)
        ? '<span class="task-run-state" role="status" aria-label="Working on this thread" title="Working on this thread"></span>'
        : '';
    const layaFailed = !spinner && window.DecisionsLayaThreads?.isFailed(chat?.id) ? window.DecisionsLayaThreads.badgeHtml(chat.id) : '';
    return `<span class="task-title">${pin}${title}</span>${spinner}${layaFailed}`;
}

function statusLabel(status) {
    const value = String(status || 'ready').toLowerCase();
    if (value === 'waiting' && state.currentRun?.waiting_kind === 'ide_handoff') return 'Waiting for IDE';
    if (value === 'blocked' && state.currentRun?.waiting_kind === 'human_review') return 'Waiting for review';
    const labels = {
        initializing: 'Working',
        queued: 'Queued',
        running: 'Implementing',
        waiting: 'Waiting for input',
        paused: 'Paused',
        failed: 'Needs attention',
        blocked: 'Needs input',
        completed: 'Complete',
        cancelled: 'Stopped',
        ready: 'Ready',
        draft: 'Draft'
    };
    return labels[value] || value.replace(/_/g, ' ').replace(/^./, (char) => char.toUpperCase());
}

function setTaskState(status) {
    const node = el('task-state');
    const value = String(status || 'ready').toLowerCase();
    node.className = `task-state ${value}`;
    node.classList.toggle('proactive-state', state.currentRun?.origin === 'proactive_orchestrator');
    node.classList.toggle('ide-waiting', value === 'waiting' && state.currentRun?.waiting_kind === 'ide_handoff');
    node.classList.toggle('review-waiting', value === 'blocked' && state.currentRun?.waiting_kind === 'human_review');
    const interrupted = value === 'waiting' && state.currentRun?.waiting_kind === 'restart_recovery';
    node.querySelector('b').textContent =
        interrupted ? 'Interrupted' : value === 'running' && state.currentRun?.work_mode === 'audit' ? 'Assessing' : statusLabel(value);
    const stoppable = !interrupted && isActiveAgentRun(state.currentRun) && state.currentRun?.can_stop !== false;
    el('stop-run-button').classList.toggle('hidden', !stoppable);
    updateElapsedTime();
}

function updateElapsedTime() {
    const node = el('run-elapsed');
    if (!node) return;
    node.textContent = state.threadTime ? threadTimeLabel(state.threadTime, true) : '00:00:00';
    const toggle = el('composer-time-toggle');
    if (!toggle) return;
    const running = Boolean(state.threadTime && !state.threadTime.paused);
    toggle.disabled = !state.currentChat;
    toggle.querySelector('span').innerHTML = running
        ? '<svg viewBox="0 0 16 16" aria-hidden="true"><rect x="4.5" y="4.5" width="7" height="7" rx="1"></rect></svg>'
        : '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="m6 4 6 4-6 4z"></path></svg>';
    toggle.setAttribute('aria-label', running ? 'Pause time tracking' : 'Start time tracking');
    toggle.title = running ? 'Pause time tracking' : 'Start time tracking';
    toggle.setAttribute('aria-pressed', running ? 'true' : 'false');
}

function formatSeconds(value, alwaysHours) {
    const seconds = Math.max(0, Math.floor(Number(value || 0)));
    const hours = Math.floor(seconds / 3600);
    const minutes = Math.floor((seconds % 3600) / 60);
    const remainder = seconds % 60;
    if (alwaysHours || hours) return `${String(hours).padStart(2, '0')}:${String(minutes).padStart(2, '0')}:${String(remainder).padStart(2, '0')}`;
    return `${String(minutes).padStart(2, '0')}:${String(remainder).padStart(2, '0')}`;
}

function threadTimeSeconds(time) {
    let seconds = Number(time?.seconds ?? time?.accumulated_seconds ?? 0);
    if (time && !time.paused && time.__clientReceivedAt) {
        seconds += Math.max(0, Math.floor((Date.now() - time.__clientReceivedAt) / 1000));
    }
    return seconds;
}

function timerSnapshot(time) {
    return time ? { ...time, __clientReceivedAt: Date.now() } : null;
}

function threadTimeLabel(time, alwaysHours) {
    return formatSeconds(threadTimeSeconds(time), alwaysHours);
}

function elapsedLabel(run) {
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

const chatBoardKey = (chat) => (boardByKey(chat?.development_board_key) || boardForProject(chat?.project_id))?.key || '';

// Kanban / Plan / last-thread switcher inside both .task-breadcrumb bars (thread header and Kanban header).
function syncBoardViewSwitch() {
    const boardKey = state.selectedBoardKey;
    const mode = state.workspaceMode;
    const current = mode === 'kanban' ? 'kanban' : mode === 'plan' ? 'plan' : mode === 'terminals' ? 'terminals' : mode === 'chat' && state.currentChat ? 'thread' : '';
    // Board plan vs plans list comes from the route intent (setWorkspaceMode boardPlan), not from
    // planning.currentView(), which only flips to 'board' after setWorkspaceMode has already synced.
    const planHome = mode === 'plan' && !state.planBoardView;
    const board = boardByKey(boardKey);
    // Show whenever a board is selected in a board-scoped shell (including a
    // new/draft thread with no currentChat). Previously `current` was empty
    // in that case, which hid the Kanban/Plan/Last thread/Terminals switch.
    const boardMode = mode === 'kanban' || mode === 'plan' || mode === 'terminals' || mode === 'chat';
    const show = Boolean(board && boardMode && !planHome);
    const html = show ? boardViewSwitchHtml(boardViewOptions(current, boardLastThread(window.localStorage, boardKey, state.chats, chatBoardKey), { canOpenTerminals: boardHasTerminalProject(board) })) : '';
    document.querySelectorAll('[data-board-view-switch]').forEach((node) => {
        node.classList.toggle('hidden', !show);
        if (node.innerHTML !== html) node.innerHTML = html;
    });
}

let sidebarBoardNavigation;
async function switchBoardView(view) {
    const pending = sidebarBoardNavigation;
    if (pending) {
        await pending.ready;
        if (state.selectedBoardKey !== pending.boardKey || (sidebarBoardNavigation && sidebarBoardNavigation !== pending)) return;
    }
    const boardKey = state.selectedBoardKey;
    if (!boardByKey(boardKey)) return;
    if (view === 'kanban' && state.workspaceMode !== 'kanban') await openBoardKanban(boardKey);
    // Not awaited: a slow plan load must never hold the switcher.
    else if (view === 'plan' && state.workspaceMode !== 'plan') openBoardPlan(boardKey).catch(() => {});
    else if (view === 'thread') {
        const chatId = boardLastThread(window.localStorage, boardKey, state.chats, chatBoardKey);
        if (chatId && !(state.workspaceMode === 'chat' && Number(state.currentChat?.id) === chatId)) await loadChat(chatId);
    } else if (view === 'terminals' && state.workspaceMode !== 'terminals') {
        // Navigate only: open existing project terminals, do not start them.
        await openBoardTerminals(boardKey);
    }
    syncBoardViewSwitch();
}

function isBoardScopedDraft() {
    return Boolean(state.boardScopedDraft && !state.currentChat && state.selectedBoardKey);
}

function scopedDraftProjectId() {
    if (!isBoardScopedDraft()) return null;
    const id = Number(state.draft.project_id || 0);
    return id || null;
}

function setHeaderTaskLabel(text) {
    const node = el('header-task');
    if (!node) return;
    setOverflowLabel(node, text);
}

function threadTitleLabel(chat, scopedDraft) {
    const title = String(chat?.title || state.draft?.title || '').trim();
    if (title) return title;
    if (chat?.id) return `Thread ${chat.id}`;
    if (scopedDraft) return 'New thread';
    // 2026-11-12 header-phone1: an empty composer is a new thread, so say so.
    return 'New thread';
}

function syncBoardChrome() {
    const mode = state.workspaceMode;
    const header = el('development-task-header');
    const more = el('thread-more-button');
    const menu = el('thread-header-menu');
    const time = el('header-time-controls');
    const cliDiv = el('chrome-cli-divider');
    const headerDiv = el('header-controls-divider');
    const slot = el('chrome-kanban-view-slot');
    const play = el('thread-terminal-button');
    const playMenu = el('thread-terminal-menu');
    const playGroup = el('chrome-play-group');
    const status = el('task-state');
    const running = el('terminal-running-count');
    const composerSlot = el('composer-chrome-slot');
    const threadCliToggle = el('thread-cli-mode-toggle');
    const toggle = document.querySelector('#development-kanban-view-board')
        ?.closest('.development-kanban-view-toggle');
    const kanbanMore = el('development-kanban-more');
    // Status badges sit in the header after the crumbs and before the divider
    // (Thread: ●Needs input; Terminals: ●Stopped). Never in the composer.
    if (header && headerDiv) {
        [status, running].filter(Boolean).forEach((node) => {
            if (node.parentElement !== header || node.nextElementSibling !== headerDiv) {
                header.insertBefore(node, headerDiv);
            }
        });
        // Keep explicit order: crumbs, task-state, running-count, divider.
        if (status && running && status.nextElementSibling !== running) {
            header.insertBefore(status, headerDiv);
            header.insertBefore(running, headerDiv);
        }
    }
    // 2026-11-12 header-phone1: a brand-new thread with no project picked hides Play, the
    // project dots and the divider (CSS .no-project) instead of showing them greyed out.
    if (header) header.classList.toggle('no-project', mode === 'chat' && !state.currentChat && !state.selectedBoardKey && !scopedDraftProjectId());
    // Divider after the status badge on Thread and Terminals only. No divider on Kanban or Planning.
    if (headerDiv) {
        const showDiv = mode === 'chat' || mode === 'terminals';
        headerDiv.hidden = !showDiv;
        headerDiv.toggleAttribute('hidden', !showDiv);
    }
    // Thread ⋯ and time live in the composer slot (chrome11). The header ⋯ is
    // the sidebar project context menu, inserted immediately before Play on every section.
    if (composerSlot) {
        if (more && time && more.parentElement === composerSlot && more.nextElementSibling !== time && menu) {
            composerSlot.insertBefore(more, time);
            composerSlot.insertBefore(menu, time);
        }
        if (more && more.parentElement !== composerSlot) composerSlot.insertBefore(more, time || null);
        if (menu && menu.parentElement !== composerSlot) composerSlot.insertBefore(menu, time || null);
        if (time && time.parentElement !== composerSlot) composerSlot.appendChild(time);
    }
    if (playGroup) {
        [play, playMenu].filter(Boolean).forEach((node) => {
            if (node.parentElement !== playGroup) playGroup.appendChild(node);
        });
        if (kanbanMore && play) playGroup.insertBefore(kanbanMore, play);
    }
    if (mode === 'chat') {
        if (more) more.classList.remove('hidden');
        if (time) time.classList.remove('hidden');
        if (menu && !menu.classList.contains('hidden')) syncOpenThreadHeaderMenu();
    } else {
        if (more) more.classList.add('hidden');
        if (menu && more) closeThreadHeaderMenu();
        if (time) time.classList.add('hidden');
    }
    // Header already has the post-badge divider; do not add a second divider before Chat/CLI.
    if (cliDiv) {
        cliDiv.hidden = true;
        cliDiv.toggleAttribute('hidden', true);
    }
    const refresh = el('development-kanban-refresh');
    if (threadCliToggle && slot && threadCliToggle.parentElement === slot) {
        const host = (cliDiv && cliDiv.parentElement) || header;
        if (host && cliDiv) host.insertBefore(threadCliToggle, cliDiv);
        else if (host && slot) host.insertBefore(threadCliToggle, slot);
    }
    if (slot) {
        if (refresh && refresh.parentElement !== slot) slot.insertBefore(refresh, slot.firstChild);
        if (toggle && toggle.id !== 'thread-cli-mode-toggle' && toggle.parentElement !== slot) slot.appendChild(toggle);
    }
    const showKanban = mode === 'kanban';
    if (slot) {
        slot.hidden = !showKanban;
        slot.toggleAttribute('hidden', !showKanban);
    }
    const showProjectMore = mode === 'kanban' || mode === 'plan' || mode === 'terminals' || mode === 'chat';
    if (kanbanMore) {
        kanbanMore.classList.toggle('hidden', !showProjectMore);
        kanbanMore.disabled = !state.selectedBoardKey;
        kanbanMore.title = state.selectedBoardKey ? 'Project actions' : 'Select a project to open its actions';
        kanbanMore.setAttribute('aria-label', kanbanMore.title);
    }
    if (refresh) refresh.classList.toggle('hidden', !showKanban);
    // Drop first-paint route classes once the header mode is applied so a leftover
    // dev-chat-route from a thread URL cannot keep hiding the Kanban ⋯ button.
    document.documentElement.classList.remove('dev-chat-route', 'dev-board-route', 'dev-new-route');
}

function placeThreadHeaderMenu() {
    const button = el('thread-more-button');
    const menu = el('thread-header-menu');
    if (!button || !menu) return;
    menu.style.position = 'fixed';
    menu.style.zIndex = '80';
    menu.style.left = 'auto';
    menu.style.right = 'auto';
    menu.style.top = 'auto';
    menu.style.bottom = 'auto';
    const rect = button.getBoundingClientRect();
    const width = menu.offsetWidth || 176;
    const height = menu.offsetHeight || 148;
    const spaceBelow = window.innerHeight - rect.bottom;
    const spaceAbove = rect.top;
    // Open upward when the trigger is in the composer (or the lower half), or there is no room below.
    const inComposer = Boolean(button.closest('#composer-chrome-slot, #studio-composer, .composer-layer'));
    const openUp = inComposer || rect.top > (window.innerHeight * 0.45) || (spaceBelow < height + 8 && spaceAbove > spaceBelow);
    menu.dataset.placement = openUp ? 'up' : 'down';
    if (openUp) {
        menu.style.top = 'auto';
        menu.style.bottom = `${Math.max(8, window.innerHeight - rect.top + 6)}px`;
    } else {
        menu.style.top = `${rect.bottom + 6}px`;
        menu.style.bottom = 'auto';
    }
    let left = rect.right - width;
    if (left < 8) left = 8;
    if (left + width > window.innerWidth - 8) left = Math.max(8, window.innerWidth - width - 8);
    menu.style.left = `${left}px`;
}

function syncHeader() {
    threadCliMode.syncFromShell();
    const chat = state.currentChat;
    const board = boardByKey(state.selectedBoardKey) || boardForProject(chat?.project_id || scopedDraftProjectId());
    const scopedDraft = isBoardScopedDraft();
    const runStatus = String(state.currentRun?.status || 'ready').toLowerCase();
    const mode = state.workspaceMode;
    const draftProject = scopedDraft && mode === 'chat' ? projectById(scopedDraftProjectId()) : null;
    const scopeLabel = draftProject && Number(board?.project_id) !== Number(draftProject.id)
        ? [board?.name, draftProject.name].filter(Boolean).join(' · ')
        : board?.name || 'Development';
    el('header-project').textContent = scopeLabel;
    const countNode = el('terminal-running-count');
    if (countNode) {
        const showCount = mode === 'terminals';
        countNode.hidden = !showCount;
        countNode.toggleAttribute('hidden', !showCount);
    }
    if (mode === 'terminals') {
        // One shared breadcrumb: Project / Terminals / <name>. In-page duplicate stays hidden.
        // List is reached via the sidebar Terminals item (the view-switch is already pressed).
        const projectName = board?.name || 'Development';
        const terminalName = (el('terminal-project-name')?.textContent || '').trim();
        const crumbs = [projectName, 'Terminals'];
        if (terminalName && terminalName !== projectName && terminalName !== 'Project terminals') crumbs.push(terminalName);
        renderPlanCrumbs(document, crumbs);
        el('thread-menu-original-source').classList.add('hidden');
        el('task-state').classList.add('hidden');
        syncBoardChrome();
        syncThreadTerminalButton();
        syncBoardViewSwitch();
        return;
    }
    if (mode === 'kanban') {
        clearPlanCrumbs(document);
        setHeaderTaskLabel('Kanban');
        el('thread-menu-original-source').classList.add('hidden');
        el('task-state').classList.add('hidden');
        const kanbanBoard = el('development-kanban-board');
        if (kanbanBoard) kanbanBoard.textContent = board?.name || 'Board';
        syncBoardChrome();
        syncThreadTerminalButton();
        syncBoardViewSwitch();
        return;
    }
    if (mode === 'plan') {
        el('thread-menu-original-source').classList.add('hidden');
        el('task-state').classList.add('hidden');
        // Always start from Project / Plan so a previous thread title cannot linger.
        // Planning's setPlanCrumbs may add a section after the workspace loads.
        renderPlanCrumbs(document, planCrumbs(board?.name));
        syncBoardChrome();
        syncThreadTerminalButton();
        syncBoardViewSwitch();
        return;
    }
    clearPlanCrumbs(document);
    setHeaderTaskLabel(threadTitleLabel(chat, scopedDraft));
    if (scopedDraft) setTaskState('draft');
    else setTaskState(['completed', 'cancelled'].includes(runStatus) ? 'ready' : runStatus);
    el('thread-menu-original-source').classList.toggle('hidden', !chat?.proposal_source_review_key);
    el('task-state').classList.toggle('hidden', !chat && !scopedDraft);
    syncBoardChrome();
    syncThreadTerminalButton();
    syncProjectSelect();
    syncBoardViewSwitch();
}

// Thread terminal button: reflects the real PTY state of the thread's project
// startup terminals via GET /api/threads/{id}/terminal/status.
const threadTerminal = { chatId: null, projectId: null, scopeKey: null, canStart: false, running: false, pending: false, timer: null, seq: 0 };

function hasStartupTerminalCommands(projectId) {
    return String(projectById(projectId)?.startup_instructions || '')
        .split('\n')
        .some((line) => line.trim() && !line.trim().startsWith('#'));
}

function renderThreadTerminalButton() {
    const button = el('thread-terminal-button');
    if (!button) return;
    const label = threadTerminal.pending
        ? (threadTerminal.running ? 'Starting terminals' : 'Stopping terminals')
        : (threadTerminal.running ? 'Stop terminal' : 'Start terminal');
    const action = threadTerminal.running ? 'stop' : 'start';
    button.dataset.running = String(threadTerminal.running);
    button.classList.toggle('stop', threadTerminal.running);
    button.classList.toggle('start', !threadTerminal.running);
    button.setAttribute('aria-label', label);
    button.title = label;
    button.innerHTML = terminalProjectActionIcon(action, threadTerminal.pending);
    button.setAttribute('aria-busy', String(threadTerminal.pending));
    // The Play icon is part of the shared board-chrome unit and must stay visible
    // on every view so the unit's position does not change. Disable it when this
    // board has no project terminals to start.
    button.classList.remove('hidden');
    button.disabled = threadTerminal.pending || (!threadTerminal.scopeKey || (!threadTerminal.running && !threadTerminal.canStart));
}

async function refreshThreadTerminalStatus() {
    const chatId = threadTerminal.chatId;
    const projectId = threadTerminal.projectId;
    const scopeKey = threadTerminal.scopeKey;
    if (!scopeKey || threadTerminal.pending || document.hidden) return;
    const seq = ++threadTerminal.seq;
    try {
        let running = false;
        if (chatId) {
            const data = await api(`/threads/${chatId}/terminal/status`);
            running = Boolean(data.running);
        } else if (projectId) {
            const data = await api(`/projects/terminal-status?project_ids=${projectId}`);
            // 2026-11-12 playcursor1: Play/Stop controls startup terminals only (same as the thread route and
            // the Terminals page). pi_cli / cli_shell harness sessions must not flip the icon to Stop.
            running = Number(data.projects?.[String(projectId)]?.startup_count || 0) > 0;
        }
        if (seq !== threadTerminal.seq || scopeKey !== threadTerminal.scopeKey || threadTerminal.pending) return;
        threadTerminal.running = running;
        renderThreadTerminalButton();
    } catch (_) { /* keep last known state */ }
}

function syncThreadTerminalButton() {
    const button = el('thread-terminal-button');
    if (!button) return;
    const chat = state.currentChat;
    const chatId = chat?.id && chat?.project_id ? Number(chat.id) : null;
    const draftProjectId = scopedDraftProjectId();
    const board = boardByKey(state.selectedBoardKey) || boardForProject(chat?.project_id || draftProjectId);
    const projectId = Number(chat?.project_id || draftProjectId || board?.project_id || 0) || null;
    const inBoardShell = ['chat', 'kanban', 'plan', 'terminals'].includes(state.workspaceMode);
    const scopeKey = chatId || (inBoardShell && projectId ? `project:${projectId}` : (draftProjectId ? `draft:${draftProjectId}` : null));
    threadTerminal.canStart = Boolean(projectId && hasStartupTerminalCommands(projectId));
    threadTerminal.projectId = projectId || null;
    if (scopeKey && scopeKey === threadTerminal.scopeKey) {
        renderThreadTerminalButton();
        return;
    }
    closeThreadTerminalMenu();
    threadTerminal.chatId = chatId;
    threadTerminal.scopeKey = scopeKey;
    threadTerminal.running = false;
    threadTerminal.seq++;
    renderThreadTerminalButton();
    clearInterval(threadTerminal.timer);
    threadTerminal.timer = null;
    if (!scopeKey) return;
    refreshThreadTerminalStatus();
    threadTerminal.timer = setInterval(refreshThreadTerminalStatus, 5000);
}

async function toggleThreadTerminal() {
    const scopeKey = threadTerminal.scopeKey;
    const projectId = Number(threadTerminal.projectId || state.currentChat?.project_id || scopedDraftProjectId() || 0);
    if (!scopeKey || !projectId || threadTerminal.pending) return;
    const previous = threadTerminal.running;
    threadTerminal.pending = true;
    threadTerminal.running = !previous; // optimistic
    threadTerminal.seq++;
    renderThreadTerminalButton();
    try {
        const changed = await terminals.setTerminalProjectRunning(projectId, !previous);
        if (!changed && scopeKey === threadTerminal.scopeKey) threadTerminal.running = previous;
        threadTerminal.pending = false;
        await refreshThreadTerminalStatus();
        // Global "On startup, go to terminals." (default on): play opens that project's terminals.
        if (!previous && changed && playOpensTerminals() && scopeKey === threadTerminal.scopeKey) {
            await goToThreadProjectTerminal();
        }
    } catch (error) {
        if (scopeKey === threadTerminal.scopeKey) threadTerminal.running = previous; // revert
        console.warn(`Thread terminal ${previous ? 'stop' : 'start'} failed:`, error?.message || error);
    } finally {
        threadTerminal.pending = false;
        renderThreadTerminalButton();
    }
}

function projectOptions(selected) {
    return (
        '<option value="">No board</option>' +
        state.projects
            .map(
                (project) =>
                    `<option value="${Number(project.id)}"${Number(selected) === Number(project.id) ? ' selected' : ''}>${escapeHtml(project.name)}</option>`
            )
            .join('')
    );
}

function syncProjectSelect() {
    if (!state.selectedBoardKey && state.currentChat?.project_id) state.selectedBoardKey = boardForProject(state.currentChat.project_id)?.key || '';
    renderBoardPicker();
    if (state.selectedBoardKey) loadBoardTickets(state.selectedBoardKey);
    syncTicketSelect();
    renderComposerWorkflowPicker();
    syncPermissionSelect();
}

function ticketLabel(item) {
    const title = item.ticket_title || item.text || item.response_text || `Ticket #${item.ticket_id || item.id}`;
    const lane = item.lane || item.lane_name || item.column_name || item.status || '';
    return lane ? `${title} · ${lane}` : title;
}

function ticketItemsForProject(projectId) {
    if (projectId && Array.isArray(state.projectTickets[Number(projectId)])) return state.projectTickets[Number(projectId)];
    return state.inbox.filter((item) => {
        if (!(item.ticket_id || /jira|trello|ticket|board/i.test(String(item.source || '')))) return false;
        return !item.project_id || !projectId || Number(item.project_id) === Number(projectId);
    });
}

async function loadProjectTickets(projectId) {
    const id = Number(projectId || 0);
    if (!id || state.projectTicketLoads[id]) return;
    const project = projectById(id);
    if (!project?.kanban_board_id) return;
    state.projectTicketLoads[id] = true;
    try {
        const board = await api(`/tickets/boards/${Number(project.kanban_board_id)}`);
        state.projectTickets[id] = (board.lanes || []).flatMap((lane) =>
            (lane.tickets || [])
                .filter((ticket) => !ticket.linked_project_id || Number(ticket.linked_project_id) === id)
                .map((ticket) => ({
                    id: ticket.id,
                    ticket_id: ticket.id,
                    ticket_title: ticket.title,
                    text: ticket.description || ticket.title || '',
                    project_id: ticket.linked_project_id || id,
                    lane_name: lane.name || '',
                    source: board.source || 'Ticket board'
                }))
        );
        syncTicketSelect();
    } catch (_) {
        state.projectTickets[id] = [];
    }
}

function normalizeBoards(localBoards, externalBoards) {
    const rows = new Map();
    localBoards.forEach((board) => {
        const provider = String(board.source || 'decisions').toLowerCase();
        const external = ['jira', 'trello'].includes(provider) && board.external_board_id;
        const key = external ? `${provider}:${board.external_board_id}` : `decisions:${board.id}`;
        rows.set(key, {
            ...board,
            key,
            aliases: external ? [`decisions:${board.id}`] : [],
            provider: external ? provider : 'decisions',
            local_id: board.id,
            project_id: board.default_project_id || null
        });
    });
    ['jira', 'trello'].forEach((provider) =>
        (externalBoards[provider] || []).forEach((board) => {
            const key = `${provider}:${board.id}`;
            rows.set(key, {
                ...(rows.get(key) || {}),
                ...board,
                key,
                provider,
                external_id: String(board.id),
                project_id: board.default_project_id || rows.get(key)?.project_id || null
            });
        })
    );
    // A project can own several distinct boards. Merge only identical provider IDs.
    return Array.from(rows.values());
}

function boardByKey(key) {
    return state.boards.find((board) => board.key === key || board.aliases?.includes(key)) || null;
}

function boardForProject(projectId) {
    const id = Number(projectId || 0);
    if (!id) return null;
    return state.boards.find((board) => Number(board.project_id || board.default_project_id) === id) || null;
}

function providerName(provider) {
    return provider === 'jira' ? 'Jira' : provider === 'trello' ? 'Trello' : 'Local';
}

function systemFileManagerLabel() {
    const platform = String(navigator.userAgentData?.platform || navigator.platform || navigator.userAgent || '').toLowerCase();
    if (/mac|iphone|ipad|ipod/.test(platform)) return 'Finder';
    if (/win/.test(platform)) return 'Explorer';
    return 'File Manager';
}

function pickerOptionHtml({ key, label, provider, meta, selected }) {
    return `<button type="button" role="option" data-picker-key="${escapeHtml(key)}" aria-selected="${selected}"><span class="picker-option-label">${escapeHtml(label)}</span>${meta ? `<small>${escapeHtml(meta)}</small>` : ''}</button>`;
}

function boardDisplayMeta(board) {
    const parts = [];
    const projName = String(board?.project_name || '').trim();
    const boardName = String(board?.name || '').trim();
    if (projName && projName.toLowerCase() !== boardName.toLowerCase()) {
        const key = String(board?.project_key || '').trim();
        parts.push(key ? `${projName} (${key})` : projName);
    }
    parts.push(board?.project_id ? 'Linked' : 'Not linked');
    return parts.join(' · ');
}

function renderBoardPicker() {
    const board = boardByKey(state.selectedBoardKey);
    const locked = Boolean(state.currentChat || state.boardScopedDraft);
    const picker = el('composer-board-picker');
    const button = el('composer-board-button');
    el('composer-board-label').textContent = board?.name || 'No board';
    picker.classList.toggle('hidden', locked);
    picker.classList.toggle('locked', locked);
    button.disabled = locked;
    button.title = locked ? 'Board is fixed for this thread' : 'Choose ticket board';
    const menu = el('composer-board-menu');
    if (locked) menu.classList.add('hidden');
    const groups = ['jira', 'trello', 'decisions']
        .map((provider) => ({
            provider,
            boards: state.boards.filter((item) => item.provider === provider)
        }))
        .filter((group) => group.boards.length);
    menu.innerHTML =
        pickerOptionHtml({ key: '', label: 'No board', selected: !board }) +
        groups
            .map(
                (group) =>
                    `<div class="picker-group-label" role="presentation">${escapeHtml(providerName(group.provider))}</div>${group.boards.map((item) => pickerOptionHtml({ key: item.key, label: item.name || 'Untitled board', meta: boardDisplayMeta(item), selected: item.key === state.selectedBoardKey })).join('')}`
            )
            .join('');
    menu.querySelectorAll('[data-picker-key]').forEach((button) => button.addEventListener('click', () => selectBoard(button.dataset.pickerKey)));
}

function renderComposerWorkflowPicker() {
    /* ponytail: workflow is chosen by the model in-thread, not pre-bound in the composer */
}

async function selectComposerWorkflow(workflowId) {
    closePickerMenus();
    const id = Number(workflowId || 0) || null;
    if (state.currentChat) {
        try {
            await api(`/workflows/studio/tasks/${state.currentChat.id}/controls`, {
                method: 'PATCH',
                body: { workflow_id: id }
            });
            state.currentWorkflow = id ? await api(`/workflows/${id}`) : null;
            state.draft.workflow_id = id;
            state.currentChat.development_workflow_id = id;
        } catch (error) {
            toast(error.message || 'Could not change the thread workflow.', 'error');
        }
    } else {
        state.draft.workflow_id = id;
    }
    threads_inspector.renderInspector();
}

function closePickerMenus() {
    ['composer-board-menu', 'composer-ticket-menu'].forEach((id) => el(id)?.classList.add('hidden'));
    ['composer-board-button', 'composer-ticket-button'].forEach((id) => el(id)?.setAttribute('aria-expanded', 'false'));
}

function togglePicker(buttonId, menuId) {
    const menu = el(menuId);
    const opening = menu.classList.contains('hidden');
    closePickerMenus();
    menu.classList.toggle('hidden', !opening);
    el(buttonId).setAttribute('aria-expanded', String(opening));
}

const pendingBoardLoads = new Map();
const EXTERNAL_BOARD_STORE = 'decisions.developmentExternalBoardDetails';

function connectKanbanUpdates() {
    let refreshTimer;
    function invalidateBoards(boardId) {
        const affected = state.boards.filter((board) => board.provider === 'decisions'
            && (boardId == null || String(board.local_id || board.id) === String(boardId)));
        for (const board of affected) delete state.boardTicketLoads[board.key];
        if (state.workspaceMode !== 'kanban' || !affected.some((board) => board.key === state.selectedBoardKey)) return;
        window.clearTimeout(refreshTimer);
        const boardKey = state.selectedBoardKey;
        refreshTimer = window.setTimeout(() => {
            if (state.workspaceMode === 'kanban' && state.selectedBoardKey === boardKey) {
                loadBoardTickets(boardKey, { force: true });
            }
        }, 100);
    }

    const url = new URL('/api/tickets/ws/boards', window.location.href);
    url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
    function connect() {
        const socket = new WebSocket(url);
        socket.addEventListener('open', () => invalidateBoards(null));
        socket.addEventListener('message', (message) => {
            try {
                const update = JSON.parse(message.data);
                if (update?.type === 'kanban_updated' && update.event === 'ticket_lane_move') {
                    invalidateBoards(update.board_id);
                }
            } catch (_) {
                // Ignore malformed messages. The next move or reconnect refreshes the board.
            }
        });
        socket.addEventListener('close', () => window.setTimeout(connect, 5000));
    }
    connect();
}

function readStoredExternalBoard(boardKey) {
    try {
        const row = JSON.parse(window.localStorage.getItem(EXTERNAL_BOARD_STORE) || '{}')[boardKey];
        if (row && Array.isArray(row.lanes) && row.lanes.length) return row;
    } catch (_) {
        /* quota / parse */
    }
    return null;
}

function writeStoredExternalBoard(boardKey, detail) {
    if (!detail || !Array.isArray(detail.lanes) || !detail.lanes.length) return;
    try {
        const all = JSON.parse(window.localStorage.getItem(EXTERNAL_BOARD_STORE) || '{}');
        all[boardKey] = {
            name: detail.name || '',
            url: detail.url || '',
            lanes: detail.lanes,
            can_create_ticket: detail.can_create_ticket !== false,
            cache_ready: true
        };
        window.localStorage.setItem(EXTERNAL_BOARD_STORE, JSON.stringify(all));
    } catch (_) {
        /* quota */
    }
}

function clearStoredExternalBoard(boardKey) {
    try {
        const all = JSON.parse(window.localStorage.getItem(EXTERNAL_BOARD_STORE) || '{}');
        delete all[boardKey];
        window.localStorage.setItem(EXTERNAL_BOARD_STORE, JSON.stringify(all));
    } catch (_) {
        /* ignore */
    }
}

function loadBoardTickets(boardKey, options = {}) {
    const pending = pendingBoardLoads.get(boardKey);
    if (pending) return options.force ? pending.then(() => loadBoardTickets(boardKey, options)) : pending;
    const request = performBoardLoad(boardKey, options).finally(() => pendingBoardLoads.delete(boardKey));
    pendingBoardLoads.set(boardKey, request);
    return request;
}

async function performBoardLoad(boardKey, options) {
    if (!boardKey) return null;
    const board = boardByKey(boardKey);
    if (!board) return;
    const external = board.provider === 'jira' || board.provider === 'trello';
    if (external && options?.remote) clearStoredExternalBoard(boardKey);
    if (!options?.force && !options?.remote) {
        if (state.boardTicketLoads[boardKey] && state.boardDetails[boardKey]) return state.boardDetails[boardKey];
        const stored = external ? readStoredExternalBoard(boardKey) : null;
        if (stored) {
            cacheBoardDetail(board, stored);
            state.boardTicketLoads[boardKey] = true;
            syncTicketSelect();
            if (state.workspaceMode === 'kanban' && state.selectedBoardKey === boardKey) boards.renderKanbanWorkspace();
            return stored;
        }
    }
    if (state.boardTicketLoads[boardKey] && !options?.force) return state.boardDetails[boardKey] || null;
    state.boardTicketLoads[boardKey] = true;
    state.boardLoadErrors.delete(boardKey);
    try {
        const externalPath = `/tickets/external-boards/${encodeURIComponent(board.provider)}/${encodeURIComponent(board.external_id || board.id)}${options?.remote ? '?force_refresh=true' : ''}`;
        const detail = board.provider === 'decisions' ? await api(`/tickets/boards/${Number(board.local_id || board.id)}`) : await api(externalPath);
        if (external && detail.cache_ready === false && !options?.remote) {
            const stored = readStoredExternalBoard(boardKey);
            if (stored) {
                cacheBoardDetail(board, stored);
            } else {
                delete state.boardTicketLoads[boardKey];
                window.setTimeout(() => {
                    if (state.selectedBoardKey === boardKey) loadBoardTickets(boardKey);
                }, 1500);
            }
        } else {
            cacheBoardDetail(board, detail);
        }
    } catch (error) {
        state.boardTickets[boardKey] = [];
        delete state.boardDetails[boardKey];
        delete state.boardTicketLoads[boardKey];
        state.boardLoadErrors.add(boardKey);
        if (!options?.throwOnError) toast(`Could not load ${providerName(board.provider)} tickets.`, 'error');
        if (options?.throwOnError) throw error;
    }
    syncTicketSelect();
    if (state.workspaceMode === 'kanban' && state.selectedBoardKey === boardKey) boards.renderKanbanWorkspace();
    return state.boardDetails[boardKey] || null;
}

function cacheBoardDetail(board, detail) {
    state.boardDetails[board.key] = detail;
    state.boardTickets[board.key] = (detail.lanes || []).flatMap((lane) =>
        (lane.tickets || lane.cards || []).map((ticket) => ({
            key: `${board.provider}:${ticket.id || ticket.key}`,
            id: ticket.id || ticket.key,
            ticket_id: board.provider === 'decisions' ? Number(ticket.id || 0) || null : null,
            ticket_title: ticket.title || ticket.name || ticket.key || 'Untitled ticket',
            text: ticket.description || ticket.desc || ticket.summary || ticket.title || ticket.name || '',
            lane_id: lane.id || lane.key || lane.name,
            lane_name: lane.name || lane.title || '',
            source: board.provider,
            external_url: ticket.url || ticket.external_url || '',
            source_chat_id: ticket.source_chat_id || null,
            priority: ticket.priority || 'medium',
            complexity: ticket.complexity || 'moderate',
            raw: ticket
        }))
    );
    if (board.provider === 'jira' || board.provider === 'trello') writeStoredExternalBoard(board.key, detail);
}

function syncTicketSelect() {
    const tickets = state.boardTickets[state.selectedBoardKey] || [];
    const locked = Boolean(state.currentChat);
    const selected = state.currentChat?.development_board_ticket_key || state.attachments.find((item) => item.board_ticket_key)?.board_ticket_key || '';
    const ticket = tickets.find((item) => item.key === selected) || null;
    const linkedTicketLabel = state.currentChat?.development_board_ticket_title || (state.currentChat?.development_ticket_id ? state.currentChat.title : '');
    const picker = el('composer-ticket-picker');
    const button = el('composer-ticket-button');
    const visible = !locked && Boolean(ticket || tickets.length);
    picker.classList.toggle('hidden', !visible);
    picker.classList.toggle('locked', locked);
    button.disabled = locked;
    button.title = locked ? 'Ticket is fixed for this thread' : 'Choose board ticket';
    el('composer-ticket-label').textContent = ticket ? ticketLabel(ticket) : linkedTicketLabel || 'No ticket';
    const menu = el('composer-ticket-menu');
    if (locked) menu.classList.add('hidden');
    const board = boardByKey(state.selectedBoardKey);
    menu.innerHTML =
        pickerOptionHtml({ key: '', label: 'No ticket', selected: !ticket }) +
        tickets
            .map((item) =>
                pickerOptionHtml({
                    key: item.key,
                    label: item.ticket_title,
                    meta: item.lane_name || '',
                    selected: item.key === selected
                })
            )
            .join('');
    menu.querySelectorAll('[data-picker-key]').forEach((button) => button.addEventListener('click', () => selectBoardTicket(button.dataset.pickerKey)));
}

function syncPermissionSelect() {
    const permission =
        typeof state.currentChat?.permission_profile === 'object' ? state.currentChat.permission_profile.mode : state.currentChat?.permission_profile;
    el('composer-permission-select').value = permission || state.draft.permission_mode || 'standard';
}

// Global Development pref "On startup, go to terminals." — saved in Decisions settings
// (dev-tools settings: dev_play_opens_terminals), mirrored to localStorage. Default ON:
// only an explicitly saved false turns it off.
const PLAY_OPENS_TERMINALS_KEY = 'decisions.development.playOpensTerminals';
const playTerminalsPref = { value: true };

function readLocalPlayOpensTerminals() {
    try {
        const raw = window.localStorage.getItem(PLAY_OPENS_TERMINALS_KEY);
        if (raw === '1') return true;
        if (raw === '0') return false;
    } catch (_) {
        /* ignore */
    }
    return null;
}

function writeLocalPlayOpensTerminals(value) {
    try {
        window.localStorage.setItem(PLAY_OPENS_TERMINALS_KEY, value ? '1' : '0');
    } catch (_) {
        /* ignore */
    }
}

function playOpensTerminals() {
    return playTerminalsPref.value !== false;
}

function renderPlayOpensTerminalsItem() {
    el('thread-menu-startup-terminals')?.setAttribute('aria-checked', playOpensTerminals() ? 'true' : 'false');
}

async function savePlayOpensTerminals(value) {
    try {
        await api('/dev-tools/settings', { method: 'POST', body: { dev_play_opens_terminals: Boolean(value) } });
    } catch (error) {
        console.warn('Saving "On startup, go to terminals." failed:', error?.message || error);
    }
}

async function loadPlayOpensTerminals() {
    const local = readLocalPlayOpensTerminals();
    playTerminalsPref.value = local === null ? true : local;
    renderPlayOpensTerminalsItem();
    try {
        const data = await api('/dev-tools/settings');
        if (data && typeof data.dev_play_opens_terminals === 'boolean') {
            if (data.dev_play_opens_terminals_set) {
                playTerminalsPref.value = data.dev_play_opens_terminals;
                writeLocalPlayOpensTerminals(playTerminalsPref.value);
            } else {
                // Never saved globally: use the local/default value. Only an explicit toggle saves,
                // so opening Development never writes settings.
                playTerminalsPref.value = local === null ? true : local;
                writeLocalPlayOpensTerminals(playTerminalsPref.value);
            }
        } else if (local === null) {
            writeLocalPlayOpensTerminals(true);
        }
    } catch (_) {
        /* keep local/default */
    }
    renderPlayOpensTerminalsItem();
}

function togglePlayOpensTerminals() {
    playTerminalsPref.value = !playOpensTerminals();
    writeLocalPlayOpensTerminals(playTerminalsPref.value);
    renderPlayOpensTerminalsItem();
    savePlayOpensTerminals(playTerminalsPref.value);
}

function closeThreadTerminalMenu({ restoreFocus = false } = {}) {
    const menu = el('thread-terminal-menu');
    const wasOpen = menu && !menu.classList.contains('hidden');
    menu?.classList.add('hidden');
    el('thread-terminal-button')?.setAttribute('aria-expanded', 'false');
    if (wasOpen && restoreFocus) el('thread-terminal-button')?.focus();
}

function openThreadTerminalMenu(event) {
    event.preventDefault();
    event.stopPropagation();
    if (!Number(state.currentChat?.project_id || 0)) return;
    closeThreadHeaderMenu();
    el('thread-terminal-menu').classList.remove('hidden');
    el('thread-terminal-button').setAttribute('aria-expanded', 'true');
    el('thread-menu-terminal').focus();
}

async function goToThreadProjectTerminal() {
    const projectId = Number(state.currentChat?.project_id || scopedDraftProjectId() || 0);
    closeThreadTerminalMenu();
    if (!projectId) return;
    const board = boardForProject(projectId);
    try {
        if (board) await openBoardTerminals(board.key);
        else await terminals.openProjectTerminals(projectId);
    } catch (error) {
        toast(error.message || 'Could not open project terminals.', 'error');
    }
}

function closeThreadHeaderMenu({ restoreFocus = false } = {}) {
    const menu = el('thread-header-menu');
    const wasOpen = !menu.classList.contains('hidden');
    menu.classList.add('hidden');
    const button = el('thread-more-button');
    button.setAttribute('aria-expanded', 'false');
    if (wasOpen && restoreFocus) button.focus();
}

function setThreadHeaderDoneVisibility(chat) {
    const show = Boolean(boards.canMarkLinkedTicketDone?.(chat));
    el('thread-menu-done')?.classList.toggle('hidden', !show);
    el('thread-menu-done-heading')?.classList.toggle('hidden', !show);
}

async function syncOpenThreadHeaderMenu() {
    const hasChat = Boolean(state.currentChat);
    el('thread-menu-details').disabled = !hasChat;
    el('thread-menu-clear-context').disabled = !hasChat || isActiveAgentRun(state.currentRun);
    el('thread-menu-edit-time').disabled = !hasChat;
    setThreadHeaderDoneVisibility(state.currentChat);
    placeThreadHeaderMenu();
    if (!state.currentChat || typeof boards.prepareLinkedTicketDone !== 'function') return;
    const chatId = Number(state.currentChat.id);
    await boards.prepareLinkedTicketDone(state.currentChat);
    if (Number(state.currentChat?.id) !== chatId) return;
    if (el('thread-header-menu').classList.contains('hidden')) return;
    setThreadHeaderDoneVisibility(state.currentChat);
    placeThreadHeaderMenu();
}

function toggleThreadHeaderMenu() {
    const button = el('thread-more-button');
    if (!button || button.classList.contains('hidden')) return;
    closeThreadTerminalMenu();
    const menu = el('thread-header-menu');
    const opening = menu.classList.contains('hidden');
    menu.classList.toggle('hidden', !opening);
    button.setAttribute('aria-expanded', String(opening));
    if (opening) syncOpenThreadHeaderMenu();
}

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


const THREAD_TIMER_AUTO_PAUSE_MS = 2000;

function clearAutoPauseThreadTime() {
    if (state.autoPauseTimer) {
        window.clearTimeout(state.autoPauseTimer);
        state.autoPauseTimer = null;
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
        sidebar.renderSidebar();
        toast(command === 'reset' ? 'Thread timer stopped and reset.' : command === 'play' ? 'Time logging resumed.' : 'Thread timer stopped.');
    } catch (error) {
        toast(error.message || 'Could not update thread time.', 'error');
    }
}

async function clearThreadContext() {
    if (!state.currentChat) return;
    closeThreadHeaderMenu();
    try {
        await api(`/workflows/studio/tasks/${state.currentChat.id}/clear-context`, {
            method: 'POST',
            body: {}
        });
        toast('Context cleared. The transcript and time were preserved.');
    } catch (error) {
        toast(error.message || 'Could not clear context.', 'error');
    }
}

function setWorkspaceMode(mode, options) {
    if (mode !== 'chat') state.pickingNewThread = false;
    if (state.workspaceMode === 'reports' && mode !== 'reports') reports.leave();
    if (state.workspaceMode === 'incoming' && mode !== 'incoming') incoming.leave();
    if (mode !== 'chat') {
        incoming.closeSubmittedProposalSource();
        threadSession.cancel();
        disconnectLiveUpdates();
        state.chatLoadToken++;
    }
    if (state.workspaceMode === 'plan' && mode !== 'plan') planning.leave();
    if (['terminals', 'terminals_home'].includes(state.workspaceMode) && !['terminals', 'terminals_home'].includes(mode)) terminals.leave();
    const automationMode = mode === 'automations' || mode === 'automation_rules';
    const calendarMode = mode === 'calendar';
    const ruleMode = mode === 'automation_rules';
    const workflowMode = mode === 'workflows';
    const kanbanMode = mode === 'kanban';
    const incomingMode = mode === 'incoming';
    const terminalMode = mode === 'terminals';
    const planMode = mode === 'plan';
    state.planBoardView = planMode && Boolean(options?.boardPlan);
    const terminalsHomeMode = mode === 'terminals_home';
    const reportsMode = mode === 'reports';
    const placeholderMode = planMode || terminalsHomeMode || reportsMode;
    const alternateMode = automationMode || calendarMode || workflowMode || kanbanMode || incomingMode || terminalMode || placeholderMode;
    if (!terminalMode && state.workspaceMode === 'terminals') terminals.closeTerminalViews();
    state.workspaceMode = ruleMode
        ? 'automation_rules'
        : automationMode
          ? 'automations'
          : workflowMode
            ? 'workflows'
            : kanbanMode
              ? 'kanban'
              : incomingMode
                ? 'incoming'
                : terminalMode
                  ? 'terminals'
                  : planMode
                    ? 'plan'
                    : terminalsHomeMode
                        ? 'terminals_home'
                        : reportsMode
                          ? 'reports'
                          : calendarMode
                            ? 'calendar'
                          : 'chat';
    // Plan and terminal details sit under the shared thread header so the
    // Kanban/Plan/thread/Terminals switch stays visible and works both ways.
    const keepSharedHeader = planMode || terminalMode || kanbanMode;
    el('development-task-header').classList.toggle('hidden', alternateMode && !keepSharedHeader);
    el('development-task-header').classList.toggle('plan-mode', planMode);
    el('development-task-header').classList.toggle('terminals-mode', terminalMode);
    el('development-task-header').classList.toggle('kanban-mode', kanbanMode);
    el('development-task-header').classList.toggle('chat-mode', state.workspaceMode === 'chat');
    el('development-header-context').classList.toggle('hidden', !planMode);
    if (!planMode) {
        clearPlanCrumbs(document);
        syncHeader();
    } else {
        // Sync crumbs + chrome immediately so Planning never inherits a thread title
        // or the single-row leftover from the previous view.
        threadCliMode.syncFromShell();
        syncHeader();
    }
    // CLI mode on + project thread: keep the CLI pane up; never re-reveal the
    // transcript/composer (that was the chat flash when switching projects from CLI).
    const cliOwnsChat = !alternateMode && threadCliMode.ownsChatView();
    el('conversation').classList.toggle('hidden', alternateMode || cliOwnsChat);
    el('development-composer-layer').classList.toggle('hidden', alternateMode || cliOwnsChat);
    document.documentElement.classList.toggle('calendar-page', calendarMode);
    document.body.classList.toggle('calendar-page', calendarMode);
    el('scheduled-workspace').classList.toggle('hidden', !automationMode && !calendarMode);
    el('calendar-workspace')?.classList.toggle('hidden', !calendarMode);
    el('workflow-workspace').classList.toggle('hidden', !workflowMode);
    el('kanban-workspace').classList.toggle('hidden', !kanbanMode);
    el('incoming-workspace').classList.toggle('hidden', !incomingMode);
    el('terminal-workspace').classList.toggle('hidden', !terminalMode);
    el('plan-workspace').classList.toggle('hidden', !planMode);
    el('terminals-home-workspace').classList.toggle('hidden', !terminalsHomeMode);
    el('reports-workspace').classList.toggle('hidden', !reportsMode);
    if (alternateMode) {
        closePickerMenus();
        closeInspector();
        if (automationMode || calendarMode) automations.renderScheduledWorkspace();
        if (workflowMode) workflows.renderWorkflowWorkspace();
        if (kanbanMode) boards.renderKanbanWorkspace();
        if (incomingMode) {
            incoming.renderIncomingWorkspace();
            // Soft load: hit the process-level proposals cache. Force/refresh=1
            // only from Resync, WS proposal_created, or explicit invalidate paths.
            incoming.refreshIncomingData();
        }
        if (terminalMode) {
            terminals.renderTerminalWorkspace();
            terminals.startTerminalPolling();
        }
        if (terminalsHomeMode) {
            terminals.renderTerminalsHome();
            terminals.startTerminalPolling();
        }
        if (reportsMode) reports.enter();
        if (planMode && !options?.boardPlan) planning.openHome(state.boards, state.projects);
    }
    sidebar.renderSidebar();
    syncBoardViewSwitch();
    closeDrawersAfterNavigation();
    const focusTarget = automationMode
        ? el('scheduled-prompt-input')
        : workflowMode
          ? el('workflow-prompt-input')
          : incomingMode || kanbanMode || terminalMode
            ? null
            : el('task-prompt');
    if (options?.focus !== false) window.setTimeout(() => focusTarget?.focus(), 0);
    if (options?.updateUrl !== false && developmentModePaths[state.workspaceMode])
        setDevelopmentLocation(workflowMode ? workflows.currentPath() : developmentModePaths[state.workspaceMode], options);
}

async function ensureProviderCatalogs() {
    if (state.providers.length && Object.keys(state.modelCatalogs).length) return;
    const providersData = await api('/llms/available-providers');
    state.providers = providersData.providers || [];
    const catalogs = await Promise.all(
        state.providers.map(async (provider) => {
            const id = String(provider.id || provider);
            try {
                const data = await api(`/llms/models?type=conversational&provider=${encodeURIComponent(id)}`);
                return [id.toLowerCase(), data.models || []];
            } catch (_) {
                return [id.toLowerCase(), []];
            }
        })
    );
    state.modelCatalogs = Object.fromEntries(catalogs);
}

function boardSupportsKanban(board) {
    if (!board) return false;
    if (board.provider === 'decisions') return Boolean(board.local_id || board.id);
    return ['jira', 'trello'].includes(board.provider) && Boolean(board.external_id || board.id);
}

async function waitForRouteReady() {
    while (state.routeLoading) await new Promise((resolve) => window.setTimeout(resolve, 20));
}

function openBoardFromSidebar(boardKey) {
    const pending = { boardKey };
    sidebarBoardNavigation = pending;
    pending.ready = selectSidebarBoard(pending);
    return pending.ready.finally(() => {
        if (sidebarBoardNavigation === pending) sidebarBoardNavigation = null;
    });
}

async function selectSidebarBoard(pending) {
    await waitForRouteReady();
    if (sidebarBoardNavigation !== pending) return;
    const { boardKey } = pending;
    const board = boardByKey(boardKey);
    if (!board) return;
    // Terminals stay on terminals. CLI opens the clicked project's last thread only
    // from an open thread (no chat flash). Kanban and Plan keep that section.
    const target = projectClickTarget({
        workspaceMode: state.workspaceMode,
        planBoardView: state.planBoardView,
        hasCurrentChat: Boolean(state.currentChat),
        cliOn: threadCliMode.isOn(),
        boardHasTerminalProject: boardHasTerminalProject(board),
        boardSupportsKanban: boardSupportsKanban(board),
        boardHasPlanProject: Boolean(board.project_id && projectById(board.project_id)),
        lastSection: boardLastSection(window.localStorage, boardKey),
        lastThreadId: boardLastThread(window.localStorage, boardKey, state.chats, chatBoardKey),
        pickingNewThread: Boolean(state.pickingNewThread)
    });
    if (target.action === 'terminals') {
        await openBoardTerminals(board.key);
        return;
    }
    if (target.action === 'cli-thread' || target.action === 'thread') {
        await loadChat(target.chatId);
        return;
    }
    if (target.action === 'plan') {
        await openBoardPlan(boardKey);
        return;
    }
    const selection = ++state.chatLoadToken;
    if (target.action === 'kanban') {
        const detail = state.boardDetails[boardKey] || (await loadBoardTickets(boardKey));
        if (selection !== state.chatLoadToken) return;
        if (detail) {
            await openBoardKanban(boardKey);
            return;
        }
    }
    startBoardDevelopment(boardKey, { skipTicketLoad: true });
}

function startBoardDevelopment(boardKey, options) {
    state.pickingNewThread = false;
    selectBoard(boardKey, {
        boardScoped: true,
        projectId: options?.projectId,
        skipTicketLoad: Boolean(options?.skipTicketLoad)
    });
}

async function startNewDevelopmentFromSidebar() {
    await waitForRouteReady();
    startNewDevelopment();
}

async function openBoardKanban(boardKey, options) {
    const board = boardByKey(boardKey);
    if (!board) return;
    state.selectedBoardKey = board.key;
    rememberBoardSection(window.localStorage, board.key, 'kanban');
    setWorkspaceMode('kanban', { focus: false, updateUrl: false });
    boards.renderKanbanWorkspace();
    const detail = await loadBoardTickets(board.key);
    sidebar.closeBoardContextMenu();
    if (options?.updateUrl !== false) setDevelopmentLocation(developmentBoardPath(board.key, 'kanban'), options);
    return detail;
}

async function openBoardPlan(boardKey, options) {
    if (planning.hasUnsavedChanges() && !(await planning.beforeLeave())) return;
    const board = boardByKey(boardKey);
    if (!board) return;
    state.selectedBoardKey = board.key;
    rememberBoardSection(window.localStorage, board.key, 'plan');
    const planToken = ++state.planOpenToken;
    setWorkspaceMode('plan', { focus: false, updateUrl: false, boardPlan: true });
    sidebar.closeBoardContextMenu();
    // Push the plan URL now so navigating away mid-load is never overwritten by a late push.
    if (options?.updateUrl !== false) setDevelopmentLocation(developmentBoardPath(board.key, 'plan'), options);
    await planning.openBoard(board, state.projects);
    // A newer plan open or leaving the plan makes this load stale; planning ignores its result.
    return planToken === state.planOpenToken && state.workspaceMode === 'plan';
}

async function openBoardTerminals(boardKey, options) {
    const board = boardByKey(boardKey);
    sidebar.closeBoardContextMenu();
    if (!board?.project_id) {
        toast('Add a project folder to this board first.', 'error');
        return;
    }
    state.selectedBoardKey = board.key;
    terminals.primeTerminalSelection({ boardKey: board.key });
    await terminals.openProjectTerminals(Number(board.project_id), {
        ...options,
        path: developmentBoardPath(board.key, 'terminals')
    });
}

function selectBoard(boardKey, options) {
    state.boardScopedDraft = Boolean(options?.boardScoped);
    state.selectedBoardKey = boardKey || '';
    const board = boardByKey(state.selectedBoardKey);
    const projectId = options?.projectId === undefined ? Number(board?.project_id) || null : options.projectId;
    state.selectedProjectId = projectId;
    state.draft.project_id = projectId;
    state.attachments = state.attachments.filter((item) => !item.board_ticket_key);
    closePickerMenus();
    renderBoardPicker();
    syncTicketSelect();
    if (board && !options?.skipTicketLoad) loadBoardTickets(board.key);
    threads_composer.renderAttachments();
    sidebar.renderSidebar();
    showEmptyTask({ preserveProject: true });
    setWorkspaceMode('chat', { focus: false, updateUrl: false });
    el('task-prompt').focus();
    closeDrawersAfterNavigation();
    if (board && options?.updateUrl !== false) setDevelopmentLocation(developmentBoardPath(board.key), options);
}

function selectBoardTicket(ticketKey) {
    if (state.currentChat) return;
    const tickets = state.boardTickets[state.selectedBoardKey] || [];
    const ticket = tickets.find((item) => item.key === ticketKey) || null;
    state.attachments = state.attachments.filter((item) => !item.board_ticket_key);
    if (ticket)
        state.attachments.unshift({
            ...ticket,
            label: ticket.ticket_title,
            board_ticket_key: ticket.key,
            sourceLabel: `${providerName(ticket.source)} · ${ticket.lane_name || 'No lane'}`
        });
    closePickerMenus();
    syncTicketSelect();
    threads_composer.renderAttachments();
}

const threadSession = createThreadSession({ api, workflowForChat, runForWorkflow, directExecutionForChat, workflowRunId, isActiveAgentRun, timerSnapshot });

const catalogLoader = createCatalogLoader(api);
let shellRefresh = null;
let catalogErrors = '';
function refreshShell(options = {}) {
    if (shellRefresh) {
        if (options.background) return shellRefresh;
        return shellRefresh.then(() => refreshShell({ ...options, background: true }));
    }
    shellRefresh = performShellRefresh(options).finally(() => {
        shellRefresh = null;
    });
    return shellRefresh;
}

async function performShellRefresh(options) {
    const preserveConversation = Boolean(options?.preserveConversation);
    const chatBeforeRefresh = state.currentChat;
    const boardPinRevision = sidebar.boardPinRevision();
    try {
        const {
            projects,
            sidebarPins,
            boards: boardRows,
            externalBoards,
            chatsData,
            workflows: workflowSummaries,
            runs,
            inboxData,
            automationData,
            skillsData,
            errors
        } = await catalogLoader.load();
        const workflowRows = Array.isArray(workflowSummaries) ? workflowSummaries : [];
        const detailedWorkflows = new Map(
            state.workflows.filter((workflow) => Array.isArray(workflow.steps)).map((workflow) => [Number(workflow.id), workflow])
        );
        state.workflows = workflowRows.map((workflow) => {
            const detail = detailedWorkflows.get(Number(workflow.id));
            return detail
                ? {
                      ...detail,
                      ...workflow,
                      step_count: workflow.step_count ?? detail.steps.length
                  }
                : workflow;
        });
        state.projects = Array.isArray(projects) ? projects : projects.projects || [];
        state.boards = normalizeBoards(Array.isArray(boardRows) ? boardRows : [], externalBoards || {});
        try {
            await sidebar.applyPinnedBoards(sidebarPins, boardPinRevision);
        } catch (_) {
            errors.push('sidebarPins');
        }
        const errorKey = errors.join(',');
        if (errorKey && errorKey !== catalogErrors) toast('Some Development sources are unavailable. Available data remains usable.', 'error');
        catalogErrors = errorKey;
        const developmentChats = (chatsData.chats || []).filter((chat) => chat.development);
        state.chats = developmentChats.filter((chat) => !chat.archived);
        state.archivedChats = developmentChats.filter((chat) => chat.archived);
        state.runs = (Array.isArray(runs) ? runs : runs.runs || []).map((run) => ({
            ...run,
            __clientReceivedAt: Date.now()
        }));
        state.inbox = inboxData.items || [];
        state.automations = automationData.automations || [];
        state.skills = Array.isArray(skillsData.skills) ? skillsData.skills : [];
        threads_composer.renderComposerSkillMenu();
        threads_composer.updateModelLabel();
        sidebar.renderSidebar();
        if (['automations', 'automation_rules', 'calendar'].includes(state.workspaceMode)) automations.renderScheduledWorkspace();
        if (state.workspaceMode === 'workflows') workflows.renderWorkflowWorkspace();
        if (state.workspaceMode === 'terminals') terminals.renderTerminalWorkspace();
        if (state.workspaceMode === 'plan') planning.syncCatalog(state.boards, state.projects);
        if (state.currentChat && state.workspaceMode === 'chat') {
            const selection = state.chatLoadToken;
            const chatId = Number(state.currentChat.id);
            const runWasActive = isActiveAgentRun(state.currentRun);
            const previousWorkflowId = workflowRunId(state.currentWorkflowRun);
            const workflowWasActive = isActiveAgentRun(state.currentWorkflowRun);
            const current = () => selection === state.chatLoadToken && chatId === Number(state.currentChat?.id) && state.workspaceMode === 'chat';
            const snapshot = await threadSession.read(chatId, { previousChat: state.currentChat, isCurrent: current });
            if (!snapshot || !current()) return chatsData;
            Object.assign(state, snapshot);
            if (snapshot.executionAvailable) threads_transcript.renderQueueHandoffStatus(chatId);
            updateElapsedTime();
            const runActive = isActiveAgentRun(state.currentRun);
            const runFinished = runWasActive && !runActive;
            const workflowChanged = previousWorkflowId !== workflowRunId(state.currentWorkflowRun)
                || workflowWasActive !== isActiveAgentRun(state.currentWorkflowRun);
            const currentTurnId = Number(state.currentRun?.turn_id || 0);
            const turnMissing = runActive && currentTurnId > 0 && !(state.currentChat.messages || []).some(
                (message) => message.role === 'user' && Number(message.chat_row_id) === currentTurnId,
            );
            const resultTurnId = snapshot.lastProactiveResultTurnId;
            const resultChanged = Number.isSafeInteger(resultTurnId) && resultTurnId > 0
                && resultTurnId !== state.currentChat.development?.last_proactive_result_turn_id;
            const reloadTranscript = preserveConversation && (runFinished || workflowChanged || turnMissing || resultChanged);
            if (reloadTranscript) {
                const updatedChat = await api(`/agent-conversations/${chatId}?surface=development`);
                if (!current()) return chatsData;
                state.currentChat = updatedChat;
                state.chats = state.chats.map((chat) => (Number(chat.id) === chatId ? state.currentChat : chat));
                threads_transcript.renderConversation(state.currentChat, { preserveReadingPosition: resultChanged || workflowChanged });
            } else if (preserveConversation && state.currentChat === chatBeforeRefresh && !errors.includes('chatsData')) {
                const summary = developmentChats.find(chat => Number(chat.id) === chatId);
                if (summary && Object.hasOwn(summary, 'telegram_proposal_update_status')) {
                    const status = summary.telegram_proposal_update_status;
                    state.currentChat.telegram_proposal_update_status = status;
                    threads_transcript.renderTelegramUpdateStatus(status);
                }
            }
            if (runFinished) {
                sidebar.renderSidebar();
                scheduleAutoPauseThreadTime('run-finished');
            } else if (!isActiveAgentRun(state.currentRun)) {
                scheduleAutoPauseThreadTime('idle-snapshot');
            } else {
                clearAutoPauseThreadTime();
            }
            syncHeader();
            syncComposerAvailability();
            if (preserveConversation && !reloadTranscript) threads_transcript.syncDurableTurnActivity();
            threads_inspector.renderInspector();
            if (!preserveConversation && state.workspaceMode === 'chat') {
                await loadChat(state.currentChat.id, { quiet: true });
            }
        }
        // Incoming is not refreshed by the shell poll; it loads on open and receives pushed messages over /api/ws.
        return chatsData;
    } catch (error) {
        toast(error.message || 'Could not load Development threads.', 'error');
        return { chats: [] };
    }
}

async function copyText(value, successMessage) {
    const text = String(value || '');
    try {
        if (navigator.clipboard?.writeText) await navigator.clipboard.writeText(text);
        else {
            const textarea = document.createElement('textarea');
            textarea.value = text;
            textarea.setAttribute('readonly', '');
            textarea.style.position = 'fixed';
            textarea.style.opacity = '0';
            document.body.appendChild(textarea);
            textarea.select();
            document.execCommand('copy');
            textarea.remove();
        }
        toast(successMessage || 'Copied.');
    } catch (_error) {
        toast('Could not copy to the clipboard.', 'error');
    }
}

async function forkCurrentThread() {
    const id = Number(state.currentChat?.id || 0);
    if (!id) return;
    try {
        const result = await api(`/workflows/studio/tasks/${id}/fork`, {
            method: 'POST',
            body: {}
        });
        await refreshShell({ preserveConversation: true });
        await loadChat(result.id);
        toast('Opened an independent thread from this transcript.');
    } catch (error) {
        toast(error.message || 'Could not fork the thread.', 'error');
    }
}

async function reviewTurnChanges() {
    if (!state.currentChat) return;
    state.currentTab = 'changes';
    state.selectedChangePath = '';
    openInspector();
    await threads_inspector.loadInspectorChanges();
}

async function undoTurnChanges() {
    if (!state.currentChat || !state.currentRun?.changes?.reversible) return;
    const files = state.currentRun.changes.files || [];
    if (
        !(await confirmAction({
            title: 'Undo this turn',
            message: `Restore the ${files.length} ${files.length === 1 ? 'file' : 'files'} changed only by this turn? Later edits are protected and will stop the undo.`,
            confirmLabel: 'Undo changes',
            danger: true
        }))
    )
        return;
    try {
        const result = await api(`/workflows/studio/tasks/${state.currentChat.id}/execution/changes/undo`, { method: 'POST', body: {} });
        state.currentRun.changes = result.changes || {
            ...state.currentRun.changes,
            undone: true
        };
        state.changeReview = null;
        state.selectedChangePath = '';
        threads_transcript.renderConversation(state.currentChat);
        threads_inspector.renderInspector();
        toast('Turn changes restored. The conversation was kept.');
    } catch (error) {
        toast(error.message || 'Could not undo these changes.', 'error');
    }
}

// One live call-out per response, kept across transcript re-renders so a draft is requested once.
const clientCallouts = new Map();

function mountClientCallout(slot, messages) {
    const responseId = messages[Number(slot.dataset.clientCallout)]?.chat_row_id;
    if (responseId == null) return;
    const key = `${state.currentChat.id}:${responseId}`;
    const existing = clientCallouts.get(key);
    if (existing === 'closed') return;
    if (existing) { slot.replaceChildren(existing); return; }
    openSourceReply({
        chatId: state.currentChat.id, responseId, api, toast, mount: slot,
        onClose: () => clientCallouts.set(key, 'closed')
    });
    const callout = slot.querySelector('.client-reply-callout');
    if (callout) clientCallouts.set(key, callout);
}

function bindConversationActions(list, messages) {
    list.querySelectorAll('[data-copy-message]').forEach((button) =>
        button.addEventListener('click', () => {
            const message = messages[Number(button.dataset.copyMessage)];
            copyText(message?.content || '', 'Response copied.');
        })
    );
    list.querySelector('[data-fork-current]')?.addEventListener('click', forkCurrentThread);
    const reply = list.querySelector('[data-source-reply]');
    if (reply) {
        syncMessageClientAction();
        reply.addEventListener('click', () => openSourceReply({
            chatId: state.currentChat.id, responseId: messages[Number(reply.dataset.sourceReply)]?.chat_row_id,
            api, opener: reply, toast
        }));
    }
    list.querySelectorAll('[data-client-callout]').forEach((slot) => mountClientCallout(slot, messages));
    list.querySelectorAll('[data-read-response]').forEach((button) =>
        button.addEventListener('click', () => readResponse(button, messages[Number(button.dataset.readResponse)], messages))
    );
    list.querySelectorAll('[data-play-spoken]').forEach((button) => {
        const source = messages[Number(button.dataset.playSpoken)];
        bindPlaySpoken(button, spokenTextFor(messages, source), source?.chat_row_id ?? null);
    });
    list.querySelector('[data-turn-review]')?.addEventListener('click', reviewTurnChanges);
    list.querySelector('[data-turn-undo]')?.addEventListener('click', undoTurnChanges);
    list.querySelector('[data-turn-changes-toggle]')?.addEventListener('click', (event) => {
        const button = event.currentTarget;
        const card = button.closest('.turn-changes');
        const content = card?.querySelector('.turn-change-list');
        const expanded = button.getAttribute('aria-expanded') === 'true';
        button.setAttribute('aria-expanded', String(!expanded));
        content?.classList.toggle('hidden', expanded);
    });
}

/** Playback hook for the 'Read response' button. Uses the oracle's existing
 * speak_text_directly path (approved by the owner for this button only). */
async function playSpokenResponse(text, context = {}) {
    const spoken = String(text || '').trim();
    if (!spoken) return false;
    try {
        const body = { text: spoken, chat_id: context.chatId ?? state.currentChat?.id ?? null, source_row_id: context.sourceRowId ?? null };
        const result = await api('/agent-conversations/speak-spoken', { method: 'POST', body });
        return Boolean(result?.ok);
    } catch (error) {
        console.warn('Spoken playback failed', error);
        return false;
    }
}

function spokenTextFor(messages, message) {
    const rowId = message?.chat_row_id;
    if (rowId == null) return '';
    const list = messages || [];
    const linked = list.find((item) => item.spoken && String(item.spoken_source_row_id) === String(rowId));
    if (linked) return linked.content || '';
    const start = list.indexOf(message);
    for (let i = start + 1; start >= 0 && i < list.length; i += 1) {
        const item = list[i];
        if ((item.role || 'assistant') !== 'assistant') continue;
        if (!item.spoken) break;
        if (item.spoken_source_row_id == null) return item.content || '';
    }
    return '';
}

// Play replays the saved spoken text only: no new summary, no new row.
function bindPlaySpoken(button, text, sourceRowId = null) {
    button.addEventListener('click', async () => {
        if (button.classList.contains('is-loading')) return;
        button.classList.add('is-loading');
        button.setAttribute('aria-busy', 'true');
        try {
            await playSpokenResponse(text, { sourceRowId });
        } finally {
            button.classList.remove('is-loading');
            button.removeAttribute('aria-busy');
        }
    });
}

async function readResponse(button, message) {
    const chatId = state.currentChat?.id;
    const text = String(message?.content || '').trim();
    if (!chatId || !text || button.disabled) return;
    button.disabled = true;
    button.classList.add('is-loading');
    button.setAttribute('aria-busy', 'true');
    try {
        const result = await api(`/agent-conversations/${chatId}/read-response`, {
            method: 'POST',
            body: { text, chat_row_id: message.chat_row_id ?? null }
        });
        const spoken = String(result?.spoken_text || '').trim();
        if (spoken && state.currentChat?.id === chatId) {
            if (!result?.existing) {
                const spokenMessage = { role: 'assistant', content: spoken, spoken: true, chat_row_id: result?.chat_row_id ?? null, spoken_source_row_id: message.chat_row_id ?? null, timestamp: new Date().toISOString() };
                if (Array.isArray(state.currentChat.messages)) state.currentChat.messages.push(spokenMessage);
                threads_transcript.appendSpokenMessage(spokenMessage, (value) => copyText(value, 'Spoken response copied.'));
            }
            // Swap Read for Play in place on the same reply (no re-render).
            const holder = document.createElement('div');
            holder.innerHTML = threads_transcript.playSpokenButtonHtml(button.dataset.readResponse);
            const play = holder.firstElementChild;
            bindPlaySpoken(play, spoken, message.chat_row_id ?? null);
            button.replaceWith(play);
        }
        await playSpokenResponse(spoken, { chatId, sourceRowId: message.chat_row_id ?? null });
    } catch (error) {
        console.warn('Read response failed', error);
        toast('Could not read this response.', 'error');
    } finally {
        button.disabled = false;
        button.classList.remove('is-loading');
        button.removeAttribute('aria-busy');
    }
}

async function loadChat(chatId, options) {
    if (planning.hasUnsavedChanges() && !(await planning.beforeLeave())) return;
    if (!chatId) return;
    if (Number(chatId) !== Number(state.currentChat?.id)) {
        threads_composer.clearRoutingAssessment();
        closeThreadHeaderMenu();
        incoming.closeSubmittedProposalSource();
    }
    const loadToken = ++state.chatLoadToken;
    const stale = () => loadToken !== state.chatLoadToken;
    try {
        const snapshot = await threadSession.read(chatId, { includeChat: true, isCurrent: () => !stale() });
        if (!snapshot || stale()) return;
        Object.assign(state, snapshot);
        const chat = snapshot.currentChat;
        state.doctor = null;
        state.changeReview = null;
        state.changeReviewLoading = false;
        state.selectedChangePath = '';
        updateElapsedTime();
        if (!isActiveAgentRun(state.currentRun)) {
            scheduleAutoPauseThreadTime('load-chat');
        } else {
            clearAutoPauseThreadTime();
        }
        state.draft.project_id = chat.project_id || null;
        state.draft.workflow_id = Number(state.currentWorkflow?.id || chat.development_workflow_id || 0) || null;
        state.selectedProjectId = chat.project_id || null;
        state.selectedBoardKey = chatBoardKey(chat);
        rememberBoardThread(window.localStorage, chatBoardKey(chat), chat.id);
        rememberBoardSection(window.localStorage, chatBoardKey(chat), 'thread');
        state.draft.title = chat.title || '';
        // 2026-10-22 selector: a background reload must not overwrite a route the user is choosing right now.
        if (!(options?.quiet && threads_composer.isRouteMenuOpen())) {
            state.draft.route_mode = chat.route_mode || 'auto';
            state.draft.provider = chat.provider || '';
            state.draft.model_name = chat.model_name || '';
            state.draft.backend = chat.backend || '';
        }
        if (state.draft.route_mode === 'manual' && !['pi', 'cursor', 'codex', 'claude_code'].includes(String(state.draft.backend || '').toLowerCase())) {
            state.draft.backend = 'pi';
        }
        state.draft.reasoning_effort = chat.reasoning_effort || state.draft.reasoning_effort || 'medium';
        state.draft.service_tier = chat.service_tier || state.draft.service_tier || 'standard';
        state.draft.execution_profile = chat.execution_profile || 'code';
        state.draft.autonomy_level = chat.autonomy_level || 'full';
        threads_composer.updateModelLabel();
        threads_composer.updateModeLabel();
        threads_composer.syncGuidanceScope();
        syncHeader();
        if (!options?.quiet) {
            if (!state.chats.some(row => Number(row.id) === Number(chat.id))) state.chats.unshift(chat);
            sidebar.revealThread(chat);
        }
        sidebar.renderSidebar();
        threads_transcript.renderConversation(chat);
        threads_inspector.renderInspector();
        setWorkspaceMode('chat', { focus: false, updateUrl: false });
        state.pickingNewThread = false;
        acknowledgeReadyThread(chat);
        connectLiveUpdates(chat.id);
        if (options?.updateUrl !== false)
            setDevelopmentLocation(`/development/threads/${Number(chat.id)}/`, {
                replace: options?.replaceUrl
            });
        closeDrawersAfterNavigation();
    } catch (error) {
        if (!options?.quiet) toast(error.message || 'Could not open task.', 'error');
    }
}

function formatDateTime(value) {
    if (!value) return 'Not scheduled';
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return String(value);
    return date.toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' });
}

function showEmptyTask(options) {
    if (!options?.keepPicking) state.pickingNewThread = false;
    threads_composer.clearRoutingAssessment();
    state.chatLoadToken += 1;
    const preserveProject = Boolean(options?.preserveProject);
    if (!preserveProject) {
        state.boardScopedDraft = false;
        state.selectedProjectId = null;
        state.draft.project_id = null;
        state.selectedBoardKey = '';
    }
    state.currentChat = null;
    state.currentWorkflow = null;
    state.currentWorkflowRun = null;
    state.currentRun = null;
    state.guidanceRunId = null;
    state.guidanceScope = 'workflow';
    state.threadTime = null;
    state.plans = [];
    state.artifacts = [];
    state.controlState = {
        channels: {},
        interactions: [],
        commands: [],
        controls: {}
    };
    state.doctor = null;
    state.draft.title = '';
    state.draft.workflow_id = null;
    disconnectLiveUpdates();
    el('message-list').classList.add('hidden');
    el('thread-attachment-warning')?.classList.add('hidden');
    el('thread-telegram-status')?.classList.add('hidden');
    el('thread-workflow-navigation')?.classList.add('hidden');
    el('studio-empty').classList.remove('hidden');
    syncHeader();
    sidebar.renderSidebar();
    threads_inspector.renderInspector();
    if (window.innerWidth > 980) closeInspector();
}

function startNewDevelopment(options) {
    // fix2: a new thread must not inherit the last viewed thread's autonomy
    // (e.g. a Tensology "goal" thread).
    if (state.currentChat && state.draft) {
        state.draft.autonomy_level = 'full';
        threads_composer.updateModeLabel?.();
    }
    state.boardScopedDraft = false;
    state.attachments = [];
    state.draft.ticket_id = null;
    threads_composer.renderAttachments();
    showEmptyTask();
    setWorkspaceMode('chat', { updateUrl: false });
    state.pickingNewThread = true;
    if (options?.updateUrl !== false) setDevelopmentLocation('/development/new/', options);
    closeDrawersAfterNavigation();
}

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
        sidebar.renderSidebar();
        syncHeader();
        toast('Thread renamed.');
    } catch (error) {
        toast(error.message || 'Could not rename the thread.', 'error');
    }
}

function parseThreadTime(value) {
    const match = String(value || '')
        .trim()
        .match(/^(\d+):([0-5]\d):([0-5]\d)$/);
    if (!match) return null;
    return Number(match[1]) * 3600 + Number(match[2]) * 60 + Number(match[3]);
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
        const item = state.chats.find((chat) => Number(chat.id) === id);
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
        sidebar.renderSidebar();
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

async function changeProjectScope(event) {
    const projectId = event.target.value ? Number(event.target.value) : null;
    state.selectedProjectId = projectId;
    state.draft.project_id = projectId;
    state.draft.ticket_id = null;
    state.projectContext = null;
    state.attachments = state.attachments.filter((item) => !item.ticket_id);
    threads_composer.renderAttachments();
    syncTicketSelect();
    if (!state.currentChat) {
        syncHeader();
        sidebar.renderSidebar();
        return;
    }
    try {
        const updated = await api(`/workflows/studio/tasks/${state.currentChat.id}/controls`, { method: 'PATCH', body: { project_id: projectId } });
        Object.assign(state.currentChat, updated);
        const item = state.chats.find((chat) => Number(chat.id) === Number(updated.id));
        if (item) Object.assign(item, updated);
        sidebar.renderSidebar();
        syncHeader();
        toast('Thread moved to the selected project.');
    } catch (error) {
        toast(error.message || 'Could not change the project.', 'error');
        syncProjectSelect();
    }
}

function changeTicketScope(event) {
    const ticketId = Number(event.target.value || 0);
    state.draft.ticket_id = ticketId || null;
    state.attachments = state.attachments.filter((item) => !item.ticket_id);
    if (ticketId) {
        const item = ticketItemsForProject(state.currentChat?.project_id || state.selectedProjectId || state.draft.project_id).find(
            (entry) => Number(entry.ticket_id || entry.id) === ticketId
        );
        if (item)
            state.attachments.unshift({
                key: `ticket:${ticketId}`,
                label: item.ticket_title || item.text || `Ticket #${ticketId}`,
                text: item.text || item.response_text || item.ticket_title || '',
                ticket_id: ticketId,
                source: item.source || 'ticket',
                sourceLabel: `Ticket${item.lane || item.lane_name || item.column_name ? ` · ${item.lane || item.lane_name || item.column_name}` : ''}`
            });
    }
    threads_composer.renderAttachments();
}

async function changeComposerPermission(event) {
    const mode = event.target.value;
    state.draft.permission_mode = mode;
    if (!state.currentChat) return;
    try {
        await api(`/workflows/studio/tasks/${state.currentChat.id}/controls`, {
            method: 'PATCH',
            body: { permission_profile: { mode } }
        });
        state.currentChat.permission_profile = { mode };
        toast(`${event.target.options[event.target.selectedIndex].text} enabled.`);
    } catch (error) {
        toast(error.message || 'Could not change permissions.', 'error');
        syncPermissionSelect();
    }
}

const threadLive = createThreadLiveUpdates({
    token,
    isActive: (id) => state.workspaceMode === 'chat' && Number(state.currentChat?.id) === id,
    refresh: () => {
        if (!state.busy) refreshShell({ preserveConversation: false });
    },
    onStreamToken: (id, token) => {
        if (Number(state.currentChat?.id) === Number(id)) threads_transcript?.appendStreamToken?.(token);
    }
});

const threadCliMode = createThreadCliMode({
    el,
    token,
    toast,
    api,
    getContext: () => {
        const chat = state.currentChat;
        const draftBoard = !chat && state.boardScopedDraft ? boardByKey(state.selectedBoardKey) : null;
        const board = boardByKey(chat?.development_board_key) || boardForProject(chat?.project_id) || draftBoard;
        const projectId = chat?.project_id ?? state.selectedProjectId ?? state.draft?.project_id ?? board?.project_id ?? null;
        const project = state.projects.find((item) => Number(item.id) === Number(projectId)) || null;
        const backend =
            state.draft?.backend ||
            chat?.backend ||
            (typeof chat?.development === 'object' ? chat.development?.backend : '') ||
            project?.coding_backend ||
            'pi';
        const folder = String(project?.folder_location || project?.name || chat?.title || 'project');
        return {
            chatId: chat?.id || null,
            projectId,
            boardId: board?.local_id || board?.id || null,
            backendId: String(backend || 'pi').toLowerCase(),
            projectName: project?.name || chat?.title || 'project',
            folderLabel: folder.split(/[/\\]/).filter(Boolean).pop() || project?.name || 'project',
            workspaceMode: state.workspaceMode,
            boardScopedDraft: isBoardScopedDraft()
        };
    }
});

const disconnectLiveUpdates = threadLive.disconnect;
const connectLiveUpdates = threadLive.connect;
window.addEventListener('pagehide', () => {
    threadSession.cancel();
    threadLive.disconnect();
});

function openSidebar() {
    el('sidebar-open').setAttribute('aria-expanded', 'true');
    el('studio-sidebar').classList.add('open');
    el('drawer-backdrop').classList.remove('hidden');
}

function openInspector() {
    el('studio-shell').classList.remove('inspector-closed');
    el('task-inspector').classList.add('open');
    if (window.innerWidth <= 980) el('drawer-backdrop').classList.remove('hidden');
    threads_inspector.renderInspector();
}

function closeInspector() {
    el('task-inspector').classList.remove('open');
    if (window.innerWidth > 980) el('studio-shell').classList.add('inspector-closed');
    if (!el('studio-sidebar').classList.contains('open')) el('drawer-backdrop').classList.add('hidden');
}

function closeDrawers() {
    el('sidebar-open').setAttribute('aria-expanded', 'false');
    el('studio-sidebar').classList.remove('open');
    el('task-inspector').classList.remove('open');
    el('drawer-backdrop').classList.add('hidden');
}

function closeDrawersAfterNavigation() {
    // Restoring the initial route can finish after the user opens the project drawer.
    if (state.ready && window.innerWidth <= 680) closeDrawers();
}

installTooltipPortal();

function resizePrompt() {
    const input = el('task-prompt');
    input.style.height = 'auto';
    input.style.height = `${Math.min(180, Math.max(48, input.scrollHeight))}px`;
    syncMessageClientAction();
}

function syncMessageClientAction() {
    const reply = el('message-list')?.querySelector('[data-source-reply]');
    if (reply) reply.hidden = Boolean(el('task-prompt').value.trim() || state.busy || isActiveAgentRun(state.currentRun));
}

function syncComposerAvailability() {
    const available = state.ready && !state.routeLoading && !state.busy;
    const awaitingRecovery = state.currentRun?.origin === 'proactive_orchestrator'
        && state.currentRun.status === 'blocked' && state.currentRun.waiting_kind !== 'human_review';
    el('task-prompt').disabled = !available;
    el('send-button').disabled = !available || (awaitingRecovery && !state.editingCommandId);
    syncMessageClientAction();
}

function developmentChatById(chatId) {
    const targetId = Number(chatId || 0);
    if (!targetId) return null;
    return [...state.chats, ...state.archivedChats].find((chat) => Number(chat.id) === targetId && chat.development === true) || null;
}

function boardHasTerminalProject(board) {
    return Boolean(board?.project_id && projectById(board.project_id));
}

// Global "On startup, go to terminals." (default on): Development home / project home
// lands on that project's terminals. Explicit thread/plan/kanban/terminals URLs are untouched.
async function openStartupTerminals(projectId, options) {
    const id = Number(projectId || 0);
    if (!id || !projectById(id)) return false;
    const board = boardForProject(id);
    const urlOptions = { replace: !options?.fromHistory };
    if (boardHasTerminalProject(board)) await openBoardTerminals(board.key, urlOptions);
    else await terminals.openProjectTerminals(id, urlOptions);
    return true;
}

async function restoreDevelopmentHome(options) {
    const requested = developmentChatById(options?.lastChatId);
    const initial = requested || state.chats[0] || null;
    // "On startup, go to terminals" is only for an explicit Play action, not visiting /development/.
    if (initial) {
        await loadChat(initial.id, {
            quiet: true,
            replaceUrl: !options?.fromHistory
        });
        return;
    }
    startNewDevelopment({ updateUrl: false });
    setDevelopmentLocation('/development/new/', { replace: true });
}

function primeInitialWorkspace(route) {
    if (route.kind === 'project_terminals') {
        terminals.primeTerminalSelection({ projectId: route.projectId });
        setWorkspaceMode('terminals', { focus: false, updateUrl: false });
        return;
    }
    if (route.kind === 'board' && route.view === 'terminals') {
        terminals.primeTerminalSelection({ boardKey: route.boardKey });
        state.selectedBoardKey = route.boardKey;
        setWorkspaceMode('terminals', { focus: false, updateUrl: false });
        return;
    }
    if (route.kind === 'board' && route.view === 'plan') {
        state.selectedBoardKey = route.boardKey;
        setWorkspaceMode('plan', {
            focus: false,
            updateUrl: false,
            boardPlan: true
        });
        return;
    }
    if (route.kind === 'workspace' && route.mode === 'terminals_home') {
        setWorkspaceMode('terminals_home', { focus: false, updateUrl: false });
        return;
    }
    if (route.kind === 'workspace' && route.mode === 'incoming') {
        // Start proposals soft-fetch in parallel with catalog so Cmd+R is not
        // gated on sidebar/boards/workflows.
        setWorkspaceMode('incoming', { focus: false, updateUrl: false });
    }
}

async function restoreDevelopmentLocation(options) {
    const requestedLocation = window.location.href;
    if (planning.hasUnsavedChanges() && !(await planning.beforeLeave())) {
        if (options?.fromHistory) window.history.pushState({}, '', acceptedLocation);
        return;
    }
    state.routeLoading = true;
    syncComposerAvailability();
    const route = developmentRoute();
    try {
        incoming.clearProposalReview();
        document.querySelectorAll('dialog[open]').forEach((dialog) => dialog.close());
        if (route.kind === 'home') {
            await restoreDevelopmentHome(options);
            return;
        }
        if (route.kind === 'recent') {
            showEmptyTask();
            setWorkspaceMode('chat', { focus: false, updateUrl: false });
            sidebar.openRecents();
            return;
        }
        if (route.kind === 'thread') {
            const thread = developmentChatById(route.chatId);
            // A just-created thread can be missing from the sidebar catalog
            // for a beat. Try loading it by id before treating the deep link
            // as gone; only bounce to /development/new/ when that fails.
            if (thread) {
                await loadChat(thread.id, { quiet: true, updateUrl: false });
            } else {
                await loadChat(route.chatId, { quiet: true, updateUrl: false });
                if (Number(state.currentChat?.id) !== Number(route.chatId)) {
                    startNewDevelopment({ updateUrl: false });
                    setDevelopmentLocation('/development/new/', { replace: true });
                    return;
                }
            }
        } else if (route.kind === 'new') {
            startNewDevelopment({ updateUrl: false });
            el('task-prompt').focus();
        } else if (route.kind === 'workspace') {
            setWorkspaceMode(route.mode, { focus: false, updateUrl: false });
            if (route.proposalKey !== undefined) incoming.openProposalReview(route.proposalKey);
            if (route.mode === 'workflows') await workflows.showWorkflowRoute(route.workflowId || 0);
        } else if (route.kind === 'project_terminals') {
            await terminals.openProjectTerminals(route.projectId, {
                updateUrl: false
            });
        } else if (route.kind === 'board') {
            const board = boardByKey(route.boardKey);
            if (!board) {
                startNewDevelopment({ updateUrl: false });
                setDevelopmentLocation('/development/new/', { replace: true });
                return;
            }
            selectBoard(board.key, { updateUrl: false });
            if (route.view === 'plan') {
                // A plan opened by deep link gets its board Kanban as the history entry
                // behind it, so the browser Back button lands on the Kanban too.
                if (!options?.fromHistory) seedPlanHistory(window.history, window.location, developmentBoardPath(board.key, 'kanban'));
                // Do not hold routeLoading for the plan fetch: sidebar/switcher stay usable.
                openBoardPlan(board.key, { updateUrl: false }).catch(() => {});
            }
            else if (route.view === 'kanban') {
                const detail = await openBoardKanban(board.key, { updateUrl: false });
                if (route.ticketId && detail && state.workspaceMode === 'kanban' && state.selectedBoardKey === board.key) {
                    const ticket = (state.boardTickets[board.key] || []).find((item) => Number(item.ticket_id || item.id) === Number(route.ticketId));
                    if (ticket) boards.openKanbanTicketDialog(ticket.key);
                    else toast('This task is no longer on this board. Refresh the plan before opening it.', 'error');
                }
            } else if (route.view === 'terminals') await openBoardTerminals(board.key, { updateUrl: false });
            else if (route.view === 'incoming') {
                setWorkspaceMode('incoming', { focus: false, updateUrl: false });
            } else if (route.view === 'settings') await sidebar.openBoardLinkDialog(board.key);
        }
        if (!options?.fromHistory && window.location.href === requestedLocation) setDevelopmentLocation(route.path, { replace: true });
    } finally {
        state.routeLoading = false;
        // 2026-11-12 header-phone1: the route has loaded, so the header now knows its mode;
        // CSS keeps the badge / Play / switches invisible (space reserved) until then.
        el('development-task-header')?.setAttribute('data-mode-known', '');
        syncComposerAvailability();
    }
}

async function init() {
    const desktopActionToken = new URLSearchParams(window.location.hash.slice(1)).get('desktop-action');
    if (desktopActionToken) history.replaceState(null, '', window.location.pathname + window.location.search);
    try {
        state.draft.reasoning_effort = window.localStorage.getItem('decisions-development-reasoning-effort') || 'medium';
        state.draft.service_tier = window.localStorage.getItem('decisions-development-service-tier') || 'standard';
    } catch (_) {
        /* Defaults remain usable without local storage. */
    }
    bindEvents();
    threads_composer.renderAttachments();
    threads_inspector.renderInspector();
    primeInitialWorkspace(developmentRoute());
    const chatData = await refreshShell({ preserveConversation: true });
    await restoreDevelopmentLocation({
        lastChatId: Number(chatData.last_chat_id || 0)
    });
    if (desktopActionToken) {
        try {
            const action = await api('/workflows/studio/sidebar/desktop-action', {
                method: 'POST', body: { token: desktopActionToken }
            });
            await sidebar.runDesktopBoardAction(action);
        } catch (error) { toast(error.message || 'Could not open the desktop action.', 'error'); }
    }
    const googleStatus = new URLSearchParams(window.location.search || '').get('google');
    if (googleStatus === 'connected') toast('Google connected. Gmail is ready.');
    else if (googleStatus === 'error') toast('Google could not be connected. Try reconnecting again.', 'error');
    if (googleStatus) {
        const cleanUrl = new URL(window.location.href);
        cleanUrl.searchParams.delete('google');
        window.history.replaceState({}, '', cleanUrl.pathname + cleanUrl.search + cleanUrl.hash);
    }
    state.ready = true;
    if (state.pendingHistoryRestore) {
        state.pendingHistoryRestore = false;
        restoreDevelopmentLocation({ fromHistory: true });
    }
    syncComposerAvailability();
    const initialChatLoad = state.chatLoadToken;
    api('/workflows/studio/routing-assessment', {
        method: 'POST',
        body: {
            instruction: '',
            chat_id: state.currentChat?.id || undefined,
            board_key: state.currentChat?.id ? undefined : boardByKey(state.selectedBoardKey)?.key,
            ticket_title: '',
            ticket_description: '',
            has_images: false,
            recent_messages: []
        }
    })
        .then((assessment) => {
            if (assessment?.route && !state.routingAssessment && state.chatLoadToken === initialChatLoad
                && state.workspaceMode === 'chat' && !state.submittingPrompt && !el('task-prompt').value.trim()) {
                state.routingAssessment = assessment;
                threads_composer.updateModelLabel();
            }
        })
        .catch(() => {});
    state.elapsedTimer = window.setInterval(updateElapsedTime, 1000);
    state.polling = window.setInterval(() => {
        // req 2026-10-22: Incoming never polls; it is updated only by /api/ws pushes.
        if (document.visibilityState !== 'visible' || state.busy || state.workspaceMode === 'incoming') return;
        refreshShell({ preserveConversation: true, background: true });
    }, 6000);
}

function bindEvents() {
    // Capture outside clicks even when another header control stops propagation.
    document.addEventListener('click', (event) => {
        if (!event.target.closest('#thread-terminal-menu')) closeThreadTerminalMenu();
    }, true);
    document.addEventListener('click', (event) => {
        if (!event.target.closest('#board-context-menu')) sidebar.closeBoardContextMenu();
        if (!event.target.closest('#ticket-context-menu') && !event.target.closest('[data-kanban-menu]')) boards.closeTicketContextMenu();
        if (!event.target.closest('#thread-context-menu')) sidebar.closeThreadContextMenu();
        if (!event.target.closest('.development-run-popover') && !event.target.closest('[data-ticket-run-status]'))
            document.querySelector('.development-run-popover')?.remove();
        if (!event.target.closest('#scheduled-row-menu') && !event.target.closest('[data-scheduled-menu]')) automations.closeScheduledRowMenu();
    });
    window.addEventListener('resize', () => {
        if (el('model-dialog').open) threads_composer.positionModelDialog();
    });
    el('thread-rename-form').addEventListener('submit', renameThread);
    el('thread-form').addEventListener('submit', saveThread);
    el('composer-board-button').addEventListener('click', () => togglePicker('composer-board-button', 'composer-board-menu'));
    el('composer-ticket-button').addEventListener('click', () => togglePicker('composer-ticket-button', 'composer-ticket-menu'));
    el('composer-permission-select').addEventListener('change', changeComposerPermission);
    el('composer-guidance-scope').addEventListener('change', threads_composer.changeGuidanceScope);
    el('composer-time-toggle').addEventListener('click', () => updateThreadTime(state.threadTime && !state.threadTime.paused ? 'pause' : 'play'));
    el('studio-composer').addEventListener('submit', threads_composer.sendPrompt);
    el('task-prompt').addEventListener('input', () => {
        resizePrompt();
        threads_composer.scheduleRoutePreview();
    });
    el('task-prompt').addEventListener('keydown', (event) => {
        if (event.key === 'Enter' && !event.shiftKey) {
            event.preventDefault();
            if (event.repeat || event.isComposing) return;
            el('studio-composer').requestSubmit();
        }
    });
    el('model-button').addEventListener('click', threads_composer.openModelDialog);
    document
        .querySelectorAll('[data-model-pane]')
        .forEach((button) => button.addEventListener('click', () => threads_composer.openModelPane(button.dataset.modelPane)));
    document
        .querySelectorAll('[data-prompt-mode]')
        .forEach((button) => button.addEventListener('click', () => threads_composer.setRunMode(
            button.dataset.promptMode === 'plan' && button.getAttribute('aria-pressed') === 'true' ? 'full' : button.dataset.promptMode
        )));
    el('prompt-playwright-toggle').addEventListener('click', threads_composer.togglePromptPlaywright);
    el('model-submenu-back').addEventListener('click', threads_composer.closeModelPane);
    el('complexity-settings-button').addEventListener('click', (event) => { event.stopPropagation(); threads_composer.openComplexityDialog(); });
    el('complexity-dialog-close').addEventListener('click', () => el('complexity-dialog').close());
    el('model-submenu-search').addEventListener('input', (event) => threads_composer.renderModelPaneChoices('model', event.target.value));
    el('mode-button').addEventListener('click', threads_composer.openModeDialog);
    el('mode-form').addEventListener('submit', threads_composer.applyRunMode);
    el('model-form').addEventListener('submit', (event) => event.preventDefault());
    // '+' opens the native file picker directly (no menu); files go through uploadFiles with source 'picker'.
    el('attach-button').addEventListener('click', () => el('context-file-input').click());
    el('composer-plan-button').addEventListener('click', threads_composer.toggleComposerActionMenu);
    el('composer-action-menu')
        .querySelectorAll('[data-composer-action]')
        .forEach((button) => button.addEventListener('click', () => threads_composer.runComposerAttachmentAction(button.dataset.composerAction)));
    el('composer-skill-search')?.addEventListener('input', (event) => threads_composer.renderComposerSkillMenu(event.target.value));
    document.querySelectorAll('[data-context-source]').forEach((button) =>
        button.addEventListener('click', () => {
            state.contextSource = button.dataset.contextSource;
            threads_composer.renderContextSource(state.contextSource === 'project');
        })
    );
    el('context-manual-add').addEventListener('click', threads_composer.addManualContext);
    el('context-file-input').addEventListener('change', threads_composer.uploadContextFiles);
    threads_composer.bindComposerDrop();
    document.querySelectorAll('[data-dialog-close]').forEach((button) =>
        button.addEventListener('click', () => {
            button.closest('dialog')?.close('cancel');
        })
    );
    el('artifact-approve').addEventListener('click', () => threads_inspector.reviewArtifact('approved'));
    el('artifact-request-changes').addEventListener('click', () => threads_inspector.reviewArtifact('changes_requested'));
    el('stop-run-button').addEventListener('click', threads_composer.stopRun);
    el('message-list').addEventListener('click', (event) => {
        if (event.target.closest('[data-stop-proactive-turn]')) threads_composer.stopRun();
    });
    el('thread-terminal-button')?.addEventListener('click', (event) => {
        event.stopPropagation();
        closeThreadTerminalMenu();
        toggleThreadTerminal();
    });
    el('thread-terminal-button')?.addEventListener('contextmenu', openThreadTerminalMenu);
    el('thread-terminal-button')?.addEventListener('keydown', (event) => {
        if (event.key === 'ContextMenu' || (event.shiftKey && event.key === 'F10')) openThreadTerminalMenu(event);
    });
    el('thread-menu-terminal')?.addEventListener('click', goToThreadProjectTerminal);
    el('thread-menu-startup-terminals')?.addEventListener('click', (event) => {
        event.stopPropagation();
        togglePlayOpensTerminals();
    });
    el('thread-terminal-menu')?.addEventListener('keydown', (event) => {
        if (['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) {
            event.preventDefault();
            const items = [el('thread-menu-terminal'), el('thread-menu-startup-terminals')].filter(Boolean);
            const index = items.indexOf(document.activeElement);
            const next =
                event.key === 'Home' ? 0
                : event.key === 'End' ? items.length - 1
                : event.key === 'ArrowUp' ? (index <= 0 ? items.length - 1 : index - 1)
                : (index + 1) % items.length;
            items[next]?.focus();
        }
        if (event.key === 'Tab') closeThreadTerminalMenu();
    });
    el('thread-more-button').addEventListener('click', (event) => {
        event.stopPropagation();
        toggleThreadHeaderMenu();
    });
    el('thread-menu-details').addEventListener('click', () => {
        closeThreadHeaderMenu();
        openInspector();
    });
    el('thread-menu-original-source').addEventListener('click', () => {
        const chat = state.currentChat;
        if (!chat?.proposal_source_review_key) return;
        closeThreadHeaderMenu();
        incoming.openSubmittedProposalSource({
            chatId: chat.id, reviewKey: chat.proposal_source_review_key, opener: el('thread-more-button')
        });
    });
    el('thread-menu-clear-context').addEventListener('click', clearThreadContext);
    el('thread-menu-edit-time').addEventListener('click', openTimeDialog);
    el('thread-menu-done')?.addEventListener('click', async () => {
        closeThreadHeaderMenu();
        await boards.markLinkedTicketDone?.(state.currentChat);
    });
    el('time-play-button').addEventListener('click', () => updateThreadTime('play'));
    el('time-pause-button').addEventListener('click', () => updateThreadTime('pause'));
    el('time-reset-button').addEventListener('click', () => updateThreadTime('reset'));
    el('inspector-close').addEventListener('click', closeInspector);
    el('drawer-backdrop').addEventListener('click', closeDrawers);
    document.querySelectorAll('.inspector-tabs button').forEach((button) =>
        button.addEventListener('click', () => {
            state.currentTab = button.dataset.tab;
            if (state.currentTab !== 'changes') state.selectedChangePath = '';
            document.querySelectorAll('.inspector-tabs button').forEach((item) => item.classList.toggle('active', item === button));
            threads_inspector.renderInspector();
            if (state.currentTab === 'changes') threads_inspector.loadInspectorChanges();
        })
    );
    document.addEventListener('keydown', (event) => {
        if (event.key === 'Escape') {
            closeThreadTerminalMenu({ restoreFocus: true });
            closeThreadHeaderMenu({ restoreFocus: true });
            closePickerMenus();
            automations.closeAutomationImportMenu();
            automations.closeScheduledRowMenu();
            threads_composer.closeComposerActionMenu();
            sidebar.closeBoardContextMenu();
            boards.closeTicketContextMenu();
            document.querySelector('.development-run-popover')?.remove();
            if (el('model-dialog').open) el('model-dialog').close('cancel');
            closeDrawers();
        }
    });
    document.addEventListener('click', (event) => {
        if (!event.target.closest('.composer-picker')) closePickerMenus();
        if (!event.target.closest('#scheduled-import-picker')) automations.closeAutomationImportMenu();
        if (!event.target.closest('#composer-action-menu') && !event.target.closest('#composer-plan-button')) threads_composer.closeComposerActionMenu();
        if (!event.target.closest('#thread-header-menu') && !event.target.closest('#thread-more-button')) closeThreadHeaderMenu();
        if (el('model-dialog').open && !event.target.closest('#model-dialog') && !event.target.closest('#model-button')) el('model-dialog').close('cancel');
    });
    document.addEventListener('click', (event) => {
        const button = event.target.closest?.('[data-board-view-switch] [data-board-view]');
        if (button && button.getAttribute('aria-disabled') !== 'true') switchBoardView(button.dataset.boardView);
    });
    window.addEventListener('popstate', () => {
        // A Back/Forward or in-app push before startup finished is replayed once startup is ready, so the
        // URL the user navigated to wins over the route startup began restoring.
        if (state.ready) restoreDevelopmentLocation({ fromHistory: true });
        else state.pendingHistoryRestore = true;
    });
}

const sidebar = createSidebar({
    context: {
        get archivedChats() {
            return state.archivedChats;
        },
        get automations() {
            return state.automations;
        },
        get boards() {
            return state.boards;
        },
        get chats() {
            return state.chats;
        },
        get currentChat() {
            return state.currentChat;
        },
        get selectedBoardKey() {
            return state.selectedBoardKey;
        },
        set selectedBoardKey(value) {
            state.selectedBoardKey = value;
        },
        get workflows() {
            return state.workflows;
        },
        get workspaceMode() {
            return state.workspaceMode;
        }
    },
    actions: {
        acknowledgeReadyThread,
        api: (...args) => api(...args),
        boardByKey: (...args) => boardByKey(...args),
        boardForProject: (...args) => boardForProject(...args),
        boardSupportsKanban: (...args) => boardSupportsKanban(...args),
        closeDrawers: (...args) => closeDrawers(...args),
        confirmAction: (...args) => confirmAction(...args),
        deleteThread: (...args) => deleteThread(...args),
        escapeHtml: (...args) => escapeHtml(...args),
        forceRefreshKanbanBoard: (...args) => boards.forceRefreshKanbanBoard(...args),
        getKanbanViewMode: (...args) => boards.getKanbanViewMode(...args),
        getTerminalSessions: (...args) => terminals.getTerminalSessions(...args),
        hasStartupTerminalCommands: (...args) => hasStartupTerminalCommands(...args),
        setTerminalProjectRunning: (...args) => terminals.setTerminalProjectRunning(...args),
        terminalProjectActionIcon: (...args) => terminalProjectActionIcon(...args),
        incomingProposalCount: () => incoming.incomingProposalCount(),
        loadChat: (...args) => loadChat(...args),
        loadBoardTickets: (...args) => loadBoardTickets(...args),
        canMarkLinkedTicketDone: (...args) => boards.canMarkLinkedTicketDone(...args),
        markLinkedTicketDone: (...args) => boards.markLinkedTicketDone(...args),
        prepareLinkedTicketDone: (...args) => boards.prepareLinkedTicketDone(...args),
        loadProjectTerminalSessions: (...args) => terminals.loadProjectTerminalSessions(...args),
        openBoardFromSidebar: (...args) => openBoardFromSidebar(...args),
        openBoardKanban: (...args) => openBoardKanban(...args),
        openBoardPlan: (...args) => openBoardPlan(...args),
        openBoardTerminals: (...args) => openBoardTerminals(...args),
        playOpensTerminals: () => playOpensTerminals(),
        openKanbanTicketDialog: (...args) => boards.openKanbanTicketDialog(...args),
        openRenameThreadDialog: (...args) => openRenameThreadDialog(...args),
        openSidebar: (...args) => openSidebar(...args),
        openWorkflowComposer: (...args) => workflows.openWorkflowComposer(...args),
        openThreadDialog: (...args) => openThreadDialog(...args),
        paintTerminalProjectGrid: (...args) => terminals.paintTerminalProjectGrid(...args),
        projectById: (...args) => projectById(...args),
        providerName: (...args) => providerName(...args),
        refreshIncomingData: (...args) => incoming.refreshIncomingData(...args),
        refreshShell: (...args) => refreshShell(...args),
        setKanbanViewMode: (...args) => boards.setKanbanViewMode(...args),
        setWorkspaceMode: (...args) => setWorkspaceMode(...args),
        showEmptyTask: (...args) => showEmptyTask(...args),
        startBoardDevelopment: (...args) => startBoardDevelopment(...args),
        startNewDevelopmentFromSidebar: (...args) => startNewDevelopmentFromSidebar(...args),
        systemFileManagerLabel: (...args) => systemFileManagerLabel(...args),
        threadIsProcessing: (...args) => threadIsProcessing(...args),
        threadIsReadyUnaddressed: (...args) => threadIsReadyUnaddressed(...args),
        threadRowContentHtml: (...args) => threadRowContentHtml(...args),
        updateThreadTimer: (...args) => updateSidebarThreadTime(...args),
        toast: (...args) => toast(...args),
        unlinkIncomingChannel: (...args) => incoming.unlinkIncomingChannel(...args),
        waitForRouteReady: (...args) => waitForRouteReady(...args)
    },
    el
});

const automations = createAutomations({
    context: {
        get archivedChats() {
            return state.archivedChats;
        },
        get automations() {
            return state.automations;
        },
        set automations(value) {
            state.automations = value;
        },
        get boards() {
            return state.boards;
        },
        get projects() {
            return state.projects;
        },
        get chats() {
            return state.chats;
        },
        get currentChat() {
            return state.currentChat;
        },
        get providers() {
            return state.providers;
        },
        get workflows() {
            return state.workflows;
        },
        get workspaceMode() {
            return state.workspaceMode;
        }
    },
    actions: {
        api: (...args) => api(...args),
        catalogModels: (...args) => catalogModels(args[0], state.modelCatalogs),
        confirmAction: (...args) => confirmAction(...args),
        developmentInstruction: (...args) => threads_composer.developmentInstruction(...args),
        ensureProviderCatalogs: (...args) => ensureProviderCatalogs(...args),
        escapeHtml: (...args) => escapeHtml(...args),
        formatDateTime: (...args) => formatDateTime(...args),
        setWorkspaceMode: (...args) => setWorkspaceMode(...args),
        loadChat: (...args) => loadChat(...args),
        providerLabel: (...args) => providerLabel(args[0], state.providers),
        refreshShell: (...args) => refreshShell(...args),
        statusLabel: (...args) => statusLabel(...args),
        threadBoard: (...args) => sidebar.threadBoard(...args),
        setDevelopmentLocation: (...args) => setDevelopmentLocation(...args),
        toast: (...args) => toast(...args)
    },
    el
});

const incoming = createIncoming({
    shared: { fileDropZoneHtml, proposalThreadToast },
    context: {
        get projects() {
            return state.projects;
        },
        get attachments() {
            return state.attachments;
        },
        set attachments(value) {
            state.attachments = value;
        },
        get boardTickets() {
            return state.boardTickets;
        },
        get boards() {
            return state.boards;
        },
        get workspaceMode() {
            return state.workspaceMode;
        }
    },
    actions: {
        api: (...args) => api(...args),
        confirmAction: (...args) => confirmAction(...args),
        escapeHtml: (...args) => escapeHtml(...args),
        formatDateTime: (...args) => formatDateTime(...args),
        loadBoardTickets: (...args) => loadBoardTickets(...args),
        loadChat: (...args) => loadChat(...args),
        openBoardKanban: (...args) => openBoardKanban(...args),
        openKanbanTicketDialog: (...args) => boards.openKanbanTicketDialog(...args),
        refreshShell: (...args) => refreshShell(...args),
        renderAttachments: (...args) => threads_composer.renderAttachments(...args),
        renderSidebar: (...args) => sidebar.renderSidebar(...args),
        resizePrompt: (...args) => resizePrompt(...args),
        toast: (...args) => toast(...args)
    },
    el
});

const workflows = createWorkflows({
    context: {
        get boards() {
            return state.boards;
        },
        get projects() {
            return state.projects;
        },
        get providers() {
            return state.providers;
        },
        get runs() {
            return state.runs;
        },
        set runs(value) {
            state.runs = value;
        },
        get skills() {
            return state.skills;
        },
        get workflows() {
            return state.workflows;
        },
        get workspaceMode() {
            return state.workspaceMode;
        }
    },
    actions: {
        api: (...args) => api(...args),
        catalogModels: (...args) => catalogModels(args[0], state.modelCatalogs),
        confirmAction: (...args) => confirmAction(...args),
        ensureProviderCatalogs: (...args) => ensureProviderCatalogs(...args),
        escapeHtml: (...args) => escapeHtml(...args),
        loadChat: (...args) => loadChat(...args),
        refreshShell: (...args) => refreshShell(...args),
        runForWorkflow: (...args) => runForWorkflow(...args),
        setLocation: (path, options) => setDevelopmentLocation(path, options),
        statusLabel: (...args) => statusLabel(...args),
        toast: (...args) => toast(...args)
    },
    el
});

const boards = createBoards({
    context: {
        get boardLoadErrors() {
            return state.boardLoadErrors;
        },
        get archivedChats() {
            return state.archivedChats;
        },
        set archivedChats(value) {
            state.archivedChats = value;
        },
        get attachments() {
            return state.attachments;
        },
        set attachments(value) {
            state.attachments = value;
        },
        get boardDetails() {
            return state.boardDetails;
        },
        get boardTickets() {
            return state.boardTickets;
        },
        get chats() {
            return state.chats;
        },
        set chats(value) {
            state.chats = value;
        },
        get currentChat() {
            return state.currentChat;
        },
        set currentChat(value) {
            state.currentChat = value;
        },
        get currentRun() {
            return state.currentRun;
        },
        set currentRun(value) {
            state.currentRun = value;
        },
        get currentWorkflow() {
            return state.currentWorkflow;
        },
        set currentWorkflow(value) {
            state.currentWorkflow = value;
        },
        get selectedBoardKey() {
            return state.selectedBoardKey;
        }
    },
    actions: {
        api: (...args) => api(...args),
        boardByKey: (...args) => boardByKey(...args),
        cacheBoardDetail: (...args) => cacheBoardDetail(...args),
        closeBoardContextMenu: (...args) => sidebar.closeBoardContextMenu(...args),
        confirmAction: (...args) => confirmAction(...args),
        escapeHtml: (...args) => escapeHtml(...args),
        loadBoardTickets: (...args) => loadBoardTickets(...args),
        loadChat: (...args) => loadChat(...args),
        openBoardContextMenu: (...args) => sidebar.openBoardContextMenu(...args),
        openBoardLinkDialog: (...args) => sidebar.openBoardLinkDialog(...args),
        providerName: (...args) => providerName(...args),
        renderAttachments: (...args) => threads_composer.renderAttachments(...args),
        renderSidebar: (...args) => sidebar.renderSidebar(...args),
        resizePrompt: (...args) => resizePrompt(...args),
        startBoardDevelopment: (...args) => startBoardDevelopment(...args),
        statusLabel: (...args) => statusLabel(...args),
        syncTicketSelect: (...args) => syncTicketSelect(...args),
        toast: (...args) => toast(...args)
    },
    el
});

const terminals = createTerminals({
    context: {
        get boards() {
            return state.boards;
        },
        get projects() {
            return state.projects;
        },
        get selectedBoardKey() {
            return state.selectedBoardKey;
        },
        set selectedBoardKey(value) {
            state.selectedBoardKey = value;
        },
        get workspaceMode() {
            return state.workspaceMode;
        }
    },
    actions: {
        api: (...args) => api(...args),
        boardByKey: (...args) => boardByKey(...args),
        escapeHtml: (...args) => escapeHtml(...args),
        projectById: (...args) => projectById(...args),
        renderSidebar: (...args) => sidebar.renderSidebar(...args),
        setDevelopmentLocation: (...args) => setDevelopmentLocation(...args),
        setWorkspaceMode: (...args) => setWorkspaceMode(...args),
        syncHeader: (...args) => syncHeader(...args),
        terminalActionApi: (...args) => terminalActionApi(...args),
        toast: (...args) => toast(...args)
    },
    el,
    token
});

const threads_transcript = createThreadsTranscript({
    context: {
        get turnRoutes() {
            return state.turnRoutes || {};
        },
        get currentChat() {
            return state.currentChat;
        },
        get currentRun() {
            return state.currentRun;
        },
        get currentWorkflowRun() {
            return state.currentWorkflowRun;
        },
        get currentWorkflow() {
            return state.currentWorkflow;
        },
        get controlState() {
            return state.controlState;
        },
        get skills() {
            return state.skills;
        },
        get workflows() {
            return state.workflows;
        }
    },
    actions: {
        bindConversationActions: (...args) => bindConversationActions(...args),
        escapeHtml: (...args) => escapeHtml(...args),
        formatSeconds: (...args) => formatSeconds(...args),
        isActiveAgentRun: (...args) => isActiveAgentRun(...args),
        actionLabel: (...args) => threads_composer.actionLabel(...args),
        resolveInteraction: (...args) => threads_composer.resolveInteraction(...args),
        statusLabel: (...args) => statusLabel(...args),
        workflowRunId: (...args) => workflowRunId(...args),
        workflowStepList: (...args) => workflows.workflowStepList(...args)
    },
    el,
    token
});

const threads_composer = createThreadsComposer({
    context: {
        get attachments() {
            return state.attachments;
        },
        set attachments(value) {
            state.attachments = value;
        },
        get boards() {
            return state.boards;
        },
        get busy() {
            return state.busy;
        },
        set busy(value) {
            state.busy = value;
        },
        get chats() {
            return state.chats;
        },
        get contextSource() {
            return state.contextSource;
        },
        set contextSource(value) {
            state.contextSource = value;
        },
        get controlState() {
            return state.controlState;
        },
        get currentChat() {
            return state.currentChat;
        },
        get currentRun() {
            return state.currentRun;
        },
        get currentWorkflow() {
            return state.currentWorkflow;
        },
        get guidanceRunId() {
            return state.guidanceRunId;
        },
        set guidanceRunId(value) {
            state.guidanceRunId = value;
        },
        get guidanceScope() {
            return state.guidanceScope;
        },
        set guidanceScope(value) {
            state.guidanceScope = value;
        },
        get draft() {
            return state.draft;
        },
        get editingCommandId() {
            return state.editingCommandId;
        },
        set editingCommandId(value) {
            state.editingCommandId = value;
        },
        get inbox() {
            return state.inbox;
        },
        get modelCatalogs() {
            return state.modelCatalogs;
        },
        set modelCatalogs(value) {
            state.modelCatalogs = value;
        },
        get cliModelCatalogs() {
            return state.cliModelCatalogs;
        },
        set cliModelCatalogs(value) {
            state.cliModelCatalogs = value;
        },
        get cliModelMessages() {
            return state.cliModelMessages;
        },
        set cliModelMessages(value) {
            state.cliModelMessages = value;
        },
        get modelMenuPane() {
            return state.modelMenuPane;
        },
        set modelMenuPane(value) {
            state.modelMenuPane = value;
        },
        get projectContext() {
            return state.projectContext;
        },
        set projectContext(value) {
            state.projectContext = value;
        },
        get providers() {
            return state.providers;
        },
        set providers(value) {
            state.providers = value;
        },
        get ready() {
            return state.ready;
        },
        get routeLoading() {
            return state.routeLoading;
        },
        get routingAssessment() {
            return state.routingAssessment;
        },
        set routingAssessment(value) {
            state.routingAssessment = value;
        },
        get selectedBoardKey() {
            return state.selectedBoardKey;
        },
        set selectedBoardKey(value) {
            state.selectedBoardKey = value;
        },
        get selectedProjectId() {
            return state.selectedProjectId;
        },
        get skills() {
            return state.skills;
        },
        get usePlaywright() {
            return state.usePlaywright;
        },
        set usePlaywright(value) {
            state.usePlaywright = value;
        },
        get workspaceMode() {
            return state.workspaceMode;
        }
    },
    actions: {
        api: (...args) => api(...args),
        boardByKey: (...args) => boardByKey(...args),
        confirmAction: (...args) => confirmAction(...args),
        developmentRoute: (...args) => developmentRoute(...args),
        developmentChatById: (...args) => developmentChatById(...args),
        startNewDevelopment: (...args) => startNewDevelopment(...args),
        escapeHtml: (...args) => escapeHtml(...args),
        isActiveAgentRun: (...args) => isActiveAgentRun(...args),
        loadChat: (...args) => loadChat(...args),
        openInspector: (...args) => openInspector(...args),
        openBoardFromSidebar: (...args) => openBoardFromSidebar(...args),
        projectById: (...args) => projectById(...args),
        refreshShell: (...args) => refreshShell(...args),
        renderInspector: (...args) => threads_inspector.renderInspector(...args),
        renderSidebar: (...args) => sidebar.renderSidebar(...args),
        resizePrompt: (...args) => resizePrompt(...args),
        skillIconSvg: (...args) => threads_transcript.skillIconSvg(...args),
        syncComposerAvailability: (...args) => syncComposerAvailability(...args),
        toast: (...args) => toast(...args),
        workflowRunId: (...args) => workflowRunId(...args)
    },
    el,
    token
});

const threads_inspector = createThreadsInspector({
    context: {
        get activeArtifactIndex() {
            return state.activeArtifactIndex;
        },
        set activeArtifactIndex(value) {
            state.activeArtifactIndex = value;
        },
        get artifacts() {
            return state.artifacts;
        },
        get automations() {
            return state.automations;
        },
        get changeReview() {
            return state.changeReview;
        },
        set changeReview(value) {
            state.changeReview = value;
        },
        get changeReviewLoading() {
            return state.changeReviewLoading;
        },
        set changeReviewLoading(value) {
            state.changeReviewLoading = value;
        },
        get controlState() {
            return state.controlState;
        },
        get currentChat() {
            return state.currentChat;
        },
        get currentRun() {
            return state.currentRun;
        },
        get currentTab() {
            return state.currentTab;
        },
        set currentTab(value) {
            state.currentTab = value;
        },
        get currentWorkflow() {
            return state.currentWorkflow;
        },
        get doctor() {
            return state.doctor;
        },
        set doctor(value) {
            state.doctor = value;
        },
        get draft() {
            return state.draft;
        },
        get routingAssessment() {
            return state.routingAssessment;
        },
        get editingCommandId() {
            return state.editingCommandId;
        },
        set editingCommandId(value) {
            state.editingCommandId = value;
        },
        get plans() {
            return state.plans;
        },
        set plans(value) {
            state.plans = value;
        },
        get selectedChangePath() {
            return state.selectedChangePath;
        },
        set selectedChangePath(value) {
            state.selectedChangePath = value;
        }
    },
    actions: {
        renderCommandQueue: () => threads_composer.renderQueue(),
        actionLabel: (...args) => threads_composer.actionLabel(...args),
        api: (...args) => api(...args),
        boardForProject: (...args) => boardForProject(...args),
        closeInspector: (...args) => closeInspector(...args),
        continueRun: (...args) => threads_composer.continueRun(...args),
        copyText: (...args) => copyText(...args),
        escapeHtml: (...args) => escapeHtml(...args),
        formatDateTime: (...args) => formatDateTime(...args),
        gitStatusEntries: (...args) => threads_transcript.gitStatusEntries(...args),
        messageTime: (...args) => threads_transcript.messageTime(...args),
        openAutomationDialog: (...args) => automations.openAutomationDialog(...args),
        openModelDialog: (...args) => threads_composer.openModelDialog(...args),
        refreshShell: (...args) => refreshShell(...args),
        resizePrompt: (...args) => resizePrompt(...args),
        resolveInteraction: (...args) => threads_composer.resolveInteraction(...args),
        runAutomation: (...args) => automations.runAutomation(...args),
        safeArtifactUri: (...args) => safeArtifactUri(...args),
        selectWorkflow: (...args) => workflows.selectWorkflow(...args),
        setGuidanceScope: (value) => {
            state.guidanceScope = value === 'thread' ? 'thread' : 'workflow';
            threads_composer.syncGuidanceScope();
        },
        setWorkspaceMode: (...args) => setWorkspaceMode(...args),
        startWorkflow: (...args) => threads_composer.startWorkflow(...args),
        statusLabel: (...args) => statusLabel(...args),
        toast: (...args) => toast(...args),
        toggleAutomation: (...args) => automations.toggleAutomation(...args),
        undoTurnChanges: (...args) => undoTurnChanges(...args),
        workflowRunId: (...args) => workflowRunId(...args),
        workflowStepList: (...args) => workflows.workflowStepList(...args)
    },
    el,
    token
});

const reports = createReports({ api, root: el('reports-workspace'), escapeHtml, getPinnedProjectIds: () => sidebar.pinnedProjectIds() });

let planTicketLookup = 0;
async function openPlanTicket(boardKey, ticketId) {
    const board = boardByKey(boardKey);
    if (!board || board.provider !== 'decisions' || !Number.isSafeInteger(ticketId) || ticketId <= 0)
        throw new Error('This task does not have a valid Decisions board.');
    const planToken = state.planOpenToken;
    const lookup = ++planTicketLookup;
    await loadBoardTickets(board.key, { force: true, throwOnError: true });
    if (lookup !== planTicketLookup || state.workspaceMode !== 'plan' || state.selectedBoardKey !== board.key || state.planOpenToken !== planToken) return;
    const ticket = (state.boardTickets[board.key] || []).find((row) => Number(row.ticket_id || row.id) === ticketId);
    if (!ticket) throw new Error('This task is no longer on this board. Refresh the plan before opening it.');
    boards.openKanbanTicketDialog(ticket.key);
}

const planning = createPlanning({
    api,
    escapeHtml,
    openBoardPlan,
    openPlanTicket,
    openHome: () => setWorkspaceMode('plan'),
    openBoardLink: (boardKey) => sidebar.openBoardLinkDialog(boardKey),
    planControlsSlot: () => el('development-header-context'),
    setPlanCrumbs: (...rest) => {
        if (state.workspaceMode !== 'plan') return;
        const board = boardByKey(state.selectedBoardKey);
        const project = board && projectById(board.project_id);
        const name = project?.name || board?.name || '';
        renderPlanCrumbs(document, planCrumbs(name, ...rest));
    },
    pathForBoard: (boardKey) => developmentBoardPath(boardKey, 'plan'),
    toast
});

installNavigationGuard(planning, el('plan-root'), document, window);
sidebar.bindEvents();
automations.bindEvents();
incoming.bindEvents();
workflows.bindEvents();
boards.bindEvents();
terminals.bindEvents();
terminals.startTerminalPolling();
threadCliMode.bind();
loadPlayOpensTerminals();

init();
connectKanbanUpdates();

// Laya submissions: repaint thread rows (spinner / failed mark) from the events stream.
// Development lists only development threads; Laya never targets those, so rows are
// only updated when already listed here. Selection and focus are never touched.
window.addEventListener('decisionsai-laya-thread', (event) => {
    const id = Number(event?.detail?.threadId);
    if (!id || !state.chats.some((chat) => Number(chat.id) === id)) return;
    sidebar.renderSidebar();
});

// 2026-10-22 selthread: select_thread / open_thread tools push ui.thread.select over the
// events stream. Select + highlight + scroll the row, then ack so the tool knows a tab saw it.
// View-only: loadChat here never touches the Oracle's live chat.
function ackUiEvent(requestId) {
    if (!requestId) return;
    const token = document.querySelector('meta[name="decisionsai-internal-api-token"]')?.content || '';
    fetch('/api/events/ui/ack', {
        method: 'POST', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json', 'X-DecisionsAI-Internal-Token': token },
        body: JSON.stringify({ request_id: requestId })
    }).catch(() => {});
}
window.addEventListener('decisionsai-event', async (event) => {
    const detail = event?.detail || {};
    if (detail.type !== 'ui.thread.select') return;
    const data = detail.data || {};
    if (data.surface !== 'development') return;
    const id = Number(data.thread_id);
    if (!id) return;
    ackUiEvent(data.request_id);
    try {
        if (!state.chats.some((chat) => Number(chat.id) === id)) {
            const rows = await api('/agent-conversations?surface=development');
            const dev = (rows?.chats || []).filter((chat) => chat.development);
            state.chats = dev.filter((chat) => !chat.archived);
            state.archivedChats = dev.filter((chat) => chat.archived);
        }
        if (Number(state.currentChat?.id) !== id) await loadChat(id);
        else sidebar.renderSidebar();
        const row = document.querySelector(`.task-row[data-chat-id="${id}"]`);
        const wrap = row?.closest('.task-row-wrap');
        if (wrap) {
            wrap.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
            wrap.classList.add('ui-select-flash');
            setTimeout(() => wrap.classList.remove('ui-select-flash'), 1600);
        }
        if (data.focus) window.focus();
    } catch (err) {
        console.warn('ui.thread.select failed', err);
    }
});
