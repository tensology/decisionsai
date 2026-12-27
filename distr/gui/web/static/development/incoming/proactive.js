// Interactive Proactive Value Cards controller for Development > Incoming > Proactive.

const KIND_META = {
    site_health: { label: 'Site outage', tone: 'danger' },
    automation_health: { label: 'Automation failing', tone: 'warn' },
    disk_hygiene: { label: 'Downloads cleanup', tone: 'info' },
    disk_space: { label: 'Low disk space', tone: 'warn' },
};

function kindMeta(kind) {
    const key = String(kind || '').trim().toLowerCase();
    return KIND_META[key] || { label: key.replace(/_/g, ' ') || 'Suggestion', tone: 'info' };
}

function relativeTime(epochSeconds) {
    const ts = Number(epochSeconds || 0);
    if (!ts) return '';
    const diff = Math.max(0, Math.floor(Date.now() / 1000 - ts));
    if (diff < 60) return 'just now';
    if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
    if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
    return `${Math.floor(diff / 86400)}d ago`;
}

export function createProactiveSuggestions({ actions, el, onChange }) {
    const state = {
        items: [],
        mutedKinds: [],
        loading: false,
        scanning: false,
        status: '',
        statusError: false,
        busyIds: new Set(),
        expandedTrashIds: new Set(),
        confirmTrashIds: new Set(),
        selectedFiles: new Map(), // suggestionId -> Set<filename>
    };

    function syncSelectedFiles(items) {
        const activeIds = new Set();
        for (const item of items) {
            const id = Number(item.id);
            activeIds.add(id);
            const topItems = item?.rubric?.payload?.top_items;
            if (Array.isArray(topItems) && topItems.length && !state.selectedFiles.has(id)) {
                state.selectedFiles.set(id, new Set(topItems.map((row) => String(row.name || '')).filter(Boolean)));
            }
        }
        for (const existingId of Array.from(state.selectedFiles.keys())) {
            if (!activeIds.has(existingId)) {
                state.selectedFiles.delete(existingId);
                state.expandedTrashIds.delete(existingId);
                state.confirmTrashIds.delete(existingId);
            }
        }
    }

    async function load() {
        state.loading = true;
        render();
        try {
            const data = await actions.api('/development/incoming/value-suggestions', { cache: 'no-store' });
            state.items = Array.isArray(data?.items) ? data.items : [];
            state.mutedKinds = Array.isArray(data?.muted_kinds) ? data.muted_kinds : [];
            syncSelectedFiles(state.items);
            state.statusError = false;
            if (data?.error) {
                state.status = data.error;
                state.statusError = true;
            }
        } catch (error) {
            state.status = error?.data?.error || error?.message || 'Could not load proactive suggestions.';
            state.statusError = true;
        } finally {
            state.loading = false;
            render();
            onChange?.();
        }
    }

    async function scanNow() {
        if (state.scanning) return;
        state.scanning = true;
        state.status = 'Checking monitored sites, Downloads hygiene, and automations...';
        state.statusError = false;
        render();
        try {
            const data = await actions.api('/development/incoming/value-suggestions/scan', {
                method: 'POST',
                body: {},
            });
            state.items = Array.isArray(data?.items) ? data.items : [];
            state.mutedKinds = Array.isArray(data?.muted_kinds) ? data.muted_kinds : [];
            syncSelectedFiles(state.items);
            const recorded = Number(data?.scan?.recorded_count || 0);
            const total = Number(data?.scan?.findings_total || 0);
            state.status = recorded > 0
                ? `Scan complete. Added ${recorded} new suggestion${recorded === 1 ? '' : 's'}.`
                : total > 0
                  ? 'Scan complete. Existing alerts are already listed or within the 24-hour quiet window.'
                  : 'Scan complete. No issues found right now.';
            state.statusError = false;
        } catch (error) {
            state.status = error?.data?.error || error?.message || 'Could not run proactive checks.';
            state.statusError = true;
        } finally {
            state.scanning = false;
            render();
            onChange?.();
        }
    }

    async function dismissItem(id) {
        if (state.busyIds.has(id)) return;
        state.busyIds.add(id);
        render();
        try {
            await actions.api(`/development/incoming/value-suggestions/${id}/dismiss`, {
                method: 'POST',
                body: {},
            });
            state.items = state.items.filter((row) => Number(row.id) !== id);
            state.status = 'Suggestion dismissed.';
            state.statusError = false;
        } catch (error) {
            state.status = error?.data?.error || error?.message || 'Could not dismiss suggestion.';
            state.statusError = true;
        } finally {
            state.busyIds.delete(id);
            render();
            onChange?.();
        }
    }

    async function muteKind(kind) {
        const cleanKind = String(kind || '').trim().toLowerCase();
        if (!cleanKind) return;
        try {
            const data = await actions.api('/development/incoming/value-suggestions/mute', {
                method: 'POST',
                body: { kind: cleanKind },
            });
            state.mutedKinds = Array.isArray(data?.muted_kinds) ? data.muted_kinds : state.mutedKinds;
            state.items = state.items.filter((row) => String(row.kind || '').toLowerCase() !== cleanKind);
            state.status = `Muted "${kindMeta(cleanKind).label}" alerts. You can unmute them above anytime.`;
            state.statusError = false;
        } catch (error) {
            state.status = error?.data?.error || error?.message || 'Could not mute this category.';
            state.statusError = true;
        } finally {
            render();
            onChange?.();
        }
    }

    async function unmuteKind(kind) {
        const cleanKind = String(kind || '').trim().toLowerCase();
        if (!cleanKind) return;
        try {
            const data = await actions.api('/development/incoming/value-suggestions/unmute', {
                method: 'POST',
                body: { kind: cleanKind },
            });
            state.mutedKinds = Array.isArray(data?.muted_kinds) ? data.muted_kinds : [];
            state.status = `Unmuted "${kindMeta(cleanKind).label}" alerts.`;
            state.statusError = false;
        } catch (error) {
            state.status = error?.data?.error || error?.message || 'Could not unmute this category.';
            state.statusError = true;
        } finally {
            render();
            onChange?.();
        }
    }

    async function investigateItem(id) {
        if (state.busyIds.has(id)) return;
        state.busyIds.add(id);
        render();
        try {
            const data = await actions.api(`/development/incoming/value-suggestions/${id}/investigate`, {
                method: 'POST',
                body: {},
            });
            state.items = state.items.filter((row) => Number(row.id) !== id);
            state.status = `Opened investigation thread "${data?.title || 'Investigation'}".`;
            state.statusError = false;
            actions.toast?.('Opened Development thread for investigation.');
            if (data?.thread_url && typeof window !== 'undefined') {
                window.location.assign(data.thread_url);
                return;
            }
        } catch (error) {
            state.status = error?.data?.error || error?.message || 'Could not open an investigation thread.';
            state.statusError = true;
        } finally {
            state.busyIds.delete(id);
            render();
            onChange?.();
        }
    }

    async function trashConfirmedFiles(id) {
        if (state.busyIds.has(id)) return;
        const chosen = Array.from(state.selectedFiles.get(id) || []);
        if (!chosen.length) {
            state.status = 'Select at least one file before moving to Trash.';
            state.statusError = true;
            render();
            return;
        }
        state.busyIds.add(id);
        render();
        try {
            const data = await actions.api(`/development/incoming/value-suggestions/${id}/trash-files`, {
                method: 'POST',
                body: { filenames: chosen, confirmed: true },
            });
            const count = Array.isArray(data?.trashed) ? data.trashed.length : 0;
            const mb = Number(data?.reclaimed_mb || 0);
            if (count > 0) {
                state.items = state.items.filter((row) => Number(row.id) !== id);
                state.confirmTrashIds.delete(id);
                state.expandedTrashIds.delete(id);
                state.status = `Moved ${count} file${count === 1 ? '' : 's'} to Trash (${mb >= 1024 ? `${(mb / 1024).toFixed(2)} GB` : `${mb.toFixed(1)} MB`}).`;
                state.statusError = false;
                actions.toast?.(state.status);
            } else {
                state.confirmTrashIds.delete(id);
                state.status = 'No matching files were moved. They may have already been moved or renamed.';
                state.statusError = true;
            }
        } catch (error) {
            state.status = error?.data?.error || error?.message || 'Could not move selected files to Trash.';
            state.statusError = true;
        } finally {
            state.busyIds.delete(id);
            render();
            onChange?.();
        }
    }

    function cardHtml(item) {
        const esc = actions.escapeHtml;
        const id = Number(item.id);
        const kind = String(item.kind || '').toLowerCase();
        const meta = kindMeta(kind);
        const rubric = item.rubric && typeof item.rubric === 'object' ? item.rubric : {};
        const payload = rubric.payload && typeof rubric.payload === 'object' ? rubric.payload : {};
        const title = String(rubric.title || meta.label);
        const busy = state.busyIds.has(id);
        const created = relativeTime(item.created_at);

        let filesSection = '';
        let primaryAction = '';
        if (kind === 'site_health' || kind === 'automation_health') {
            primaryAction = `<button type="button" class="proposal-btn primary" data-proactive-investigate="${id}" ${busy ? 'disabled' : ''}>${busy ? 'Opening...' : 'Investigate'}</button>`;
        } else if (kind === 'disk_hygiene') {
            const topItems = Array.isArray(payload.top_items) ? payload.top_items : [];
            const selected = state.selectedFiles.get(id) || new Set();
            const expanded = state.expandedTrashIds.has(id);
            const confirming = state.confirmTrashIds.has(id);
            if (topItems.length) {
                const selectedCount = topItems.filter((row) => selected.has(String(row.name || ''))).length;
                if (expanded) {
                    const rows = topItems
                        .map((row) => {
                            const name = String(row.name || '');
                            const checked = selected.has(name) ? 'checked' : '';
                            const sizeMb = Number(row.size_mb || 0);
                            const sizeLabel = sizeMb >= 1024 ? `${(sizeMb / 1024).toFixed(2)} GB` : `${sizeMb.toFixed(0)} MB`;
                            const ageLabel = row.age_days ? `${row.age_days}d old` : '';
                            return `<label class="proactive-file-row">
                                <input type="checkbox" data-proactive-file-check="${id}" value="${esc(name)}" ${checked} ${busy ? 'disabled' : ''}>
                                <span class="proactive-file-name" title="${esc(name)}">${esc(name)}</span>
                                <span class="proactive-file-meta">${esc(sizeLabel)}${ageLabel ? ` · ${esc(ageLabel)}` : ''}</span>
                            </label>`;
                        })
                        .join('');
                    filesSection = `<div class="proactive-file-list" aria-label="Stale Downloads files">${rows}</div>`;
                    if (confirming) {
                        primaryAction = `
                            <button type="button" class="proposal-btn danger" data-proactive-trash-confirm="${id}" ${busy || !selectedCount ? 'disabled' : ''}>${busy ? 'Moving...' : `Confirm move ${selectedCount} to Trash`}</button>
                            <button type="button" class="proposal-btn ghost" data-proactive-trash-cancel="${id}" ${busy ? 'disabled' : ''}>Cancel</button>
                        `;
                    } else {
                        primaryAction = `<button type="button" class="proposal-btn primary" data-proactive-trash-ask="${id}" ${busy || !selectedCount ? 'disabled' : ''}>Move ${selectedCount} to Trash</button>`;
                    }
                } else {
                    primaryAction = `<button type="button" class="proposal-btn primary" data-proactive-review-files="${id}" ${busy ? 'disabled' : ''}>Review ${topItems.length} file${topItems.length === 1 ? '' : 's'}</button>`;
                }
            }
        }

        const hostPill = payload.host
            ? `<span class="proactive-detail-pill">${esc(payload.host)}</span>`
            : payload.reclaimable_gb
              ? `<span class="proactive-detail-pill">${esc(String(payload.reclaimable_gb))} GB reclaimable</span>`
              : payload.free_gb !== undefined
                ? `<span class="proactive-detail-pill">${esc(String(payload.free_gb))} GB free</span>`
                : '';

        return `<article class="proposal-card proactive-card" data-proactive-id="${id}">
            <div class="proactive-card-head">
                <span class="proactive-kind-badge ${esc(meta.tone)}">${esc(meta.label)}</span>
                ${hostPill}
                ${created ? `<time class="proactive-card-time">${esc(created)}</time>` : ''}
            </div>
            <h3 class="proactive-card-title">${esc(title)}</h3>
            <p class="proactive-card-text">${esc(item.text || '')}</p>
            ${filesSection}
            <div class="proactive-card-actions">
                ${primaryAction}
                <button type="button" class="proposal-btn ghost" data-proactive-dismiss="${id}" ${busy ? 'disabled' : ''}>Dismiss</button>
                <button type="button" class="proposal-btn ghost" data-proactive-mute="${esc(kind)}" ${busy ? 'disabled' : ''}>Mute ${esc(meta.label.toLowerCase())}</button>
            </div>
        </article>`;
    }

    function render() {
        const countEl = el('incoming-proactive-count');
        if (countEl) countEl.textContent = String(state.items.length);

        const scanBtn = el('incoming-proactive-scan');
        if (scanBtn) {
            scanBtn.disabled = state.scanning;
            scanBtn.textContent = state.scanning ? 'Scanning...' : 'Scan now';
            scanBtn.setAttribute('aria-busy', String(state.scanning));
        }

        const statusEl = el('incoming-proactive-status');
        if (statusEl) {
            statusEl.textContent = state.status;
            statusEl.classList.toggle('hidden', !state.status);
            statusEl.classList.toggle('error', state.statusError);
        }

        const mutedWrap = el('incoming-proactive-muted');
        if (mutedWrap) {
            if (state.mutedKinds.length) {
                mutedWrap.classList.remove('hidden');
                mutedWrap.innerHTML = `<span class="proactive-muted-label">Muted:</span>` + state.mutedKinds
                    .map((kind) => {
                        const meta = kindMeta(kind);
                        return `<button type="button" class="proactive-muted-chip" data-proactive-unmute="${actions.escapeHtml(kind)}" title="Click to unmute ${actions.escapeHtml(meta.label)}">${actions.escapeHtml(meta.label)} &times;</button>`;
                    })
                    .join('');
            } else {
                mutedWrap.classList.add('hidden');
                mutedWrap.innerHTML = '';
            }
        }

        const listEl = el('incoming-proactive-list');
        if (!listEl) return;
        const hasItems = state.items.length > 0;
        listEl.classList.toggle('proposal-cards-status', !hasItems);
        listEl.setAttribute('aria-busy', String(state.loading || state.scanning));
        if (state.loading && !hasItems) {
            listEl.innerHTML = window.DecisionsUI?.loaderHtml
                ? window.DecisionsUI.loaderHtml('Loading proactive suggestions...')
                : '<div class="dui-loader" role="status"><span class="dui-spinner dui-spinner--lg" aria-hidden="true"></span><span class="dui-loader__label">Loading proactive suggestions...</span></div>';
            return;
        }
        if (!hasItems) {
            listEl.innerHTML = '<div class="proposal-list-status" role="status">No proactive alerts waiting. Run Scan now to check monitored sites, Downloads hygiene, and automations.</div>';
            return;
        }
        listEl.innerHTML = state.items.map(cardHtml).join('');
    }

    function bindEvents() {
        el('incoming-proactive-scan')?.addEventListener('click', scanNow);
        el('incoming-proactive-muted')?.addEventListener('click', (event) => {
            const btn = event.target.closest('[data-proactive-unmute]');
            if (btn) unmuteKind(btn.dataset.proactiveUnmute);
        });
        const listEl = el('incoming-proactive-list');
        listEl?.addEventListener('change', (event) => {
            const input = event.target.closest('[data-proactive-file-check]');
            if (!input) return;
            const id = Number(input.dataset.proactiveFileCheck);
            const set = state.selectedFiles.get(id) || new Set();
            if (input.checked) set.add(input.value);
            else set.delete(input.value);
            state.selectedFiles.set(id, set);
            state.confirmTrashIds.delete(id);
            render();
        });
        listEl?.addEventListener('click', (event) => {
            const investigateBtn = event.target.closest('[data-proactive-investigate]');
            if (investigateBtn) {
                investigateItem(Number(investigateBtn.dataset.proactiveInvestigate));
                return;
            }
            const reviewBtn = event.target.closest('[data-proactive-review-files]');
            if (reviewBtn) {
                const id = Number(reviewBtn.dataset.proactiveReviewFiles);
                state.expandedTrashIds.add(id);
                render();
                return;
            }
            const askBtn = event.target.closest('[data-proactive-trash-ask]');
            if (askBtn) {
                const id = Number(askBtn.dataset.proactiveTrashAsk);
                state.confirmTrashIds.add(id);
                render();
                return;
            }
            const cancelBtn = event.target.closest('[data-proactive-trash-cancel]');
            if (cancelBtn) {
                const id = Number(cancelBtn.dataset.proactiveTrashCancel);
                state.confirmTrashIds.delete(id);
                render();
                return;
            }
            const confirmBtn = event.target.closest('[data-proactive-trash-confirm]');
            if (confirmBtn) {
                trashConfirmedFiles(Number(confirmBtn.dataset.proactiveTrashConfirm));
                return;
            }
            const dismissBtn = event.target.closest('[data-proactive-dismiss]');
            if (dismissBtn) {
                dismissItem(Number(dismissBtn.dataset.proactiveDismiss));
                return;
            }
            const muteBtn = event.target.closest('[data-proactive-mute]');
            if (muteBtn) {
                muteKind(muteBtn.dataset.proactiveMute);
            }
        });
    }

    return {
        bindEvents,
        load,
        render,
        count: () => state.items.length,
    };
}
