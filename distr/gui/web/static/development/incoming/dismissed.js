export function createDismissedController({
    state,
    actions,
    el,
    isBusy,
    renderIncomingWorkspace,
    refreshIncomingData,
    undoMs = 10_000,
}) {
    const undoDismissed = new Map();
    const locallyRestored = new Set();
    let undoTimer = null;
    let undoCurrent = null;

    function rememberDismissed(key, entry) {
        undoDismissed.set(key, entry);
    }

    function hasLocallyRestored() {
        return locallyRestored.size > 0;
    }

    function undoSnackbarNode() {
        let node = document.getElementById('incoming-undo-snackbar');
        if (node) return node;
        node = document.createElement('div');
        node.id = 'incoming-undo-snackbar';
        node.className = 'incoming-undo-snackbar hidden';
        node.setAttribute('role', 'status');
        node.setAttribute('aria-live', 'polite');
        node.innerHTML = '<span class="incoming-undo-message" data-incoming-undo-message></span>'
            + '<button type="button" class="proposal-btn primary" data-incoming-undo>Undo</button>'
            + '<button type="button" class="incoming-undo-close" data-incoming-undo-close aria-label="Close">&times;</button>';
        node.querySelector('[data-incoming-undo]').addEventListener('click', () => {
            if (undoCurrent) restoreDismissed(undoCurrent.key);
        });
        node.querySelector('[data-incoming-undo-close]').addEventListener('click', hideUndoSnackbar);
        // Do not yank the snackbar from under keyboard / pointer users.
        node.addEventListener('focusin', () => clearTimeout(undoTimer));
        node.addEventListener('mouseenter', () => clearTimeout(undoTimer));
        node.addEventListener('focusout', armUndoTimer);
        node.addEventListener('mouseleave', armUndoTimer);
        node.addEventListener('keydown', (event) => { if (event.key === 'Escape') hideUndoSnackbar(); });
        document.body.appendChild(node);
        return node;
    }

    function armUndoTimer() {
        clearTimeout(undoTimer);
        undoTimer = setTimeout(hideUndoSnackbar, undoMs);
    }

    function showUndoSnackbar(entry) {
        const node = undoSnackbarNode();
        undoCurrent = entry;
        const title = entry.proposal?.title || 'Proposal';
        node.querySelector('[data-incoming-undo-message]').textContent = `Dismissed “${title}”`;
        node.querySelector('[data-incoming-undo]').disabled = false;
        node.classList.remove('hidden');
        armUndoTimer();
    }

    function hideUndoSnackbar() {
        clearTimeout(undoTimer);
        undoCurrent = null;
        document.getElementById('incoming-undo-snackbar')?.classList.add('hidden');
    }

    async function restoreDismissed(key, button) {
        if (isBusy()) return;
        const restoreHadFocus = button === document.activeElement;
        if (button) button.disabled = true;
        const undoButton = document.querySelector('#incoming-undo-snackbar [data-incoming-undo]');
        if (undoCurrent?.key === key && undoButton) undoButton.disabled = true;
        try {
            const result = await actions.api('/workflows/studio/incoming/proposals/restore', { method: 'POST', body: { key } });
            locallyRestored.add(key);
            setTimeout(() => locallyRestored.delete(key), 5_000);
            const kept = undoDismissed.get(key);
            undoDismissed.delete(key);
            if (undoCurrent?.key === key) hideUndoSnackbar();
            const restoredProposal = result?.proposal || kept?.proposal;
            if (restoredProposal) {
                const rows = (state.incomingProposals || []).filter((row) => String(row.id) !== String(restoredProposal.id));
                const at = kept?.index >= 0 ? Math.min(kept.index, rows.length) : 0;
                rows.splice(at, 0, restoredProposal);
                state.incomingProposals = rows;
                renderIncomingWorkspace();
            } else {
                // Not in this page's memory: reconcile from the (invalidated) server list.
                state.incomingLoadedAt = 0;
                refreshIncomingData();
            }
            if (result?.pending_retriage) {
                actions.toast('The running server could not return the restored proposal. The restore update needs to be loaded.', 'error');
            } else if (result?.upstream_dismissed) {
                actions.toast('Restored here. It may still be dismissed on Tensology.');
            } else if (result?.restored === false) {
                actions.toast('That proposal was already restored.');
            } else {
                actions.toast('Proposal restored.');
            }
            if (!el('incoming-dismissed-panel')?.classList.contains('hidden')) await loadDismissedList();
            if (restoreHadFocus) el('incoming-dismissed-toggle')?.focus();
        } catch (error) {
            actions.toast(error.message || 'Could not restore the proposal.', 'error');
            if (button) button.disabled = false;
            if (undoButton) undoButton.disabled = false;
        }
    }

    function dismissedRowHtml(row, canDelete = false) {
        const when = row.created_at ? new Date(row.created_at) : null;
        const label = row.title || `${row.source || 'Proposal'} · ${row.conversation_key || row.key}`;
        return `<li class="incoming-dismissed-row">
            <div class="incoming-dismissed-text"${row.summary ? ` title="${actions.escapeHtml(row.summary)}"` : ''}><strong>${actions.escapeHtml(label)}</strong>
            <small>${when && !isNaN(when) ? actions.escapeHtml(when.toLocaleString()) : ''}${row.title_recovered ? '' : ' · Title not stored (dismissed before titles were saved)'}${row.upstream_dismissed ? ' · Tensology' : ''}</small></div>
            <div class="incoming-dismissed-actions"><button type="button" class="proposal-btn ghost" data-incoming-restore="${actions.escapeHtml(row.key)}" aria-label="Restore ${actions.escapeHtml(label)}">Restore</button>
            ${canDelete ? `<button type="button" class="proposal-btn ghost" data-incoming-hide-dismissed="${actions.escapeHtml(row.key)}" aria-label="Delete ${actions.escapeHtml(label)} from history" title="Remove from history and keep this proposal dismissed">Delete</button>` : ''}</div>
        </li>`;
    }

    async function hideDismissed(key, button) {
        const hadFocus = button === document.activeElement;
        button.disabled = true;
        const row = button.closest('.incoming-dismissed-row');
        const next = row?.nextElementSibling?.querySelector('button') || row?.previousElementSibling?.querySelector('button');
        try {
            await actions.api('/workflows/studio/incoming/proposals/dismissed', { method: 'DELETE', body: { key } });
            row?.remove();
            if (hadFocus) (next || el('incoming-dismissed-toggle'))?.focus();
            if (!el('incoming-dismissed-panel')?.querySelector('.incoming-dismissed-row')) {
                await loadDismissedList();
            }
            actions.toast('Removed from history. The proposal remains dismissed.');
        } catch (error) {
            button.disabled = false;
            button.focus();
            actions.toast(error.message || 'Could not remove the entry from history.', 'error');
        }
    }

    async function loadDismissedList() {
        const panel = el('incoming-dismissed-panel');
        if (!panel) return;
        panel.innerHTML = '<p class="incoming-dismissed-status" role="status">Loading…</p>';
        try {
            const result = await actions.api('/workflows/studio/incoming/proposals/dismissed?limit=20');
            const rows = result?.dismissed || [];
            panel.innerHTML = rows.length
                ? `<ul class="incoming-dismissed-list" aria-label="Recently dismissed proposals">${rows.map((row) => dismissedRowHtml(row, result.history_delete === true)).join('')}</ul>`
                : '<p class="incoming-dismissed-status" role="status">Nothing dismissed recently.</p>';
            panel.querySelectorAll('[data-incoming-restore]').forEach((b) =>
                b.addEventListener('click', () => restoreDismissed(b.dataset.incomingRestore, b))
            );
            panel.querySelectorAll('[data-incoming-hide-dismissed]').forEach((b) =>
                b.addEventListener('click', () => hideDismissed(b.dataset.incomingHideDismissed, b))
            );
        } catch (error) {
            panel.innerHTML = `<p class="incoming-dismissed-status" role="status">${actions.escapeHtml(error.message || 'Could not load dismissed proposals.')}</p>`;
        }
    }

    function toggleDismissedPanel(force) {
        const panel = el('incoming-dismissed-panel');
        const toggle = el('incoming-dismissed-toggle');
        if (!panel || !toggle) return;
        const open = typeof force === 'boolean' ? force : panel.classList.contains('hidden');
        panel.classList.toggle('hidden', !open);
        toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
        if (open) loadDismissedList();
    }

    return {
        rememberDismissed,
        hasLocallyRestored,
        showUndoSnackbar,
        hideUndoSnackbar,
        restoreDismissed,
        loadDismissedList,
        toggleDismissedPanel,
    };
}
