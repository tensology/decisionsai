// Ollama local model browser + pull flow for the chat/agent configuration screens.
// Uses the real /api/ollama/library and /api/ollama/pull endpoints and refreshes
// the model picker in place after a download (no app/page restart required).
(function () {
    let models = [];
    let capability = 'all';
    let installedByModel = {};

    function esc(value) {
        return String(value == null ? '' : value).replace(/[&<>"']/g, function (ch) {
            return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[ch];
        });
    }

    function modalEl() { return document.getElementById('ollama_browser_modal'); }

    function setChipState() {
        document.querySelectorAll('#ollama_cap_filters .ollama-filter-chip[data-cap]').forEach(function (chip) {
            const active = (chip.dataset.cap || 'all') === capability;
            chip.classList.toggle('is-active', active);
            chip.setAttribute('aria-pressed', String(active));
        });
    }

    function matchesCapability(m, cap) {
        const caps = (m.capabilities || []).map(function (x) { return String(x).toLowerCase(); });
        if (cap === 'all') return true;
        if (cap === 'code') {
            // Ollama's library scrape does not emit a dedicated "code" capability,
            // so include models with the code capability and coding-model families.
            const nm = String(m.name || '').toLowerCase();
            return caps.indexOf('code') >= 0 ||
                /(^|[-_.\s])(code|coder|codestral|codellama|starcoder|devstral|opencoder|sqlcoder|codeqwen)([-_.\s]|$)/.test(nm) ||
                /code|coder|codestral|codellama|starcoder|devstral/.test(nm);
        }
        return caps.indexOf(cap) >= 0;
    }

    function filteredModels() {
        const q = (document.getElementById('ollama_browser_search') || {}).value || '';
        const term = q.trim().toLowerCase();
        return models.filter(function (m) {
            if (!matchesCapability(m, capability)) return false;
            if (term && String(m.name || '').toLowerCase().indexOf(term) < 0 &&
                String(m.description || '').toLowerCase().indexOf(term) < 0) return false;
            return true;
        });
    }

    function renderList() {
        const container = document.getElementById('ollama_browser_list');
        if (!container) return;
        const rows = filteredModels();
        if (!rows.length) {
            container.innerHTML = '<p class="text-[#9ca3af] text-sm">No matching models. Try a different capability filter, search term, or Refresh.</p>';
            return;
        }
        const capColors = { tools: '#2d5a27', vision: '#4a3080', code: '#806a20', thinking: '#206080', cloud: '#606060', embedding: '#605020' };
        const html = rows.map(function (m) {
            const caps = (m.capabilities || []).map(function (c) {
                const bg = capColors[String(c).toLowerCase()] || '#565869';
                return '<span class="px-1.5 py-0.5 rounded text-[10px] text-white mr-1" style="background:' + bg + '">' + esc(c) + '</span>';
            }).join('');
            const installed = m.installed_sizes || [];
            const sizes = (m.sizes || ['latest']).map(function (size) {
                const isInstalled = installed.indexOf(size) >= 0;
                const cls = isInstalled
                    ? 'px-2 py-1 rounded text-xs bg-[#565869] text-[#9ca3af] cursor-not-allowed ollama-size-btn-installed'
                    : 'px-2 py-1 rounded text-xs bg-[#2d5a27] hover:bg-[#3d7a37] text-white cursor-pointer ollama-size-btn';
                return '<button type="button" class="' + cls + '" data-model="' + esc(m.name) + '" data-size="' + esc(size) + '"' + (isInstalled ? ' disabled' : '') + '>' + (isInstalled ? '✓ ' : '') + esc(size) + '</button>';
            }).join(' ');
            const desc = m.description ? '<div class="text-[#9ca3af] text-xs mt-1">' + esc(m.description) + '</div>' : '';
            return '<tr class="ollama-model-row"><td class="ollama-model-name"><div>' + esc(m.name) + (caps ? ' <span class="ml-1">' + caps + '</span>' : '') + '</div>' + desc + '</td><td class="ollama-model-sizes"><div class="flex flex-wrap gap-2">' + sizes + '</div></td></tr>';
        }).join('');
        container.innerHTML = '<div class="ollama-browser-table-wrap"><table class="ollama-browser-table"><thead><tr><th>Model</th><th>Sizes / Download</th></tr></thead><tbody>' + html + '</tbody></table></div>';
    }

    async function loadLibrary() {
        const list = document.getElementById('ollama_browser_list');
        if (list) list.innerHTML = '<p class="text-[#9ca3af] text-sm">Loading local model library...</p>';
        try {
            const res = await fetch('/api/ollama/library', { cache: 'no-store' });
            const data = await res.json();
            models = data.models || [];
            renderList();
        } catch (e) {
            if (list) list.innerHTML = '<p class="text-red-400 text-sm">Failed to load local model library.</p>';
        }
    }

    async function refreshChatModelPicker() {
        // Refresh the agent config model dropdown in place; no restart/reload needed.
        try {
            await fetch('/api/llms/models/reload', {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ provider: 'ollama' })
            });
        } catch (e) {}
        if (typeof loadEmptyStateLlmModels === 'function') {
            const provider = document.getElementById('emptyStateLlmProvider');
            if (provider && String(provider.value).toLowerCase() === 'ollama') {
                const current = document.getElementById('emptyStateLlmModel');
                const previous = current ? current.value : '';
                await loadEmptyStateLlmModels('ollama');
                if (current && previous) {
                    const has = Array.from(current.options).some(function (o) { return o.value === previous; });
                    if (has) current.value = previous;
                }
            }
        }
        if (typeof loadLlmModels === 'function') {
            try { await loadLlmModels('conversational', 'ollama'); } catch (e) {}
        }
    }

    async function pullModel(modelName, size) {
        const downloadModal = document.getElementById('ollama_download_modal');
        if (!downloadModal) return;
        const titleEl = document.getElementById('ollama_download_modal_title');
        const modelEl = document.getElementById('ollama_download_modal_model');
        const progressEl = document.getElementById('ollama_download_modal_progress');
        const statusEl = document.getElementById('ollama_download_modal_status');
        const doneEl = document.getElementById('ollama_download_modal_done');
        const resultEl = document.getElementById('ollama_download_modal_result');
        const closeBtn = document.getElementById('ollama_download_modal_close');
        if (titleEl) titleEl.textContent = 'Downloading model';
        if (modelEl) modelEl.textContent = modelName + (size ? ' : ' + size : '');
        if (progressEl) progressEl.classList.remove('hidden');
        if (statusEl) statusEl.textContent = 'Downloading ' + modelName + (size ? ':' + size : '') + '...';
        if (doneEl) doneEl.classList.add('hidden');
        if (closeBtn) closeBtn.classList.add('hidden');
        downloadModal.classList.remove('hidden');
        downloadModal.setAttribute('aria-hidden', 'false');
        try {
            const res = await fetch('/api/ollama/pull', {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ model: modelName, size: size || null })
            });
            const data = await res.json();
            if (progressEl) progressEl.classList.add('hidden');
            if (doneEl) doneEl.classList.remove('hidden');
            if (closeBtn) closeBtn.classList.remove('hidden');
            if (data.success) {
                if (titleEl) titleEl.textContent = 'Download complete';
                if (resultEl) {
                    resultEl.textContent = (data.message || ('Downloaded ' + modelName)) + ' — ready to use now. No restart needed.';
                    resultEl.className = 'text-sm text-[#10a37f]';
                }
                await refreshChatModelPicker();
                await loadLibrary();
            } else {
                if (titleEl) titleEl.textContent = 'Download failed';
                if (resultEl) {
                    resultEl.textContent = data.message || 'Download failed.';
                    resultEl.className = 'text-sm text-red-400';
                }
            }
        } catch (e) {
            if (progressEl) progressEl.classList.add('hidden');
            if (doneEl) doneEl.classList.remove('hidden');
            if (closeBtn) closeBtn.classList.remove('hidden');
            if (titleEl) titleEl.textContent = 'Download failed';
            if (resultEl) { resultEl.textContent = 'Error: ' + (e.message || 'Request failed'); resultEl.className = 'text-sm text-red-400'; }
        }
    }

    function closeDownloadModal() {
        const m = document.getElementById('ollama_download_modal');
        if (m) { m.classList.add('hidden'); m.setAttribute('aria-hidden', 'true'); }
    }

    function openChatOllamaBrowser() {
        const modal = modalEl();
        if (!modal) return;
        capability = 'all';
        const search = document.getElementById('ollama_browser_search');
        if (search) search.value = '';
        setChipState();
        modal.classList.remove('hidden');
        modal.setAttribute('aria-hidden', 'false');
        loadLibrary();
    }

    function closeChatOllamaBrowser() {
        const modal = modalEl();
        if (!modal) return;
        modal.classList.add('hidden');
        modal.setAttribute('aria-hidden', 'true');
    }

    window.openChatOllamaBrowser = openChatOllamaBrowser;
    window.closeChatOllamaBrowser = closeChatOllamaBrowser;

    function bind() {
        const modal = modalEl();
        if (!modal || modal.dataset.chatOllamaBound === '1') return;
        modal.dataset.chatOllamaBound = '1';
        const closeBtn = document.getElementById('ollama_browser_modal_close');
        const backdrop = document.getElementById('ollama_browser_modal_backdrop');
        const search = document.getElementById('ollama_browser_search');
        const refresh = document.getElementById('ollama_browser_refresh');
        const list = document.getElementById('ollama_browser_list');
        const filters = document.getElementById('ollama_cap_filters');
        const downloadClose = document.getElementById('ollama_download_modal_close');
        if (closeBtn) closeBtn.addEventListener('click', closeChatOllamaBrowser);
        if (backdrop) backdrop.addEventListener('click', closeChatOllamaBrowser);
        if (search) search.addEventListener('input', renderList);
        if (refresh) refresh.addEventListener('click', function () {
            fetch('/api/ollama/refresh-library', { method: 'POST' }).catch(function () {}).finally(loadLibrary);
        });
        if (filters) filters.addEventListener('click', function (ev) {
            const chip = ev.target.closest('.ollama-filter-chip[data-cap]');
            if (!chip) return;
            capability = chip.dataset.cap || 'all';
            setChipState();
            renderList();
        });
        if (list) list.addEventListener('click', function (ev) {
            const btn = ev.target.closest('.ollama-size-btn');
            if (!btn || btn.disabled) return;
            pullModel(btn.dataset.model || '', btn.dataset.size || '');
        });
        if (downloadClose) downloadClose.addEventListener('click', closeDownloadModal);
    }

    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', bind);
    else bind();
})();
