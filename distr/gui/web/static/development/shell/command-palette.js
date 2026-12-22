// Instant Cmd+K / Ctrl+K Command Palette for DecisionsAI Development & Calendar.
// Uses canonical --studio-* tokens from shell.css / design-system.html.

function fuzzyScore(query, text) {
    const q = String(query || '').trim().toLowerCase();
    const target = String(text || '').toLowerCase();
    if (!q) return 1;
    const idx = target.indexOf(q);
    if (idx === 0) return 100;
    if (idx > 0) return 60 - Math.min(idx, 40);
    let qi = 0;
    let score = 0;
    let streak = 0;
    for (let i = 0; i < target.length && qi < q.length; i += 1) {
        if (target[i] === q[qi]) {
            qi += 1;
            streak += 1;
            score += 4 + streak * 2;
        } else {
            streak = 0;
        }
    }
    return qi === q.length ? score : 0;
}

export function createCommandPalette({ getItems, searchRemote, searchFiles, escapeHtml }) {
    let dialog = null;
    let input = null;
    let list = null;
    let results = [];
    let remoteResults = [];
    let remoteTimer = null;
    let remoteController = null;
    let lastRemoteQuery = '';
    let activeIndex = 0;
    let mode = 'commands'; // 'commands' | 'files'

    function ensureDom() {
        if (dialog) return;
        dialog = document.createElement('dialog');
        dialog.id = 'studio-command-palette';
        dialog.className = 'studio-cmdk';
        dialog.setAttribute('aria-label', 'Command palette');
        dialog.innerHTML = `
            <div class="studio-cmdk-box">
                <div class="studio-cmdk-header">
                    <input type="search" class="studio-cmdk-input" placeholder="Jump to thread, board, calendar, or action..." aria-label="Search commands" autocomplete="off" spellcheck="false" />
                    <kbd class="studio-cmdk-kbd">Esc</kbd>
                </div>
                <div class="studio-cmdk-list" role="listbox" aria-label="Results"></div>
                <div class="studio-cmdk-footer">
                    <span><kbd>↑</kbd><kbd>↓</kbd> Navigate</span>
                    <span><kbd>↵</kbd> Open</span>
                    <span><kbd>⌘K</kbd> Commands</span>
                    <span><kbd>⌘P</kbd> Files</span>
                </div>
            </div>
        `;
        document.body.appendChild(dialog);
        input = dialog.querySelector('.studio-cmdk-input');
        list = dialog.querySelector('.studio-cmdk-list');

        dialog.addEventListener('click', (event) => {
            if (event.target === dialog) close();
        });
        input.addEventListener('input', () => {
            activeIndex = 0;
            render();
            scheduleRemoteSearch();
        });
        input.addEventListener('keydown', (event) => {
            if (event.key === 'ArrowDown') {
                event.preventDefault();
                if (results.length) {
                    activeIndex = (activeIndex + 1) % results.length;
                    render();
                }
            } else if (event.key === 'ArrowUp') {
                event.preventDefault();
                if (results.length) {
                    activeIndex = (activeIndex - 1 + results.length) % results.length;
                    render();
                }
            } else if (event.key === 'Enter') {
                event.preventDefault();
                const chosen = results[activeIndex];
                if (chosen) {
                    close();
                    chosen.run?.();
                }
            } else if (event.key === 'Escape') {
                event.preventDefault();
                close();
            }
        });
        list.addEventListener('click', (event) => {
            const row = event.target.closest('[data-cmdk-index]');
            if (!row) return;
            const chosen = results[Number(row.dataset.cmdkIndex)];
            if (chosen) {
                close();
                chosen.run?.();
            }
        });
    }

    function scheduleRemoteSearch() {
        clearTimeout(remoteTimer);
        if (remoteController) {
            remoteController.abort();
            remoteController = null;
        }
        const q = String(input?.value || '').trim();
        const isFileMode = mode === 'files';
        const fetcher = isFileMode ? searchFiles : searchRemote;
        if (!fetcher || (!isFileMode && q.length < 2)) {
            remoteResults = [];
            lastRemoteQuery = '';
            return;
        }
        remoteTimer = setTimeout(async () => {
            remoteController = new AbortController();
            const myQuery = q;
            try {
                const items = await fetcher(myQuery, { signal: remoteController.signal });
                if (String(input?.value || '').trim() !== myQuery) return;
                remoteResults = Array.isArray(items) ? items : [];
                lastRemoteQuery = myQuery;
                render();
            } catch (_) {
                /* Aborted or unavailable; local fuzzy results remain visible. */
            }
        }, isFileMode ? 90 : 150);
    }

    function render() {
        const query = input?.value || '';
        const trimmed = query.trim();
        if (mode === 'files') {
            results = lastRemoteQuery === trimmed ? remoteResults.slice(0, 16) : [];
        } else {
            const all = getItems() || [];
            const local = all
                .map((item) => {
                    const score = Math.max(
                        fuzzyScore(query, item.title),
                        fuzzyScore(query, `${item.group || ''} ${item.title} ${item.subtitle || ''}`) * 0.85
                    );
                    return { item, score };
                })
                .filter((entry) => entry.score > 0)
                .sort((a, b) => b.score - a.score)
                .slice(0, 10)
                .map((entry) => entry.item);

            const seenKeys = new Set(local.map((it) => it.key || `${it.group}:${it.title}`));
            const extra = trimmed.length >= 2 && lastRemoteQuery === trimmed
                ? remoteResults.filter((it) => !seenKeys.has(it.key || `${it.group}:${it.title}`)).slice(0, 6)
                : [];
            results = [...local, ...extra].slice(0, 14);
        }

        if (activeIndex >= results.length) activeIndex = Math.max(0, results.length - 1);
        if (!results.length) {
            list.innerHTML = mode === 'files'
                ? '<div class="studio-cmdk-empty">Type a filename to open in File Peek...</div>'
                : '<div class="studio-cmdk-empty">No matching threads, boards, or actions.</div>';
            return;
        }
        list.innerHTML = results
            .map((item, index) => `
                <button type="button" class="studio-cmdk-row${index === activeIndex ? ' active' : ''}" role="option" aria-selected="${index === activeIndex}" data-cmdk-index="${index}">
                    <span class="studio-cmdk-badge">${escapeHtml(item.group || 'Action')}</span>
                    <span class="studio-cmdk-title">${escapeHtml(item.title || '')}</span>
                    ${item.subtitle ? `<span class="studio-cmdk-sub">${escapeHtml(item.subtitle)}</span>` : ''}
                </button>
            `)
            .join('');
        const activeRow = list.querySelector('.studio-cmdk-row.active');
        activeRow?.scrollIntoView?.({ block: 'nearest' });
    }

    function open(options = {}) {
        ensureDom();
        mode = options?.mode === 'files' ? 'files' : 'commands';
        input.placeholder = mode === 'files'
            ? 'Quick-open project file (Cmd+P)...'
            : 'Jump to thread, board, calendar, or action...';
        if (!dialog.open) dialog.showModal();
        input.value = '';
        remoteResults = [];
        lastRemoteQuery = '';
        activeIndex = 0;
        render();
        if (mode === 'files') scheduleRemoteSearch();
        input.focus();
    }

    function close() {
        clearTimeout(remoteTimer);
        if (remoteController) {
            remoteController.abort();
            remoteController = null;
        }
        if (dialog?.open) dialog.close();
    }

    function toggle(options = {}) {
        const nextMode = options?.mode === 'files' ? 'files' : 'commands';
        if (dialog?.open && mode === nextMode) close();
        else open({ mode: nextMode });
    }

    return { open, close, toggle, _fuzzyScore: fuzzyScore };
}
