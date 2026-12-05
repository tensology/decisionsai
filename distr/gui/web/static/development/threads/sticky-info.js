// Sticky top info bar for the thread view: Overview, Terminals, Artifacts,
// Subagents, Background Tasks, and Plugins with an expandable panel below.

export function createThreadStickyInfo({ context, actions, el }) {
    const state = {
        activeTab: '', // '' (collapsed) | 'overview' | 'terminals' | 'artifacts' | 'subagents' | 'tasks' | 'plugins'
        terminals: [],
        terminalsLoadedFor: null,
        terminalsLoading: false,
        subagents: [],
        subagentsLoadedFor: null,
        subagentsLoading: false,
        spawningSubagent: false,
        showSpawnForm: false,
        steps: [],
        stepsLoadedFor: null,
        stepsLoading: false,
    };

    const TABS = [
        { id: 'steps', label: 'Steps' },
        { id: 'overview', label: 'Overview' },
        { id: 'terminals', label: 'Terminals' },
        { id: 'artifacts', label: 'Artifacts' },
        { id: 'subagents', label: 'Subagents' },
        { id: 'tasks', label: 'Background Tasks' },
        { id: 'plugins', label: 'Plugins' },
    ];

    function esc(value) {
        return actions.escapeHtml(value == null ? '' : String(value));
    }

    function currentProject() {
        const pid = Number(context.currentChat?.project_id || context.selectedProjectId || 0);
        if (!pid) return null;
        return (context.projects || []).find((p) => Number(p.id) === pid) || null;
    }

    function threadTasks() {
        const chatId = Number(context.currentChat?.id || 0);
        const items = [];
        const exec = context.currentChat?.development_execution;
        if (exec && exec.status) {
            items.push({
                id: `exec-${chatId}`,
                title: exec.current_step || exec.summary || 'Thread execution',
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

    function tabCount(id) {
        if (id === 'steps') return state.steps.length;
        if (id === 'terminals') return state.terminals.length;
        if (id === 'artifacts') return (context.artifacts || []).length;
        if (id === 'subagents') return threadSubagents().length;
        if (id === 'tasks') return threadTasks().length;
        if (id === 'plugins') return (context.skills || []).length;
        return 0;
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

    function renderOverviewPanel() {
        const chat = context.currentChat;
        const project = currentProject();
        const exec = chat?.development_execution || {};
        const status = String(exec.status || 'idle');
        const model = chat?.model_name || exec.model_name || 'Auto';
        const changedFiles = context.changeReview?.review_files?.length || 0;
        return `<div class="sticky-panel-grid">
            <div class="sticky-kv"><span>Status</span><strong class="sticky-status-badge status-${esc(status.toLowerCase())}">${esc(status)}</strong></div>
            <div class="sticky-kv"><span>Project</span><strong>${esc(project?.name || 'No project')}</strong></div>
            <div class="sticky-kv"><span>Model</span><strong>${esc(model)}</strong></div>
            <div class="sticky-kv"><span>Changed files</span><strong>${changedFiles > 0 ? `<button type="button" class="sticky-inline-link" data-sticky-open-diff>${changedFiles} ${changedFiles === 1 ? 'file' : 'files'} (View diff)</button>` : 'None'}</strong></div>
        </div>`;
    }

    function renderTerminalsPanel() {
        if (state.terminalsLoading) return '<div class="sticky-panel-empty">Checking running terminals...</div>';
        if (!state.terminals.length) {
            return '<div class="sticky-panel-empty">No running terminals for this thread or project. <button type="button" class="sticky-inline-link" data-sticky-refresh-terminals>Refresh</button></div>';
        }
        return `<div class="sticky-panel-list">${state.terminals
            .map(
                (term) => `<div class="sticky-panel-row">
                    <span class="sticky-dot status-${esc(String(term.status || 'idle').toLowerCase())}"></span>
                    <div class="sticky-row-main"><strong>${esc(term.name)}</strong>${term.command ? `<code>${esc(term.command)}</code>` : ''}</div>
                    <span class="sticky-row-meta">${esc(term.status)}</span>
                </div>`
            )
            .join('')}</div>`;
    }

    function renderArtifactsPanel() {
        const artifacts = context.artifacts || [];
        if (!artifacts.length) return '<div class="sticky-panel-empty">No artifacts created in this thread yet.</div>';
        return `<div class="sticky-panel-list">${artifacts
            .map(
                (art, idx) => `<button type="button" class="sticky-panel-row sticky-panel-row-btn" data-sticky-artifact="${idx}">
                    <div class="sticky-row-main"><strong>${esc(art.title || art.name || `Artifact ${idx + 1}`)}</strong>${art.path ? `<code>${esc(art.path)}</code>` : ''}</div>
                    <span class="sticky-row-meta">${esc(art.kind || art.type || 'artifact')}</span>
                </button>`
            )
            .join('')}</div>`;
    }

    async function spawnSubagent(role, task) {
        const chatId = Number(context.currentChat?.id || 0);
        if (!chatId || !role.trim()) return;
        state.spawningSubagent = true;
        render();
        try {
            const resp = await actions.api(`/workflows/studio/tasks/${chatId}/subagents`, {
                method: 'POST',
                body: JSON.stringify({ role: role.trim(), task: task.trim() }),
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
            { method: 'PATCH', body: JSON.stringify({ status: 'stopped' }) }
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

    function renderSubagentsPanel() {
        if (state.subagentsLoading) return '<div class="sticky-panel-empty">Loading subagents...</div>';
        const subs = threadSubagents();
        const activeCount = subs.filter((s) => ['running', 'queued', 'waiting'].includes(String(s.status || '').toLowerCase())).length;
        const header = `<div class="sticky-panel-toolbar">
            <span>${subs.length} ${subs.length === 1 ? 'subagent' : 'subagents'}${activeCount ? ` (${activeCount} active)` : ''}</span>
            <div class="sticky-toolbar-actions">
                <button type="button" class="sticky-mini-btn" data-sticky-toggle-spawn>${state.showSpawnForm ? 'Cancel' : '+ Spawn subagent'}</button>
                <button type="button" class="sticky-mini-btn" data-sticky-refresh-subagents>Refresh</button>
            </div>
        </div>`;
        const formHtml = state.showSpawnForm
            ? `<form class="sticky-spawn-form" data-sticky-spawn-form>
                <input type="text" name="role" placeholder="Role (e.g. Codebase Researcher, UI Tester)" required maxlength="120" />
                <input type="text" name="task" placeholder="Task description for this subagent" maxlength="500" />
                <button type="submit" class="sticky-spawn-submit" ${state.spawningSubagent ? 'disabled' : ''}>${state.spawningSubagent ? 'Spawning...' : 'Spawn'}</button>
            </form>`
            : '';
        if (!subs.length) {
            return `${header}${formHtml}<div class="sticky-panel-empty">No subagents spawned for this thread yet.</div>`;
        }
        return `${header}${formHtml}<div class="sticky-panel-list">${subs
            .map((sub) => {
                const st = String(sub.status || 'idle').toLowerCase();
                const isRunning = ['running', 'queued', 'waiting'].includes(st);
                return `<div class="sticky-panel-row">
                    <span class="sticky-dot status-${esc(st)}"></span>
                    <div class="sticky-row-main"><strong>${esc(sub.role || sub.name || 'Subagent')}</strong>${sub.task ? `<span>${esc(sub.task)}</span>` : ''}</div>
                    <span class="sticky-row-meta">${esc(st)}</span>
                    <div class="sticky-row-actions">
                        ${isRunning ? `<button type="button" class="sticky-mini-btn" data-sticky-stop-subagent="${esc(sub.id)}">Stop</button>` : ''}
                        <button type="button" class="sticky-mini-btn danger" data-sticky-remove-subagent="${esc(sub.id)}" title="Remove subagent">×</button>
                    </div>
                </div>`;
            })
            .join('')}</div>`;
    }

    function renderTasksPanel() {
        const tasks = threadTasks();
        if (!tasks.length) return '<div class="sticky-panel-empty">No background tasks running for this thread.</div>';
        return `<div class="sticky-panel-list">${tasks
            .map(
                (task) => `<div class="sticky-panel-row">
                    <span class="sticky-dot status-${esc(task.status)}"></span>
                    <div class="sticky-row-main"><strong>${esc(task.title)}</strong>${task.detail ? `<span>${esc(task.detail)}</span>` : ''}</div>
                    <span class="sticky-row-meta">${esc(task.status)}</span>
                </div>`
            )
            .join('')}</div>`;
    }

    function renderPluginsPanel() {
        const skills = context.skills || [];
        if (!skills.length) return '<div class="sticky-panel-empty">No plugins or skills loaded.</div>';
        return `<div class="sticky-panel-chips">${skills
            .slice(0, 40)
            .map((s) => `<span class="sticky-chip" title="${esc(s.description || '')}">${esc(s.name || s.id || 'Skill')}</span>`)
            .join('')}${skills.length > 40 ? `<span class="sticky-chip muted">+${skills.length - 40} more</span>` : ''}</div>`;
    }

    async function loadSteps(force = false) {
        const chatId = Number(context.currentChat?.id || 0);
        if (!chatId) return;
        if (!force && state.stepsLoadedFor === chatId) return;
        state.stepsLoading = true;
        render();
        try {
            const resp = await actions.api(`/workflows/studio/tasks/${chatId}/steps`).catch(() => null);
            if (resp && Array.isArray(resp.steps)) state.steps = resp.steps;
            state.stepsLoadedFor = chatId;
        } finally {
            state.stepsLoading = false;
            render();
        }
    }

    async function saveSteps(nextSteps) {
        const chatId = Number(context.currentChat?.id || 0);
        if (!chatId) return;
        const resp = await actions.api(`/workflows/studio/tasks/${chatId}/steps`, {
            method: 'PUT',
            body: JSON.stringify({ steps: nextSteps }),
        }).catch(() => null);
        if (resp && Array.isArray(resp.steps)) {
            state.steps = resp.steps;
            render();
        }
    }

    function renderStepsPanel() {
        if (state.stepsLoading) return '<div class="sticky-panel-empty">Loading steps...</div>';
        const doneCount = state.steps.filter((s) => s.status === 'done').length;
        const header = `<div class="sticky-panel-toolbar"><span>${doneCount}/${state.steps.length} done</span><button type="button" class="sticky-mini-btn" data-sticky-refresh-steps>Refresh</button></div>`;
        const rows = state.steps.length
            ? `<div class="sticky-panel-list">${state.steps
                  .map((step, idx) => {
                      const glyph = step.status === 'done' ? '✓' : step.status === 'in_progress' ? '◐' : step.status === 'failed' ? '×' : '○';
                      return `<div class="sticky-panel-row">
                          <button type="button" class="sticky-mini-btn" data-sticky-toggle-step="${idx}" title="Cycle step status">${glyph}</button>
                          <div class="sticky-row-main"><strong>${esc(step.title)}</strong></div>
                          <span class="sticky-row-meta">${esc(step.status.replace('_', ' '))}</span>
                      </div>`;
                  })
                  .join('')}</div>`
            : '<div class="sticky-panel-empty">No task steps chunked for this thread yet.</div>';
        const form = `<form class="sticky-spawn-form" data-sticky-add-step-form style="margin-top:8px"><input type="text" name="title" placeholder="Add step..." required maxlength="200" /><button type="submit" class="sticky-spawn-submit">Add</button></form>`;
        return `${header}${rows}${form}`;
    }

    function renderPanelContent() {
        if (state.activeTab === 'steps') return renderStepsPanel();
        if (state.activeTab === 'overview') return renderOverviewPanel();
        if (state.activeTab === 'terminals') return renderTerminalsPanel();
        if (state.activeTab === 'artifacts') return renderArtifactsPanel();
        if (state.activeTab === 'subagents') return renderSubagentsPanel();
        if (state.activeTab === 'tasks') return renderTasksPanel();
        if (state.activeTab === 'plugins') return renderPluginsPanel();
        return '';
    }

    function render() {
        const host = el('thread-sticky-info');
        if (!host) return;
        const visible = context.workspaceMode === 'chat' && Boolean(context.currentChat?.id);
        host.classList.toggle('hidden', !visible);
        if (!visible) return;

        const runningTerms = runningTerminalCount();
        const pillsHtml = TABS.map((tab) => {
            const active = state.activeTab === tab.id;
            const count = tabCount(tab.id);
            const badge =
                tab.id === 'terminals' && runningTerms > 0
                    ? `<small class="sticky-pill-count active">${runningTerms}</small>`
                    : count > 0
                    ? `<small class="sticky-pill-count">${count}</small>`
                    : '';
            return `<button type="button" class="sticky-pill${active ? ' active' : ''}" data-sticky-tab="${tab.id}" aria-expanded="${String(active)}"><span>${tab.label}</span>${badge}</button>`;
        }).join('');

        const panelHtml = state.activeTab
            ? `<div class="thread-sticky-panel" role="region" aria-label="${esc(state.activeTab)} details">${renderPanelContent()}</div>`
            : '';

        host.innerHTML = `<div class="thread-sticky-bar" role="toolbar" aria-label="Thread runtime info">${pillsHtml}</div>${panelHtml}`;

        host.querySelectorAll('[data-sticky-tab]').forEach((btn) => {
            btn.addEventListener('click', () => {
                const next = btn.dataset.stickyTab;
                state.activeTab = state.activeTab === next ? '' : next;
                render();
                if (state.activeTab === 'steps') loadSteps(true);
                if (state.activeTab === 'terminals') loadTerminals(true);
                if (state.activeTab === 'subagents') loadSubagents(true);
            });
        });

        host.querySelector('[data-sticky-open-diff]')?.addEventListener('click', () => {
            actions.openDiffDrawer?.('');
        });
        host.querySelector('[data-sticky-refresh-steps]')?.addEventListener('click', () => loadSteps(true));
        host.querySelector('[data-sticky-add-step-form]')?.addEventListener('submit', (event) => {
            event.preventDefault();
            const fd = new FormData(event.currentTarget);
            const title = String(fd.get('title') || '').trim();
            if (!title) return;
            saveSteps([...state.steps, { title, status: 'pending' }]);
        });
        host.querySelectorAll('[data-sticky-toggle-step]').forEach((btn) => {
            btn.addEventListener('click', () => {
                const idx = Number(btn.dataset.stickyToggleStep);
                const order = ['pending', 'in_progress', 'done'];
                const next = state.steps.map((s, i) =>
                    i === idx ? { ...s, status: order[(order.indexOf(s.status) + 1) % order.length] } : s
                );
                saveSteps(next);
            });
        });
        host.querySelector('[data-sticky-refresh-terminals]')?.addEventListener('click', () => loadTerminals(true));
        host.querySelector('[data-sticky-refresh-subagents]')?.addEventListener('click', () => loadSubagents(true));
        host.querySelector('[data-sticky-toggle-spawn]')?.addEventListener('click', () => {
            state.showSpawnForm = !state.showSpawnForm;
            render();
        });
        host.querySelector('[data-sticky-spawn-form]')?.addEventListener('submit', (event) => {
            event.preventDefault();
            const fd = new FormData(event.currentTarget);
            spawnSubagent(String(fd.get('role') || ''), String(fd.get('task') || ''));
        });
        host.querySelectorAll('[data-sticky-stop-subagent]').forEach((btn) => {
            btn.addEventListener('click', () => stopSubagent(btn.dataset.stickyStopSubagent));
        });
        host.querySelectorAll('[data-sticky-remove-subagent]').forEach((btn) => {
            btn.addEventListener('click', () => removeSubagent(btn.dataset.stickyRemoveSubagent));
        });
        host.querySelectorAll('[data-sticky-artifact]').forEach((btn) => {
            btn.addEventListener('click', () => {
                actions.openArtifact?.(Number(btn.dataset.stickyArtifact));
            });
        });
    }

    function resetForThread() {
        state.activeTab = '';
        state.terminals = [];
        state.terminalsLoadedFor = null;
        state.subagents = [];
        state.subagentsLoadedFor = null;
        render();
    }

    return {
        render,
        resetForThread,
        loadTerminals,
        loadSubagents,
    };
}
