// Unified Semantic Diff & Review Studio drawer for inspecting changed files,
// with syntax highlighting, intra-line word diffs, keyboard navigation,
// hunk-level revert, and inline line comments sent directly to the agent thread.
import {
    buildSplitPairs,
    detectLanguage,
    enrichHunkLines,
    renderLineHtml,
} from './diff-engine.js?v=20261222-wave1';

const INITIAL_HUNK_LINE_CAP = 350;

export function createDiffDrawer({ context, actions }) {
    const state = {
        open: false,
        mode: 'unified', // 'unified' | 'split'
        selectedPath: '',
        loading: false,
        error: '',
        lastTrigger: null,
        activeHunkIndex: -1,
        expandedHunks: new Set(),
        revertingKey: '',
        confirmRevertKey: '',
        commentTarget: null, // { path, line, side, excerpt }
        pendingComments: [], // [{ path, start_line, side, excerpt, comment }]
        submittingComments: false,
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
            document.addEventListener('keydown', onKeyDown);
        }
        return root;
    }

    function isEditableTarget(target) {
        const tag = String(target?.tagName || '').toLowerCase();
        return tag === 'input' || tag === 'textarea' || tag === 'select' || Boolean(target?.isContentEditable);
    }

    function onKeyDown(event) {
        if (!state.open) return;
        if (event.key === 'Escape') {
            event.preventDefault();
            if (state.commentTarget) {
                state.commentTarget = null;
                render();
                return;
            }
            if (state.confirmRevertKey) {
                state.confirmRevertKey = '';
                render();
                return;
            }
            close();
            return;
        }
        if (isEditableTarget(event.target) || event.metaKey || event.ctrlKey || event.altKey) return;
        const files = reviewFiles();
        const file = findFile(state.selectedPath);
        const currentIndex = file ? files.indexOf(file) : -1;
        if (event.key === 'j') {
            event.preventDefault();
            jumpHunk(1);
        } else if (event.key === 'k') {
            event.preventDefault();
            jumpHunk(-1);
        } else if (event.key === ']' && currentIndex >= 0 && currentIndex < files.length - 1) {
            event.preventDefault();
            selectFile(files[currentIndex + 1].path);
        } else if (event.key === '[' && currentIndex > 0) {
            event.preventDefault();
            selectFile(files[currentIndex - 1].path);
        } else if (event.key === 'u') {
            event.preventDefault();
            state.mode = 'unified';
            render();
        } else if (event.key === 's') {
            event.preventDefault();
            state.mode = 'split';
            render();
        }
    }

    function jumpHunk(delta) {
        const hunks = root?.querySelectorAll('.diff-drawer-hunk') || [];
        if (!hunks.length) return;
        const next = state.activeHunkIndex < 0
            ? (delta > 0 ? 0 : hunks.length - 1)
            : Math.max(0, Math.min(hunks.length - 1, state.activeHunkIndex + delta));
        state.activeHunkIndex = next;
        hunks.forEach((node, idx) => node.classList.toggle('active-hunk', idx === next));
        hunks[next]?.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
    }

    function selectFile(path) {
        state.selectedPath = String(path || '');
        state.activeHunkIndex = -1;
        state.confirmRevertKey = '';
        state.commentTarget = null;
        render();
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

    function renderInlineCommentForm(target) {
        return `<form class="diff-inline-comment-form" data-diff-comment-form>
            <div class="diff-inline-comment-head">
                <span>Comment on <code>${esc(target.path)}:${esc(target.line)}</code></span>
                <button type="button" class="diff-inline-cancel" data-diff-comment-cancel aria-label="Cancel comment">×</button>
            </div>
            <textarea name="comment" rows="2" required placeholder="Tell the agent what to change on this line..."></textarea>
            <div class="diff-inline-comment-actions">
                <button type="button" class="diff-drawer-btn" data-diff-comment-queue>Add to review</button>
                <button type="submit" class="diff-drawer-btn primary" ${state.submittingComments ? 'disabled' : ''}>Send to agent</button>
            </div>
        </form>`;
    }

    function renderHunkHeader(file, hunk, hunkIndex) {
        const key = `${file.path}:${hunkIndex}`;
        const isReverting = state.revertingKey === key;
        const isConfirming = state.confirmRevertKey === key;
        const revertHtml = file.status === '??'
            ? ''
            : isConfirming
                ? `<span class="diff-hunk-confirm"><button type="button" class="diff-drawer-btn danger" data-diff-revert-confirm="${hunkIndex}" ${isReverting ? 'disabled' : ''}>${isReverting ? 'Reverting...' : 'Confirm revert'}</button><button type="button" class="diff-drawer-btn" data-diff-revert-cancel>Cancel</button></span>`
                : `<button type="button" class="diff-hunk-revert" data-diff-revert-hunk="${hunkIndex}" title="Revert only this hunk">Revert hunk</button>`;
        return `<div class="diff-drawer-hunk-header">
            <span class="diff-hunk-meta">${esc(hunk.header || `Hunk ${hunkIndex + 1}`)}</span>
            <span class="diff-hunk-actions">${revertHtml}</span>
        </div>`;
    }

    function renderUnifiedHunks(file) {
        const hunks = Array.isArray(file.hunks) ? file.hunks : [];
        if (!hunks.length) {
            return file.binary
                ? '<div class="diff-drawer-empty">Binary file changed. A line diff is not available.</div>'
                : '<div class="diff-drawer-empty">No textual line diff is available for this file.</div>';
        }
        const language = detectLanguage(file.path, file.language);
        return hunks
            .map((hunk, hunkIndex) => {
                const enriched = enrichHunkLines(hunk.lines || []);
                const expandKey = `${file.path}:${hunkIndex}`;
                const expanded = state.expandedHunks.has(expandKey);
                const visibleLines = !expanded && enriched.length > INITIAL_HUNK_LINE_CAP
                    ? enriched.slice(0, INITIAL_HUNK_LINE_CAP)
                    : enriched;
                const hiddenCount = enriched.length - visibleLines.length;

                const linesHtml = visibleLines
                    .map((line) => {
                        const kind = line.kind;
                        const marker = kind === 'add' ? '+' : kind === 'del' ? '-' : kind === 'meta' ? '\\' : ' ';
                        const lineNum = line.new_line ?? line.old_line ?? '';
                        const side = kind === 'del' ? 'old' : 'new';
                        const markClass = kind === 'add' ? 'diff-word-add' : 'diff-word-del';
                        const codeHtml = renderLineHtml(line.content || '', language, line.wordParts, markClass, esc);
                        const commentBtn = lineNum
                            ? `<button type="button" class="diff-line-comment-trigger" data-diff-comment-line="${esc(lineNum)}" data-diff-comment-side="${side}" data-diff-comment-excerpt="${esc(String(line.content || '').slice(0, 200))}" aria-label="Comment on line ${esc(lineNum)}" title="Comment on line ${esc(lineNum)}">+</button>`
                            : '<span class="diff-line-comment-spacer"></span>';
                        const showForm =
                            state.commentTarget &&
                            state.commentTarget.path === file.path &&
                            String(state.commentTarget.line) === String(lineNum) &&
                            state.commentTarget.side === side;
                        return `<div class="diff-drawer-line ${esc(kind)}">${commentBtn}<span class="diff-ln">${line.old_line ?? ''}</span><span class="diff-ln">${line.new_line ?? ''}</span><span class="diff-mk" aria-hidden="true">${marker}</span><code>${codeHtml}</code></div>${showForm ? renderInlineCommentForm(state.commentTarget) : ''}`;
                    })
                    .join('');
                const moreHtml = hiddenCount > 0
                    ? `<button type="button" class="diff-hunk-more" data-diff-expand-hunk="${esc(expandKey)}">Show remaining ${hiddenCount} lines</button>`
                    : '';
                const activeClass = hunkIndex === state.activeHunkIndex ? ' active-hunk' : '';
                return `<section class="diff-drawer-hunk${activeClass}" data-hunk-index="${hunkIndex}">${renderHunkHeader(file, hunk, hunkIndex)}${linesHtml}${moreHtml}</section>`;
            })
            .join('');
    }

    function renderSplitHunks(file) {
        const hunks = Array.isArray(file.hunks) ? file.hunks : [];
        if (!hunks.length) {
            return file.binary
                ? '<div class="diff-drawer-empty">Binary file changed. A line diff is not available.</div>'
                : '<div class="diff-drawer-empty">No textual line diff is available for this file.</div>';
        }
        const language = detectLanguage(file.path, file.language);
        return hunks
            .map((hunk, hunkIndex) => {
                const pairs = buildSplitPairs(hunk.lines || []);
                const expandKey = `${file.path}:${hunkIndex}`;
                const expanded = state.expandedHunks.has(expandKey);
                const visiblePairs = !expanded && pairs.length > INITIAL_HUNK_LINE_CAP
                    ? pairs.slice(0, INITIAL_HUNK_LINE_CAP)
                    : pairs;
                const hiddenCount = pairs.length - visiblePairs.length;

                const rowsHtml = visiblePairs
                    .map(({ left, right }) => {
                        const lKind = left ? left.kind : 'empty';
                        const rKind = right ? right.kind : 'empty';
                        const leftCode = left
                            ? renderLineHtml(left.content || '', language, left.wordParts, 'diff-word-del', esc)
                            : '';
                        const rightCode = right
                            ? renderLineHtml(right.content || '', language, right.wordParts, 'diff-word-add', esc)
                            : '';
                        const rLine = right?.new_line ?? '';
                        const commentBtn = rLine
                            ? `<button type="button" class="diff-line-comment-trigger" data-diff-comment-line="${esc(rLine)}" data-diff-comment-side="new" data-diff-comment-excerpt="${esc(String(right.content || '').slice(0, 200))}" aria-label="Comment on line ${esc(rLine)}" title="Comment on line ${esc(rLine)}">+</button>`
                            : '<span class="diff-line-comment-spacer"></span>';
                        const showForm =
                            state.commentTarget &&
                            state.commentTarget.path === file.path &&
                            String(state.commentTarget.line) === String(rLine) &&
                            rLine !== '';
                        return `<div class="diff-split-row"><div class="diff-split-cell ${esc(lKind)}"><span class="diff-ln">${left?.old_line ?? ''}</span><code>${leftCode}</code></div><div class="diff-split-cell ${esc(rKind)}">${commentBtn}<span class="diff-ln">${rLine}</span><code>${rightCode}</code></div></div>${showForm ? renderInlineCommentForm(state.commentTarget) : ''}`;
                    })
                    .join('');
                const moreHtml = hiddenCount > 0
                    ? `<button type="button" class="diff-hunk-more" data-diff-expand-hunk="${esc(expandKey)}">Show remaining ${hiddenCount} rows</button>`
                    : '';
                const activeClass = hunkIndex === state.activeHunkIndex ? ' active-hunk' : '';
                return `<section class="diff-drawer-hunk${activeClass}" data-hunk-index="${hunkIndex}">${renderHunkHeader(file, hunk, hunkIndex)}${rowsHtml}${moreHtml}</section>`;
            })
            .join('');
    }

    async function submitReviewComments(commentsList) {
        if (!context.currentChat?.id || !commentsList.length || state.submittingComments) return;
        state.submittingComments = true;
        render();
        try {
            const resp = await actions.api(
                `/workflows/studio/tasks/${context.currentChat.id}/execution/changes/comment`,
                { method: 'POST', body: { comments: commentsList } }
            );
            const promptText = resp?.prompt || '';
            if (promptText && typeof actions.applyReviewPrompt === 'function') {
                actions.applyReviewPrompt(promptText);
                state.pendingComments = [];
                state.commentTarget = null;
                close();
                actions.toast?.(`Loaded ${commentsList.length} review comment${commentsList.length === 1 ? '' : 's'} into composer.`, 'success');
            }
        } catch (err) {
            actions.toast?.(err?.message || 'Could not format review comments.', 'error');
        } finally {
            state.submittingComments = false;
            if (state.open) render();
        }
    }

    async function revertHunk(filePath, hunkIndex) {
        if (!context.currentChat?.id) return;
        const key = `${filePath}:${hunkIndex}`;
        state.revertingKey = key;
        render();
        try {
            const resp = await actions.api(
                `/workflows/studio/tasks/${context.currentChat.id}/execution/changes/revert-hunk`,
                { method: 'POST', body: { path: filePath, hunk_index: hunkIndex } }
            );
            if (resp?.review) {
                context.changeReview = resp.review;
            }
            state.confirmRevertKey = '';
            actions.onChangesMutated?.();
            actions.toast?.(`Reverted hunk ${hunkIndex + 1} in ${filePath}.`, 'success');
        } catch (err) {
            actions.toast?.(err?.message || 'Could not revert hunk.', 'error');
        } finally {
            state.revertingKey = '';
            if (state.open) render();
        }
    }

    function renderPendingReviewBar() {
        if (!state.pendingComments.length) return '';
        const n = state.pendingComments.length;
        return `<div class="diff-review-queue-bar" role="status">
            <span><strong>${n}</strong> pending review comment${n === 1 ? '' : 's'}</span>
            <div class="diff-review-queue-actions">
                <button type="button" class="diff-drawer-btn" data-diff-clear-queue>Clear</button>
                <button type="button" class="diff-drawer-btn primary" data-diff-send-queue ${state.submittingComments ? 'disabled' : ''}>Send review to agent</button>
            </div>
        </div>`;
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
                ? `<div class="diff-drawer-nav"><button type="button" data-diff-prev ${currentIndex <= 0 ? 'disabled' : ''} aria-label="Previous file" title="Previous file ([)">‹</button><span>${currentIndex >= 0 ? `${currentIndex + 1}/${files.length}` : `0/${files.length}`}</span><button type="button" data-diff-next ${currentIndex < 0 || currentIndex >= files.length - 1 ? 'disabled' : ''} aria-label="Next file" title="Next file (])">›</button></div>`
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

        const prevScroll = drawer.querySelector('.diff-drawer-body')?.scrollTop || 0;

        drawer.innerHTML = `
            <header class="diff-drawer-header">
                <div class="diff-drawer-title">${fileSelectHtml}${countsHtml}</div>
                <div class="diff-drawer-controls">
                    ${navHtml}
                    <div class="diff-mode-toggle" role="group" aria-label="Diff view mode">
                        <button type="button" data-diff-mode="unified" class="${state.mode === 'unified' ? 'active' : ''}" title="Unified view (u)">Unified</button>
                        <button type="button" data-diff-mode="split" class="${state.mode === 'split' ? 'active' : ''}" title="Split view (s)">Split</button>
                    </div>
                    ${file?.diff ? '<button type="button" class="diff-drawer-btn" data-diff-copy title="Copy file diff">Copy</button>' : ''}
                    <button type="button" class="diff-drawer-close" data-diff-close aria-label="Close diff viewer" title="Close (Esc)">×</button>
                </div>
            </header>
            ${renderPendingReviewBar()}
            <div class="diff-drawer-body">${bodyHtml}</div>
            <footer class="diff-drawer-footer">
                <span><kbd>j</kbd>/<kbd>k</kbd> hunk</span>
                <span><kbd>[</kbd>/<kbd>]</kbd> file</span>
                <span><kbd>u</kbd>/<kbd>s</kbd> layout</span>
                <span>Click <kbd>+</kbd> on any line to comment</span>
            </footer>
        `;

        const bodyEl = drawer.querySelector('.diff-drawer-body');
        if (bodyEl && prevScroll > 0) bodyEl.scrollTop = prevScroll;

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
            selectFile(event.target.value);
        });
        drawer.querySelector('[data-diff-prev]')?.addEventListener('click', () => {
            if (currentIndex > 0) selectFile(files[currentIndex - 1].path);
        });
        drawer.querySelector('[data-diff-next]')?.addEventListener('click', () => {
            if (currentIndex >= 0 && currentIndex < files.length - 1) selectFile(files[currentIndex + 1].path);
        });
        drawer.querySelectorAll('[data-diff-expand-hunk]').forEach((btn) => {
            btn.addEventListener('click', () => {
                state.expandedHunks.add(btn.dataset.diffExpandHunk);
                render();
            });
        });
        drawer.querySelectorAll('[data-diff-revert-hunk]').forEach((btn) => {
            btn.addEventListener('click', () => {
                if (!file) return;
                state.confirmRevertKey = `${file.path}:${btn.dataset.diffRevertHunk}`;
                render();
            });
        });
        drawer.querySelector('[data-diff-revert-cancel]')?.addEventListener('click', () => {
            state.confirmRevertKey = '';
            render();
        });
        drawer.querySelector('[data-diff-revert-confirm]')?.addEventListener('click', (event) => {
            if (!file) return;
            revertHunk(file.path, Number(event.currentTarget.dataset.diffRevertConfirm));
        });
        drawer.querySelectorAll('[data-diff-comment-line]').forEach((btn) => {
            btn.addEventListener('click', () => {
                if (!file) return;
                state.commentTarget = {
                    path: file.path,
                    line: btn.dataset.diffCommentLine,
                    side: btn.dataset.diffCommentSide || 'new',
                    excerpt: btn.dataset.diffCommentExcerpt || '',
                };
                render();
                drawer.querySelector('[data-diff-comment-form] textarea')?.focus();
            });
        });
        drawer.querySelector('[data-diff-comment-cancel]')?.addEventListener('click', () => {
            state.commentTarget = null;
            render();
        });
        drawer.querySelector('[data-diff-comment-queue]')?.addEventListener('click', () => {
            const text = drawer.querySelector('[data-diff-comment-form] textarea')?.value.trim() || '';
            if (!text || !state.commentTarget) return;
            state.pendingComments.push({
                path: state.commentTarget.path,
                start_line: Number(state.commentTarget.line) || state.commentTarget.line,
                side: state.commentTarget.side,
                excerpt: state.commentTarget.excerpt,
                comment: text,
            });
            state.commentTarget = null;
            render();
        });
        drawer.querySelector('[data-diff-comment-form]')?.addEventListener('submit', (event) => {
            event.preventDefault();
            const text = event.currentTarget.querySelector('textarea')?.value.trim() || '';
            if (!text || !state.commentTarget) return;
            const entry = {
                path: state.commentTarget.path,
                start_line: Number(state.commentTarget.line) || state.commentTarget.line,
                side: state.commentTarget.side,
                excerpt: state.commentTarget.excerpt,
                comment: text,
            };
            submitReviewComments([...state.pendingComments, entry]);
        });
        drawer.querySelector('[data-diff-clear-queue]')?.addEventListener('click', () => {
            state.pendingComments = [];
            render();
        });
        drawer.querySelector('[data-diff-send-queue]')?.addEventListener('click', () => {
            submitReviewComments(state.pendingComments);
        });
    }

    async function refresh() {
        if (!context.currentChat?.id) return;
        state.loading = true;
        state.error = '';
        if (state.open) render();
        try {
            context.changeReview = await actions.api(
                `/workflows/studio/tasks/${context.currentChat.id}/execution/changes`
            );
        } catch (err) {
            state.error = err?.message || 'Unable to load file diff.';
        } finally {
            state.loading = false;
            if (state.open) render();
        }
    }

    async function open(filePath = '', triggerEl = null) {
        if (!context.currentChat?.id) return;
        state.lastTrigger = triggerEl || document.activeElement;
        state.selectedPath = String(filePath || '');
        state.activeHunkIndex = -1;
        state.confirmRevertKey = '';
        state.commentTarget = null;
        state.error = '';
        state.open = true;

        if (!context.changeReview) {
            await refresh();
        } else {
            render();
        }
        root?.querySelector('[data-diff-close]')?.focus({ preventScroll: true });
    }

    function close() {
        if (!state.open) return;
        state.open = false;
        state.commentTarget = null;
        state.confirmRevertKey = '';
        render();
        if (state.lastTrigger && typeof state.lastTrigger.focus === 'function') {
            state.lastTrigger.focus({ preventScroll: true });
        }
        state.lastTrigger = null;
    }

    return {
        open,
        close,
        refresh,
        isOpen: () => state.open,
    };
}
