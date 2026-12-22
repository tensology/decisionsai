// Fast syntax-highlighted File Peek drawer opened from Cmd+P, terminal stack traces, or Overview.
import { detectLanguage, highlightCode } from '../threads/diff-engine.js?v=20261222-wave1';

export function createFilePeekDrawer({ context, actions }) {
    const state = {
        open: false,
        path: '',
        focusLine: 1,
        loading: false,
        error: '',
        data: null,
        lastTrigger: null,
    };

    let root = null;
    let keydownBound = false;

    function esc(value) {
        return actions.escapeHtml(value == null ? '' : String(value));
    }

    function ensureRoot() {
        if (root && document.body.contains(root)) return root;
        root = document.createElement('div');
        root.id = 'studio-file-peek-backdrop';
        root.className = 'diff-drawer-backdrop hidden';
        root.innerHTML = `<aside class="diff-drawer file-peek-drawer" role="dialog" aria-modal="true" aria-label="File preview"></aside>`;
        root.addEventListener('click', (event) => {
            if (event.target === root) close();
        });
        document.body.appendChild(root);
        if (!keydownBound) {
            keydownBound = true;
            document.addEventListener('keydown', (event) => {
                if (event.key === 'Escape' && state.open) {
                    event.preventDefault();
                    close();
                }
            });
        }
        return root;
    }

    function render() {
        const backdrop = ensureRoot();
        backdrop.classList.toggle('hidden', !state.open);
        if (!state.open) return;

        const drawer = backdrop.querySelector('.file-peek-drawer');
        let bodyHtml = '';
        if (state.loading) {
            bodyHtml = '<div class="diff-drawer-empty">Loading file...</div>';
        } else if (state.error) {
            bodyHtml = `<div class="diff-drawer-empty diff-drawer-error">${esc(state.error)}</div>`;
        } else if (state.data?.binary) {
            bodyHtml = '<div class="diff-drawer-empty">Binary file cannot be previewed as text.</div>';
        } else if (state.data) {
            const lang = detectLanguage(state.data.path, state.data.language);
            const start = Number(state.data.start_line || 1);
            const focus = Number(state.data.focus_line || state.focusLine || 1);
            const linesHtml = (state.data.lines || [])
                .map((line, idx) => {
                    const num = start + idx;
                    const focused = num === focus;
                    return `<div class="file-peek-line${focused ? ' focused' : ''}" data-peek-line="${num}"><span class="diff-ln">${num}</span><code>${highlightCode(line, lang, esc)}</code></div>`;
                })
                .join('');
            bodyHtml = `<div class="file-peek-code">${linesHtml}</div>`;
        }

        const hasDiff = Boolean(
            (context.changeReview?.review_files || []).some((f) => f.path === state.path)
        );
        const lineMeta = state.data?.total_lines ? `${state.data.total_lines} lines` : '';

        drawer.innerHTML = `
            <header class="diff-drawer-header">
                <div class="diff-drawer-title">
                    <span class="diff-drawer-path" title="${esc(state.path)}">${esc(state.path || 'File')}</span>
                    ${lineMeta ? `<span class="file-peek-meta">${esc(lineMeta)}</span>` : ''}
                </div>
                <div class="diff-drawer-controls">
                    ${hasDiff ? '<button type="button" class="diff-drawer-btn" data-peek-diff>View diff</button>' : ''}
                    <button type="button" class="diff-drawer-btn" data-peek-copy>Copy path</button>
                    <button type="button" class="diff-drawer-close" data-peek-close aria-label="Close file preview" title="Close (Esc)">×</button>
                </div>
            </header>
            <div class="diff-drawer-body">${bodyHtml}</div>
        `;

        drawer.querySelector('[data-peek-close]')?.addEventListener('click', close);
        drawer.querySelector('[data-peek-copy]')?.addEventListener('click', () => {
            const ref = state.focusLine > 1 ? `${state.path}:${state.focusLine}` : state.path;
            actions.copyText?.(ref, 'Path copied.');
        });
        drawer.querySelector('[data-peek-diff]')?.addEventListener('click', () => {
            const path = state.path;
            close();
            actions.openDiffDrawer?.(path);
        });
        const focusedNode = drawer.querySelector('.file-peek-line.focused');
        focusedNode?.scrollIntoView({ block: 'center' });
    }

    async function open(filePath, line = 1, triggerEl = null) {
        const projectId = Number(context.currentChat?.project_id || context.selectedProjectId || 0);
        if (!projectId || !filePath) return;
        state.lastTrigger = triggerEl || document.activeElement;
        state.path = String(filePath).trim();
        state.focusLine = Math.max(1, Number(line || 1));
        state.loading = true;
        state.error = '';
        state.data = null;
        state.open = true;
        render();
        try {
            const query = new URLSearchParams({ path: state.path, line: String(state.focusLine) });
            state.data = await actions.api(`/projects/${projectId}/files/read?${query}`);
        } catch (err) {
            state.error = err?.message || 'Could not read file.';
        } finally {
            state.loading = false;
            if (state.open) render();
        }
        root?.querySelector('[data-peek-close]')?.focus({ preventScroll: true });
    }

    function close() {
        if (!state.open) return;
        state.open = false;
        render();
        if (state.lastTrigger && typeof state.lastTrigger.focus === 'function') {
            state.lastTrigger.focus({ preventScroll: true });
        }
        state.lastTrigger = null;
    }

    return { open, close, isOpen: () => state.open };
}
