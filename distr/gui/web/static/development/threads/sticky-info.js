// Floating right-hand sticky Overview card for the Development thread view,
// replicating Antigravity's Overview card (Review +N -N, Files, Terminal,
// Plugins ›, Subagents, Background Tasks, Artifacts) with clean in-card
// drill-downs and responsive collapse on narrower screens.

const COLLAPSE_KEY = 'decisions.thread.overview.collapsed.v1';

const ICONS = {
    dots: '<svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="3.5" r="1.15" fill="currentColor"></circle><circle cx="8" cy="8" r="1.15" fill="currentColor"></circle><circle cx="8" cy="12.5" r="1.15" fill="currentColor"></circle></svg>',
    review: '<svg viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round"><path d="M9.5 2H4.5A1.5 1.5 0 0 0 3 3.5v9A1.5 1.5 0 0 0 4.5 14h7a1.5 1.5 0 0 0 1.5-1.5V5.5L9.5 2z"></path><path d="M9.5 2v3.5H13"></path><path d="M5.5 8.25h5M5.5 10.75h3.5"></path></svg>',
    files: '<svg viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round"><path d="M9 2H4.5A1.5 1.5 0 0 0 3 3.5v9A1.5 1.5 0 0 0 4.5 14h7a1.5 1.5 0 0 0 1.5-1.5V6L9 2z"></path><path d="M9 2v4h4"></path></svg>',
    terminal: '<svg viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="2.75" width="12" height="10.5" rx="2"></rect><path d="M5 6.5l2.2 1.75L5 10M8.6 10h2.4"></path></svg>',
    plugins: '<svg viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round"><path d="M6.4 2.5a1.5 1.5 0 0 1 3 0v.8h2.1a1 1 0 0 1 1 1v2.1h.8a1.5 1.5 0 0 1 0 3h-.8v2.1a1 1 0 0 1-1 1H4.5a1 1 0 0 1-1-1V9.4h-.8a1.5 1.5 0 0 1 0-3h.8V4.3a1 1 0 0 1 1-1h1.9v-.8z"></path></svg>',
    chevronRight: '<svg viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M6 4l4 4-4 4"></path></svg>',
    chevronLeft: '<svg viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M10 4L6 8l4 4"></path></svg>',
    artifact: '<svg viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"><path d="M9 2H4.5A1.5 1.5 0 0 0 3 3.5v9A1.5 1.5 0 0 0 4.5 14h7a1.5 1.5 0 0 0 1.5-1.5V6L9 2z"></path><path d="M9 2v4h4M5.5 8.5h5M5.5 11h3.5"></path></svg>',
    close: '<svg viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"><path d="M4.5 4.5l7 7M11.5 4.5l-7 7"></path></svg>',
    layers: '<svg viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round"><path d="M8 2.5L2.5 5.5 8 8.5l5.5-3L8 2.5z"></path><path d="M2.5 8.2L8 11.2l5.5-3M2.5 10.9L8 13.9l5.5-3"></path></svg>',
};

