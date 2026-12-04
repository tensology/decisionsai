// Slide-over diff viewer drawer for inspecting changed files from thread work tables.

export function createDiffDrawer({ context, actions }) {
    const state = {
        open: false,
        mode: 'unified', // 'unified' | 'split'
        selectedPath: '',
        loading: false,
        error: '',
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
        root.id = 'thread-diff-drawer-backdrop';
        root.className = 'diff-drawer-backdrop hidden';
        root.innerHTML = `<aside class="diff-drawer" role="dialog" aria-modal="true" aria-label="File diff viewer"></aside>`;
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

    function reviewFiles() {
        const files = context.changeReview?.review_files;
        return Array.isArray(files) ? files : [];
    }

    function findFile(path) {
        const files = reviewFiles();
        if (!files.length) return null;
        if (!path) return files[0];
        const exact = files.find((item) => item.path === path);
        if (exact) return exact;
        const normalized = String(path).replace(/^\.?\//, '');
        return (
            files.find((item) => String(item.path || '').replace(/^\.?\//, '') === normalized) ||
            files.find((item) => String(item.path || '').endsWith('/' + normalized)) ||
            null
        );
    }

    function renderUnifiedHunks(file) {
        const hunks = Array.isArray(file.hunks) ? file.hunks : [];
        if (!hunks.length) {
            return file.binary
                ? '<div class="diff-drawer-empty">Binary file changed. A line diff is not available.</div>'
                : '<div class="diff-drawer-empty">No textual line diff is available for this file.</div>';
        }
        return hunks
            .map((hunk) => {
                const linesHtml = (hunk.lines || [])
                    .map((line) => {
                        const kind = line.kind || 'context';
                        const marker = kind === 'add' ? '+' : kind === 'del' ? '-' : ' ';
                        return `<div class="diff-drawer-line ${esc(kind)}"><span class="diff-ln">${line.old_line ?? ''}</span><span class="diff-ln">${line.new_line ?? ''}</span><span class="diff-mk" aria-hidden="true">${marker}</span><code>${esc(line.content || '')}</code></div>`;
                    })
                    .join('');
                return `<section class="diff-drawer-hunk"><div class="diff-drawer-hunk-header">${esc(hunk.header || '')}</div>${linesHtml}</section>`;
            })
            .join('');
    }

    function buildSplitPairs(lines) {
        const pairs = [];
        let i = 0;
        while (i < lines.length) {
            const line = lines[i];
            if (line.kind === 'del') {
                const dels = [];
                const adds = [];
                while (i < lines.length && lines[i].kind === 'del') {
                    dels.push(lines[i]);
                    i += 1;
                }
                while (i < lines.length && lines[i].kind === 'add') {
                    adds.push(lines[i]);
                    i += 1;
                }
                const count = Math.max(dels.length, adds.length);
                for (let j = 0; j < count; j += 1) {
                    pairs.push({ left: dels[j] || null, right: adds[j] || null });
                }
            } else if (line.kind === 'add') {
                pairs.push({ left: null, right: line });
                i += 1;
            } else {
                pairs.push({ left: line, right: line });
                i += 1;
            }
        }
        return pairs;
    }

    function renderSplitHunks(file) {
        const hunks = Array.isArray(file.hunks) ? file.hunks : [];
        if (!hunks.length) {
            return file.binary
                ? '<div class="diff-drawer-empty">Binary file changed. A line diff is not available.</div>'
                : '<div class="diff-drawer-empty">No textual line diff is available for this file.</div>';
        }
        return hunks
            .map((hunk) => {
                const pairs = buildSplitPairs(hunk.lines || []);
                const rowsHtml = pairs
                    .map(({ left, right }) => {
                        const lKind = left ? left.kind || 'context' : 'empty';
                        const rKind = right ? right.kind || 'context' : 'empty';
                        return `<div class="diff-split-row"><div class="diff-split-cell ${esc(lKind)}"><span class="diff-ln">${left?.old_line ?? ''}</span><code>${esc(left?.content || '')}</code></div><div class="diff-split-cell ${esc(rKind)}"><span class="diff-ln">${right?.new_line ?? ''}</span><code>${esc(right?.content || '')}</code></div></div>`;
                    })
                    .join('');
                return `<section class="diff-drawer-hunk"><div class="diff-drawer-hunk-header">${esc(hunk.header || '')}</div>${rowsHtml}</section>`;
            })
            .join('');
    }

    function render() {
        const backdrop = ensureRoot();
        backdrop.classList.toggle('hidden', !state.open);
        if (!state.open) return;

        const drawer = backdrop.querySelector('.diff-drawer');
        const files = reviewFiles();
        const file = findFile(state.selectedPath);
        const currentIndex = file ? files.indexOf(file) : -1;
        const displayPath = file?.path || state.selectedPath || 'Changed file';

        const fileSelectHtml =
            files.length > 1
                ? `<select class="diff-drawer-select" data-diff-file-select aria-label="Select changed file">${files
                      .map(
                          (item) =>
                              `<option value="${esc(item.path)}"${file && item.path === file.path ? ' selected' : ''}>${esc(item.path)} (+${Number(item.additions || 0)} / -${Number(item.deletions || 0)})</option>`
                      )
                      .join('')}</select>`
                : `<span class="diff-drawer-path" title="${esc(displayPath)}">${esc(displayPath)}</span>`;

        const countsHtml = file
            ? `<span class="diff-drawer-counts"><b>+${Number(file.additions || 0)}</b><i>-${Number(file.deletions || 0)}</i></span>`
            : '';

        const navHtml =
            files.length > 1
                ? `<div class="diff-drawer-nav"><button type="button" data-diff-prev ${currentIndex <= 0 ? 'disabled' : ''} aria-label="Previous file" title="Previous file">‹</button><span>${currentIndex >= 0 ? `${currentIndex + 1}/${files.length}` : `0/${files.length}`}</span><button type="button" data-diff-next ${currentIndex < 0 || currentIndex >= files.length - 1 ? 'disabled' : ''} aria-label="Next file" title="Next file">›</button></div>`
                : '';

        let bodyHtml = '';
        if (state.loading) {
            bodyHtml = '<div class="diff-drawer-empty">Loading diff...</div>';
        } else if (state.error) {
            bodyHtml = `<div class="diff-drawer-empty diff-drawer-error">${esc(state.error)}</div>`;
        } else if (!file) {
            bodyHtml = `<div class="diff-drawer-empty">No diff snapshot is available for <code>${esc(state.selectedPath || 'this file')}</code> in the current turn.</div>`;
        } else {
            bodyHtml = state.mode === 'split' ? renderSplitHunks(file) : renderUnifiedHunks(file);
        }

        drawer.innerHTML = `
            <header class="diff-drawer-header">
                <div class="diff-drawer-title">${fileSelectHtml}${countsHtml}</div>
                <div class="diff-drawer-controls">
                    ${navHtml}
                    <div class="diff-mode-toggle" role="group" aria-label="Diff view mode">
                        <button type="button" data-diff-mode="unified" class="${state.mode === 'unified' ? 'active' : ''}">Unified</button>
                        <button type="button" data-diff-mode="split" class="${state.mode === 'split' ? 'active' : ''}">Split</button>
                    </div>
                    ${file?.diff ? '<button type="button" class="diff-drawer-btn" data-diff-copy title="Copy file diff">Copy</button>' : ''}
                    <button type="button" class="diff-drawer-close" data-diff-close aria-label="Close diff viewer" title="Close (Esc)">×</button>
                </div>
            </header>
            <div class="diff-drawer-body">${bodyHtml}</div>
        `;

        drawer.querySelector('[data-diff-close]')?.addEventListener('click', close);
        drawer.querySelector('[data-diff-copy]')?.addEventListener('click', () => {
            if (file?.diff) actions.copyText(file.diff, 'File diff copied.');
        });
        drawer.querySelectorAll('[data-diff-mode]').forEach((btn) => {
            btn.addEventListener('click', () => {
                state.mode = btn.dataset.diffMode === 'split' ? 'split' : 'unified';
                render();
            });
        });
        drawer.querySelector('[data-diff-file-select]')?.addEventListener('change', (event) => {
            state.selectedPath = event.target.value;
            render();
        });
        drawer.querySelector('[data-diff-prev]')?.addEventListener('click', () => {
            if (currentIndex > 0) {
                state.selectedPath = files[currentIndex - 1].path;
                render();
            }
        });
        drawer.querySelector('[data-diff-next]')?.addEventListener('click', () => {
            if (currentIndex >= 0 && currentIndex < files.length - 1) {
                state.selectedPath = files[currentIndex + 1].path;
                render();
            }
        });
    }

    async function open(filePath = '', triggerEl = null) {
        if (!context.currentChat?.id) return;
        state.lastTrigger = triggerEl || document.activeElement;
        state.selectedPath = String(filePath || '');
        state.error = '';
        state.open = true;

        if (!context.changeReview) {
            state.loading = true;
            render();
            try {
                context.changeReview = await actions.api(
                    `/workflows/studio/tasks/${context.currentChat.id}/execution/changes`
                );
            } catch (err) {
                state.error = err?.message || 'Unable to load file diff.';
            } finally {
                state.loading = false;
            }
        }
        render();
        root?.querySelector('[data-diff-close]')?.focus({ preventScroll: true });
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

    return {
        open,
        close,
        isOpen: () => state.open,
    };
}
