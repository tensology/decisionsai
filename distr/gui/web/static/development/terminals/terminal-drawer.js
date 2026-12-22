// Resizable dockable bottom terminal drawer (Ctrl+`) inside the Development workspace.
// Reuses the persistent xterm.js pool from terminals/index.js with zero reconnect lag.

const HEIGHT_KEY = 'decisions.terminal.drawer.height.v1';

export function createTerminalDrawer({ context, actions }) {
    let savedHeight = 260;
    try {
        const parsed = Number(window.localStorage?.getItem(HEIGHT_KEY) || 260);
        if (Number.isFinite(parsed) && parsed >= 160 && parsed <= 680) savedHeight = parsed;
    } catch (_) {}

    const state = {
        open: false,
        height: savedHeight,
        activeProcessId: '',
        sessions: [],
        loading: false,
    };

    let root = null;

    function esc(value) {
        return actions.escapeHtml(value == null ? '' : String(value));
    }

    function currentProjectId() {
        return Number(context.currentChat?.project_id || context.selectedProjectId || 0);
    }

    function ensureRoot() {
        if (root && document.body.contains(root)) return root;
        root = document.createElement('section');
        root.id = 'studio-terminal-drawer';
        root.className = 'terminal-bottom-drawer hidden';
        root.setAttribute('aria-label', 'Project terminal drawer');
        root.style.height = `${state.height}px`;
        document.body.appendChild(root);
        return root;
    }

    function startResize(event) {
        event.preventDefault();
        const startY = event.clientY;
        const startHeight = state.height;
        const onMove = (ev) => {
            const delta = startY - ev.clientY;
            const maxH = Math.max(240, Math.round(window.innerHeight * 0.65));
            state.height = Math.max(160, Math.min(maxH, startHeight + delta));
            if (root) root.style.height = `${state.height}px`;
        };
        const onUp = () => {
            window.removeEventListener('mousemove', onMove);
            window.removeEventListener('mouseup', onUp);
            try { window.localStorage?.setItem(HEIGHT_KEY, String(state.height)); } catch (_) {}
        };
        window.addEventListener('mousemove', onMove);
        window.addEventListener('mouseup', onUp);
    }

    function render() {
        const drawer = ensureRoot();
        drawer.classList.toggle('hidden', !state.open);
        if (!state.open) return;

        const managed = state.sessions.filter(
            (s) => !String(s.process_id || s.terminal_id || '').startsWith('discovered:')
        );
        if (!managed.some((s) => String(s.process_id || s.terminal_id) === state.activeProcessId)) {
            state.activeProcessId = managed[0] ? String(managed[0].process_id || managed[0].terminal_id) : '';
        }
        const activeSession = managed.find(
            (s) => String(s.process_id || s.terminal_id) === state.activeProcessId
        ) || null;

        const tabsHtml = managed
            .map((session, idx) => {
                const pid = String(session.process_id || session.terminal_id || '');
                const label = String(session.command || session.purpose || `Terminal ${idx + 1}`).slice(0, 36);
                const active = pid === state.activeProcessId;
                return `<button type="button" class="terminal-drawer-tab${active ? ' active' : ''}" data-drawer-term-tab="${esc(pid)}" aria-selected="${active ? 'true' : 'false'}"><span class="sticky-dot status-running"></span><code>${esc(label)}</code></button>`;
            })
            .join('');

        drawer.innerHTML = `
            <div class="terminal-drawer-resize-handle" data-drawer-resize title="Drag to resize"></div>
            <header class="terminal-drawer-bar">
                <div class="terminal-drawer-tabs" role="tablist" aria-label="Active terminals">
                    <strong class="terminal-drawer-label">Terminal</strong>
                    ${tabsHtml || '<span class="terminal-drawer-empty-hint">No active sessions</span>'}
                </div>
                <div class="terminal-drawer-actions">
                    <button type="button" class="diff-drawer-btn" data-drawer-new-shell>+ Shell</button>
                    <button type="button" class="diff-drawer-btn" data-drawer-full-view>Full view</button>
                    <button type="button" class="diff-drawer-close" data-drawer-close aria-label="Close terminal drawer" title="Close (Ctrl+\`)">×</button>
                </div>
            </header>
            <div class="terminal-drawer-body" data-drawer-term-host>${
                state.loading
                    ? '<div class="terminal-drawer-placeholder">Loading project terminals...</div>'
                    : !activeSession
                    ? '<div class="terminal-drawer-placeholder">No terminal running for this project. Click <strong>+ Shell</strong> to open one.</div>'
                    : ''
            }</div>
        `;

        drawer.querySelector('[data-drawer-resize]')?.addEventListener('mousedown', startResize);
        drawer.querySelector('[data-drawer-close]')?.addEventListener('click', close);
        drawer.querySelector('[data-drawer-full-view]')?.addEventListener('click', () => {
            const pid = currentProjectId();
            close();
            if (pid) actions.openProjectTerminals?.(pid);
        });
        drawer.querySelector('[data-drawer-new-shell]')?.addEventListener('click', async () => {
            const pid = currentProjectId();
            if (!pid) return;
            try {
                const res = await actions.api(`/projects/${pid}/shell-terminal/start`, {
                    method: 'POST',
                    body: { new: true },
                });
                if (res?.process_id) state.activeProcessId = String(res.process_id);
                await refresh();
            } catch (err) {
                actions.toast?.(err?.message || 'Could not start a shell terminal.', 'error');
            }
        });
        drawer.querySelectorAll('[data-drawer-term-tab]').forEach((btn) => {
            btn.addEventListener('click', () => {
                state.activeProcessId = btn.dataset.drawerTermTab || '';
                render();
            });
        });

        if (activeSession) {
            const host = drawer.querySelector('[data-drawer-term-host]');
            actions.attachTerminalToContainer?.(activeSession, host);
        }
    }

    async function refresh() {
        const pid = currentProjectId();
        if (!pid) {
            state.sessions = [];
            render();
            return;
        }
        state.loading = true;
        render();
        try {
            const sessions = await actions.loadProjectTerminalSessions?.(pid);
            state.sessions = Array.isArray(sessions) ? sessions : [];
        } catch (_) {
            state.sessions = actions.getTerminalSessions?.(pid) || [];
        } finally {
            state.loading = false;
            if (state.open) render();
        }
    }

    async function open(processId = '') {
        if (processId) state.activeProcessId = String(processId);
        state.open = true;
        await refresh();
    }

    function close() {
        if (!state.open) return;
        actions.parkTerminalViews?.();
        state.open = false;
        render();
    }

    function toggle() {
        if (state.open) close();
        else open();
    }

    return { open, close, toggle, refresh, isOpen: () => state.open };
}