export function createThreadStickyInfo({ context, actions, el }) {
    let savedCollapsed = false;
    try {
        savedCollapsed = window.localStorage?.getItem(COLLAPSE_KEY) === '1';
    } catch (_) {
        savedCollapsed = false;
    }

    const state = {
        activePanel: '', // '' (summary card) | 'files' | 'terminal' | 'plugins' | 'subagents' | 'tasks' | 'artifacts'
        collapsed: savedCollapsed,
        narrowOpen: false,
        pluginFilter: '',
        terminals: [],
        terminalsLoadedFor: null,
        terminalsLoading: false,
        subagents: [],
        subagentsLoadedFor: null,
        subagentsLoading: false,
        spawningSubagent: false,
        showSpawnForm: false,
    };

    function esc(value) {
        return actions.escapeHtml(value == null ? '' : String(value));
    }

    function isNarrowViewport() {
        return typeof window !== 'undefined' && window.innerWidth < 1220;
    }

    function isExpanded() {
        if (isNarrowViewport()) return state.narrowOpen;
        return !state.collapsed;
    }

    function persistCollapsed(value) {
        state.collapsed = Boolean(value);
        try {
            window.localStorage?.setItem(COLLAPSE_KEY, state.collapsed ? '1' : '0');
        } catch (_) {}
    }

    function currentProject() {
        const pid = Number(context.currentChat?.project_id || context.selectedProjectId || 0);
        if (!pid) return null;
        return (context.projects || []).find((p) => Number(p.id) === pid) || null;
    }

    function changeStats() {
        const reviewFiles = Array.isArray(context.changeReview?.review_files)
            ? context.changeReview.review_files
            : [];
        if (reviewFiles.length) {
            let additions = 0;
            let deletions = 0;
            for (const f of reviewFiles) {
                additions += Number(f.additions || 0);
                deletions += Number(f.deletions || 0);
            }
            return { files: reviewFiles, additions, deletions };
        }
        const run = context.currentRun || context.currentChat?.development_execution || {};
        const changes =
            (Array.isArray(run?.changes?.files) && run.changes.files.length && !run.changes.undone && run.changes) ||
            (Array.isArray(run?.last_changes?.files) && run.last_changes.files.length && !run.last_changes.undone && run.last_changes) ||
            null;
        if (changes) {
            return {
                files: changes.files || [],
                additions: Number(changes.additions || 0),
                deletions: Number(changes.deletions || 0),
            };
        }
        return { files: [], additions: 0, deletions: 0 };
    }

    function threadTasks() {
        const chatId = Number(context.currentChat?.id || 0);
        const items = [];
        const exec = context.currentRun || context.currentChat?.development_execution;
        if (exec && exec.status && !['ready', 'idle'].includes(String(exec.status).toLowerCase())) {
            items.push({
                id: `exec-${chatId}`,
                title: exec.current_step || exec.activity || exec.summary || 'Thread execution',
                status: String(exec.status || 'idle').toLowerCase(),
                detail: exec.backend || exec.model_name || '',
            });
        }
        for (const cmd of context.controlState?.commands || []) {
            items.push({
                id: `cmd-${cmd.id || items.length}`,
                title: cmd.command || cmd.title || cmd.name || 'Command',
                status: String(cmd.status || 'running').toLowerCase(),
                detail: cmd.cwd || '',
            });
        }
        for (const run of context.runs || []) {
            if (chatId && run.chat_id && Number(run.chat_id) !== chatId) continue;
            items.push({
                id: `run-${run.id || items.length}`,
                title: run.workflow_name || run.title || `Run #${run.id}`,
                status: String(run.status || 'idle').toLowerCase(),
                detail: run.started_at || run.created_at || '',
            });
        }
        return items;
    }

    function threadSubagents() {
        if (Array.isArray(state.subagents) && state.subagents.length) return state.subagents;
        const fromChat = context.currentChat?.development_subagents;
        return Array.isArray(fromChat) ? fromChat : [];
    }

    function runningTerminalCount() {
        return state.terminals.filter((t) =>
            ['running', 'active', 'alive', 'open'].includes(String(t.status || '').toLowerCase())
        ).length;
    }

    async function loadTerminals(force = false) {
        const chatId = Number(context.currentChat?.id || 0);
        const projectId = Number(context.currentChat?.project_id || context.selectedProjectId || 0);
        const key = `${chatId}:${projectId}`;
        if (!force && state.terminalsLoadedFor === key) return;
        state.terminalsLoading = true;
        render();
        const found = [];
        try {
            const statusResp = await actions.api('/projects/terminal-status').catch(() => null);
            const entries = Array.isArray(statusResp?.terminals)
                ? statusResp.terminals
                : Array.isArray(statusResp?.projects)
                ? statusResp.projects
                : [];
            for (const entry of entries) {
                if (projectId && entry.project_id && Number(entry.project_id) !== projectId) continue;
                const running = Boolean(entry.running || entry.alive || entry.active || entry.status === 'running');
                if (!running && !entry.command && !entry.session_id) continue;
                found.push({
                    id: entry.session_id || entry.id || `proj-${entry.project_id || found.length}`,
                    name: entry.title || entry.name || entry.project_name || 'Project terminal',
                    command: entry.command || entry.cwd || '',
                    status: running ? 'running' : String(entry.status || 'idle'),
                });
            }
            if (chatId) {
                const threadTerm = await actions.api(`/threads/${chatId}/terminal/status`).catch(() => null);
                if (threadTerm && (threadTerm.running || threadTerm.active || threadTerm.session_id)) {
                    found.unshift({
                        id: threadTerm.session_id || `thread-${chatId}`,
                        name: threadTerm.title || 'Thread terminal',
                        command: threadTerm.command || threadTerm.cwd || '',
                        status: threadTerm.running || threadTerm.active ? 'running' : String(threadTerm.status || 'idle'),
                    });
                }
            }
            state.terminals = found;
            state.terminalsLoadedFor = key;
        } finally {
            state.terminalsLoading = false;
            render();
        }
    }

    async function loadSubagents(force = false) {
        const chatId = Number(context.currentChat?.id || 0);
        if (!chatId) return;
        if (!force && state.subagentsLoadedFor === chatId) return;
        state.subagentsLoading = true;
        render();
        try {
            const resp = await actions.api(`/workflows/studio/tasks/${chatId}/subagents`).catch(() => null);
            if (resp && Array.isArray(resp.subagents)) {
                state.subagents = resp.subagents;
            }
            state.subagentsLoadedFor = chatId;
        } finally {
            state.subagentsLoading = false;
            render();
        }
    }

    async function spawnSubagent(role, task, { complexity = 'auto', read_only = false } = {}) {
        const chatId = Number(context.currentChat?.id || 0);
        if (!chatId || !role.trim()) return;
        state.spawningSubagent = true;
        render();
        try {
            const resp = await actions.api(`/workflows/studio/tasks/${chatId}/subagents`, {
                method: 'POST',
                body: { role: role.trim(), task: task.trim(), complexity, read_only: Boolean(read_only) },
            });
            if (resp && Array.isArray(resp.subagents)) {
                state.subagents = resp.subagents;
            }
            state.showSpawnForm = false;
        } finally {
            state.spawningSubagent = false;
            render();
        }
    }

    async function stopSubagent(subagentId) {
        const chatId = Number(context.currentChat?.id || 0);
        if (!chatId || !subagentId) return;
        const resp = await actions.api(
            `/workflows/studio/tasks/${chatId}/subagents/${encodeURIComponent(subagentId)}`,
            { method: 'PATCH', body: { status: 'stopped' } }
        ).catch(() => null);
        if (resp && Array.isArray(resp.subagents)) {
            state.subagents = resp.subagents;
            render();
        }
    }

    async function removeSubagent(subagentId) {
        const chatId = Number(context.currentChat?.id || 0);
        if (!chatId || !subagentId) return;
        const resp = await actions.api(
            `/workflows/studio/tasks/${chatId}/subagents/${encodeURIComponent(subagentId)}`,
            { method: 'DELETE' }
        ).catch(() => null);
        if (resp && Array.isArray(resp.subagents)) {
            state.subagents = resp.subagents;
            render();
        }
    }

    function renderFilesDetail() {
        const { files } = changeStats();
        const project = currentProject();
        const projectMeta = project
            ? `<div class="overview-meta-block"><span>Project</span><strong>${esc(project.name)}</strong>${project.folder_location ? `<code>${esc(project.folder_location)}</code>` : ''}</div>`
            : '';
        if (!files.length) {
            return `${projectMeta}<div class="overview-empty">No modified files recorded for this thread yet.</div>`;
        }
        return `${projectMeta}<div class="overview-detail-list">${files
            .slice(0, 30)
            .map((file) => {
                const path = file.path || file.file_path || 'Changed file';
                const add = Number(file.additions || 0);
                const del = Number(file.deletions || 0);
                return `<button type="button" class="overview-detail-row clickable" data-overview-open-file="${esc(path)}">
                    <span class="overview-row-text"><strong>${esc(path.split('/').pop() || path)}</strong><code>${esc(path)}</code></span>
                    <span class="overview-diff-counts"><em class="diff-add">+${add}</em><em class="diff-del">-${del}</em></span>
                </button>`;
            })
            .join('')}</div>`;
    }

    function renderTerminalDetail() {
        const openBtn = `<div class="overview-sub-toolbar">
            <span>${state.terminals.length ? `${runningTerminalCount()} running` : 'Project terminals'}</span>
            <div class="overview-sub-actions">
                <button type="button" class="overview-link-btn" data-overview-open-drawer title="Open bottom terminal drawer (Ctrl+\`)">Tray</button>
                <button type="button" class="overview-link-btn" data-overview-refresh-terminals>Refresh</button>
                <button type="button" class="overview-link-btn" data-overview-open-terminals>Full view</button>
            </div>
        </div>`;
        if (state.terminalsLoading) return `${openBtn}<div class="overview-empty">Checking terminals...</div>`;
        if (!state.terminals.length) {
            return `${openBtn}<div class="overview-empty">No active terminals for this thread.</div>`;
        }
        return `${openBtn}<div class="overview-detail-list">${state.terminals
            .map(
                (term) => `<div class="overview-detail-row">
                    <span class="sticky-dot status-${esc(String(term.status || 'idle').toLowerCase())}"></span>
                    <span class="overview-row-text"><strong>${esc(term.name)}</strong>${term.command ? `<code>${esc(term.command)}</code>` : ''}</span>
                    <span class="overview-row-meta">${esc(term.status)}</span>
                </div>`
            )
            .join('')}</div>`;
    }

    function renderPluginsDetail() {
        const skills = context.skills || [];
        const q = state.pluginFilter.trim().toLowerCase();
        const filtered = q
            ? skills.filter((s) => `${s.name || ''} ${s.id || ''} ${s.description || ''}`.toLowerCase().includes(q))
            : skills;
        const searchHtml = `<div class="overview-search-wrap"><input type="search" class="overview-search-input" data-overview-plugin-search value="${esc(state.pluginFilter)}" placeholder="Filter plugins (${skills.length})..." aria-label="Filter plugins" /></div>`;
        if (!filtered.length) {
            return `${searchHtml}<div class="overview-empty">${skills.length ? 'No matching plugins.' : 'No plugins or skills loaded.'}</div>`;
        }
        return `${searchHtml}<div class="overview-plugin-list">${filtered
            .slice(0, 50)
            .map(
                (s) => `<div class="overview-plugin-item" title="${esc(s.description || '')}"><strong>${esc(s.name || s.id || 'Skill')}</strong>${s.description ? `<span>${esc(s.description)}</span>` : ''}</div>`
            )
            .join('')}${filtered.length > 50 ? `<div class="overview-more-note">+${filtered.length - 50} more</div>` : ''}</div>`;
    }

    function renderSubagentsDetail() {
        if (state.subagentsLoading) return '<div class="overview-empty">Loading subagents...</div>';
        const subs = threadSubagents();
        const toolbar = `<div class="overview-sub-toolbar">
            <span>${subs.length} ${subs.length === 1 ? 'subagent' : 'subagents'}</span>
            <div class="overview-sub-actions">
                <button type="button" class="overview-link-btn" data-overview-toggle-spawn>${state.showSpawnForm ? 'Cancel' : '+ Spawn'}</button>
                <button type="button" class="overview-link-btn" data-overview-refresh-subagents>Refresh</button>
            </div>
        </div>`;
        const form = state.showSpawnForm
            ? `<form class="overview-spawn-form" data-overview-spawn-form>
                <input type="text" name="role" placeholder="Role (e.g. Codebase Researcher)" required maxlength="120" />
                <input type="text" name="task" placeholder="Task description" maxlength="500" />
                <div class="overview-spawn-controls">
                    <select name="complexity" aria-label="Complexity tier">
                        <option value="auto">Tier: Auto</option>
                        <option value="low">Tier: Low</option>
                        <option value="medium">Tier: Medium</option>
                        <option value="high">Tier: High</option>
                    </select>
                    <label class="overview-spawn-ro"><input type="checkbox" name="read_only" /><span>Read-only</span></label>
                </div>
                <button type="submit" class="overview-submit-btn" ${state.spawningSubagent ? 'disabled' : ''}>${state.spawningSubagent ? 'Spawning...' : 'Spawn'}</button>
            </form>`
            : '';
        if (!subs.length) return `${toolbar}${form}<div class="overview-empty">No subagents spawned for this thread.</div>`;
        return `${toolbar}${form}<div class="overview-detail-list">${subs
            .map((sub) => {
                const st = String(sub.status || 'idle').toLowerCase();
                const isRunning = ['running', 'queued', 'waiting'].includes(st);
                const metaParts = [
                    sub.complexity ? String(sub.complexity).toUpperCase() : '',
                    sub.model_name || '',
                    sub.workspace_mode === 'worktree' ? 'worktree' : '',
                    sub.read_only ? 'read-only' : '',
                ].filter(Boolean);
                const summaryText = sub.error ? String(sub.error) : String(sub.summary || '');
                return `<div class="overview-detail-row">
                    <span class="sticky-dot status-${esc(st)}"></span>
                    <span class="overview-row-text"><strong>${esc(sub.role || sub.name || 'Subagent')}</strong>${metaParts.length ? `<code class="overview-sub-meta">${esc(metaParts.join(' · '))}</code>` : ''}${sub.task ? `<span>${esc(sub.task)}</span>` : ''}${summaryText ? `<span class="overview-sub-summary">${esc(summaryText.slice(0, 180))}</span>` : ''}</span>
                    <span class="overview-row-actions">
                        ${isRunning ? `<button type="button" class="overview-link-btn" data-overview-stop-subagent="${esc(sub.id)}">Stop</button>` : ''}
                        <button type="button" class="overview-link-btn danger" data-overview-remove-subagent="${esc(sub.id)}" title="Remove">×</button>
                    </span>
                </div>`;
            })
            .join('')}</div>`;
    }

    function renderTasksDetail() {
        const tasks = threadTasks();
        if (!tasks.length) return '<div class="overview-empty">No background tasks running.</div>';
        return `<div class="overview-detail-list">${tasks
            .map(
                (task) => `<div class="overview-detail-row">
                    <span class="sticky-dot status-${esc(task.status)}"></span>
                    <span class="overview-row-text"><strong>${esc(task.title)}</strong>${task.detail ? `<span>${esc(task.detail)}</span>` : ''}</span>
                    <span class="overview-row-meta">${esc(task.status)}</span>
                </div>`
            )
            .join('')}</div>`;
    }

    function renderArtifactsDetail() {
        const artifacts = context.artifacts || [];
        if (!artifacts.length) return '<div class="overview-empty">No artifacts created in this thread yet.</div>';
        return `<div class="overview-detail-list">${artifacts
            .map(
                (art, idx) => `<button type="button" class="overview-detail-row clickable" data-overview-artifact="${idx}">
                    <span class="overview-item-icon">${ICONS.artifact}</span>
                    <span class="overview-row-text"><strong>${esc(art.title || art.name || `Artifact ${idx + 1}`)}</strong>${art.path ? `<code>${esc(art.path)}</code>` : ''}</span>
                </button>`
            )
            .join('')}</div>`;
    }

    function renderDetailView() {
        const titles = {
            files: 'Files',
            terminal: 'Terminal',
            plugins: 'Plugins',
            subagents: 'Subagents',
            tasks: 'Background Tasks',
            artifacts: 'Artifacts',
        };
        const title = titles[state.activePanel] || 'Overview';
        let body = '';
        if (state.activePanel === 'files') body = renderFilesDetail();
        else if (state.activePanel === 'terminal') body = renderTerminalDetail();
        else if (state.activePanel === 'plugins') body = renderPluginsDetail();
        else if (state.activePanel === 'subagents') body = renderSubagentsDetail();
        else if (state.activePanel === 'tasks') body = renderTasksDetail();
        else if (state.activePanel === 'artifacts') body = renderArtifactsDetail();

        return `<div class="overview-card overview-card-detail" role="region" aria-label="${esc(title)}">
            <div class="overview-card-header">
                <button type="button" class="overview-back-btn" data-overview-back aria-label="Back to Overview">${ICONS.chevronLeft}<span>${esc(title)}</span></button>
                <button type="button" class="overview-icon-btn" data-overview-collapse aria-label="Collapse overview" title="Collapse overview">${ICONS.close}</button>
            </div>
            <div class="overview-detail-body">${body}</div>
        </div>`;
    }

    function renderSummaryCard() {
        const stats = changeStats();
        const hasDiff = stats.files.length > 0 || stats.additions > 0 || stats.deletions > 0;
        const diffHtml = hasDiff
            ? `<span class="overview-diff-counts"><em class="diff-add">+${stats.additions}</em><em class="diff-del">-${stats.deletions}</em></span>`
            : '';
        const runningTerms = runningTerminalCount();
        const subCount = threadSubagents().length;
        const taskCount = threadTasks().length;
        const artifacts = context.artifacts || [];

        const artifactRows = artifacts.length
            ? `<div class="overview-artifact-preview">${artifacts
                  .slice(0, 4)
                  .map(
                      (art, idx) => `<button type="button" class="overview-artifact-item" data-overview-artifact="${idx}" title="${esc(art.title || art.name || `Artifact ${idx + 1}`)}">
                          <span class="overview-item-icon">${ICONS.artifact}</span>
                          <span class="overview-artifact-name">${esc(art.title || art.name || `Artifact ${idx + 1}`)}</span>
                      </button>`
                  )
                  .join('')}</div>`
            : '';

        const activeRun = context.currentRun || context.currentChat?.run || null;
        const rawSteps = Array.isArray(context.currentSteps) && context.currentSteps.length
            ? context.currentSteps
            : (Array.isArray(activeRun?.steps) ? activeRun.steps : []);
        const chunkSteps = rawSteps.map((s) => ({
            title: String(s.title || s.name || s.label || 'Step'),
            status: String(s.status || 'pending'),
        }));
        const stepsSectionHtml = chunkSteps.length
            ? `<div class="overview-divider"></div>
            <div class="overview-section-block" aria-label="Execution steps">
                <div class="overview-section-row">
                    <span class="overview-section-label">Steps</span>
                    <span class="overview-count-pill">${chunkSteps.filter((s) => s.status === 'done' || s.status === 'completed').length}/${chunkSteps.length}</span>
                </div>
                <div class="overview-steps-list">${chunkSteps.slice(0, 8).map((s) => {
                    const mark = (s.status === 'done' || s.status === 'completed') ? '✓' : (s.status === 'in_progress' || s.status === 'running') ? '●' : '○';
                    return `<div class="overview-step-item status-${esc(s.status)}"><span class="overview-step-mark" aria-hidden="true">${mark}</span><span class="overview-step-title">${esc(s.title)}</span></div>`;
                }).join('')}</div>
            </div>`
            : '';

        const detectedUrls = [
            ...(actions.getDetectedUrls?.() || []),
            ...((activeRun?.runtime_snapshot?.urls || []).filter((u) => /^https?:\/\//i.test(String(u || '')))),
        ].filter((u, idx, arr) => arr.indexOf(u) === idx);
        const portsSectionHtml = detectedUrls.length
            ? `<div class="overview-divider"></div>
            <div class="overview-section-block" aria-label="Running servers">
                <div class="overview-section-row">
                    <span class="overview-section-label">Live servers</span>
                    <span class="overview-count-pill">${detectedUrls.length}</span>
                </div>
                <div class="overview-ports-list">${detectedUrls.slice(0, 4).map((url) => {
                    const label = String(url).replace(/^https?:\/\//i, '');
                    return `<a class="overview-port-pill" href="${esc(url)}" target="_blank" rel="noopener"><span class="sticky-dot status-running"></span><code>${esc(label)}</code></a>`;
                }).join('')}</div>
            </div>`
            : '';

        return `<div class="overview-card" role="region" aria-label="Thread overview">
            <div class="overview-card-header">
                <span class="overview-card-title">Overview</span>
                <button type="button" class="overview-icon-btn" data-overview-collapse aria-label="Collapse overview" title="Collapse overview">${ICONS.dots}</button>
            </div>
            <div class="overview-actions-group">
                <button type="button" class="overview-action-row" data-overview-action="review">
                    <span class="overview-item-icon">${ICONS.review}</span>
                    <span class="overview-item-label">Review</span>
                    ${diffHtml}
                </button>
                <button type="button" class="overview-action-row" data-overview-action="files">
                    <span class="overview-item-icon">${ICONS.files}</span>
                    <span class="overview-item-label">Files</span>
                    ${stats.files.length ? `<span class="overview-inline-muted">${stats.files.length}</span>` : ''}
                </button>
                <button type="button" class="overview-action-row" data-overview-action="terminal">
                    <span class="overview-item-icon">${ICONS.terminal}</span>
                    <span class="overview-item-label">Terminal</span>
                    ${runningTerms > 0 ? '<span class="sticky-dot status-running" title="Terminal running"></span>' : ''}
                </button>
                <button type="button" class="overview-action-row" data-overview-action="plugins">
                    <span class="overview-item-icon">${ICONS.plugins}</span>
                    <span class="overview-item-label">Plugins</span>
                    <span class="overview-chevron">${ICONS.chevronRight}</span>
                </button>
            </div>
            <div class="overview-divider"></div>
            <button type="button" class="overview-section-row" data-overview-action="subagents">
                <span class="overview-section-label">Subagents</span>
                <span class="overview-count-pill">${subCount}</span>
            </button>
            <div class="overview-divider"></div>
            <button type="button" class="overview-section-row" data-overview-action="tasks">
                <span class="overview-section-label">Background Tasks</span>
                <span class="overview-count-pill">${taskCount}</span>
            </button>
            <div class="overview-divider"></div>
            <div class="overview-section-block">
                <button type="button" class="overview-section-row" data-overview-action="artifacts">
                    <span class="overview-section-label">Artifacts</span>
                    <span class="overview-count-pill">${artifacts.length}</span>
                </button>
                ${artifactRows}
            </div>
            ${portsSectionHtml}
            ${stepsSectionHtml}
        </div>`;
    }

    function renderCollapsedToggle() {
        const stats = changeStats();
        const hasDiff = stats.additions > 0 || stats.deletions > 0;
        return `<button type="button" class="overview-collapsed-chip" data-overview-expand aria-expanded="false" aria-label="Open thread overview">
            <span class="overview-item-icon">${ICONS.layers}</span>
            <span>Overview</span>
            ${hasDiff ? `<span class="overview-diff-counts"><em class="diff-add">+${stats.additions}</em><em class="diff-del">-${stats.deletions}</em></span>` : ''}
        </button>`;
    }

    function syncConversationClearance(visible, expanded) {
        const container = el('thread-sticky-info')?.closest('.thread-conversation');
        if (!container) return;
        const dockRight = visible && expanded && !isNarrowViewport();
        container.classList.toggle('overview-docked', dockRight);
    }

    function render() {
        const host = el('thread-sticky-info');
        if (!host) return;
        const visible = context.workspaceMode === 'chat' && Boolean(context.currentChat?.id);
        host.classList.toggle('hidden', !visible);
        if (!visible) {
            syncConversationClearance(false, false);
            return;
        }

        const expanded = isExpanded();
        host.classList.toggle('is-collapsed', !expanded);
        host.classList.toggle('is-narrow-open', expanded && isNarrowViewport());
        syncConversationClearance(true, expanded);

        host.innerHTML = !expanded
            ? renderCollapsedToggle()
            : state.activePanel
            ? renderDetailView()
            : renderSummaryCard();

        host.querySelector('[data-overview-expand]')?.addEventListener('click', () => {
            if (isNarrowViewport()) state.narrowOpen = true;
            else persistCollapsed(false);
            render();
        });

        host.querySelector('[data-overview-collapse]')?.addEventListener('click', () => {
            state.activePanel = '';
            if (isNarrowViewport()) state.narrowOpen = false;
            else persistCollapsed(true);
            render();
        });

        host.querySelector('[data-overview-back]')?.addEventListener('click', () => {
            state.activePanel = '';
            render();
        });

        host.querySelectorAll('[data-overview-action]').forEach((btn) => {
            btn.addEventListener('click', () => {
                const action = btn.dataset.overviewAction;
                if (action === 'review') {
                    actions.openDiffDrawer?.('');
                    return;
                }
                state.activePanel = action;
                render();
                if (action === 'terminal') loadTerminals(true);
                if (action === 'subagents') loadSubagents(true);
            });
        });

        host.querySelectorAll('[data-overview-open-file]').forEach((btn) => {
            btn.addEventListener('click', () => {
                actions.openDiffDrawer?.(btn.dataset.overviewOpenFile || '');
            });
        });

        host.querySelector('[data-overview-refresh-terminals]')?.addEventListener('click', () => loadTerminals(true));
        host.querySelector('[data-overview-open-drawer]')?.addEventListener('click', () => {
            actions.openTerminalDrawer?.();
        });
        host.querySelector('[data-overview-open-terminals]')?.addEventListener('click', () => {
            actions.openTerminals?.();
        });

        const searchInput = host.querySelector('[data-overview-plugin-search]');
        if (searchInput) {
            searchInput.addEventListener('input', (event) => {
                const pos = event.target.selectionStart;
                state.pluginFilter = event.target.value;
                render();
                const nextInput = host.querySelector('[data-overview-plugin-search]');
                if (nextInput) {
                    nextInput.focus();
                    try {
                        nextInput.setSelectionRange(pos, pos);
                    } catch (_) {}
                }
            });
        }

        host.querySelector('[data-overview-refresh-subagents]')?.addEventListener('click', () => loadSubagents(true));
        host.querySelector('[data-overview-toggle-spawn]')?.addEventListener('click', () => {
            state.showSpawnForm = !state.showSpawnForm;
            render();
        });
        host.querySelector('[data-overview-spawn-form]')?.addEventListener('submit', (event) => {
            event.preventDefault();
            const fd = new FormData(event.currentTarget);
            spawnSubagent(String(fd.get('role') || ''), String(fd.get('task') || ''), {
                complexity: String(fd.get('complexity') || 'auto'),
                read_only: fd.get('read_only') !== null,
            });
        });
        host.querySelectorAll('[data-overview-stop-subagent]').forEach((btn) => {
            btn.addEventListener('click', () => stopSubagent(btn.dataset.overviewStopSubagent));
        });
        host.querySelectorAll('[data-overview-remove-subagent]').forEach((btn) => {
            btn.addEventListener('click', () => removeSubagent(btn.dataset.overviewRemoveSubagent));
        });
        host.querySelectorAll('[data-overview-artifact]').forEach((btn) => {
            btn.addEventListener('click', () => {
                actions.openArtifact?.(Number(btn.dataset.overviewArtifact));
            });
        });
    }

    function resetForThread() {
        state.activePanel = '';
        state.pluginFilter = '';
        state.narrowOpen = false;
        state.terminals = [];
        state.terminalsLoadedFor = null;
        state.subagents = [];
        state.subagentsLoadedFor = null;
        render();
    }

    if (typeof window !== 'undefined') {
        let resizeTimer = 0;
        window.addEventListener('resize', () => {
            clearTimeout(resizeTimer);
            resizeTimer = window.setTimeout(() => render(), 120);
        });
    }

    function syncSubagent(kind, subagent) {
        if (!subagent || !subagent.id) return;
        const list = [...threadSubagents()];
        if (kind === 'deleted') {
            state.subagents = list.filter((item) => String(item.id) !== String(subagent.id));
        } else {
            const idx = list.findIndex((item) => String(item.id) === String(subagent.id));
            if (idx >= 0) list[idx] = { ...list[idx], ...subagent };
            else list.unshift(subagent);
            state.subagents = list;
        }
        if (context.currentChat) context.currentChat.development_subagents = state.subagents;
        render();
    }

    return {
        render,
        resetForThread,
        loadTerminals,
        loadSubagents,
        syncSubagent,
    };
}
