// LLMs Settings JavaScript

function _getLLMActionButtons() {
    return {
        saveBtn: document.getElementById('llms_inline_save') || document.getElementById('btn_save'),
        reloadBtn: document.getElementById('btn_cancel'),
    };
}

function _setActionBusy(button, busy, busyLabel, idleLabel) {
    if (!button) return;
    if (busy) {
        if (!button.dataset.defaultLabel) {
            button.dataset.defaultLabel = idleLabel || button.textContent || '';
        }
        button.dataset.busy = '1';
        button.disabled = true;
        button.textContent = busyLabel;
        return;
    }
    delete button.dataset.busy;
    button.disabled = false;
    button.textContent = idleLabel || button.dataset.defaultLabel || button.textContent;
}

const LLM_TYPES = ['conversational', 'coding', 'vision', 'image', 'video', 'computer_use'];
const PROJECT_CLI_LEVELS = ['low', 'medium', 'high'];
let llmProviderStatusById = {};
let projectCliBackendsById = {};
let projectCliModelStateByLevel = {};
let benchmarkModalState = null;
const llmModelRequestCache = new Map();
const projectCliModelRequestCache = new Map();
let projectCliBackendsRequest = null;
let activeLlmSubtab = new URLSearchParams(window.location.search).get('llm') === 'workflow'
    ? 'workflow'
    : 'speech';

// Populate provider dropdowns via shared DecisionsLLMPicker (Third-Party configured only)
async function populateProviderDropdowns() {
    try {
        if (window.DecisionsLLMPicker) {
            for (const type of LLM_TYPES) {
                const sel = document.getElementById(`${type}_provider`);
                if (!sel) continue;
                const providers = await window.DecisionsLLMPicker.fetchAvailableProviders(type);
                window.DecisionsLLMPicker.populateProviderSelect(sel, providers, { type });
            }
            return;
        }
    } catch (e) {
        console.error('Error loading available providers:', e);
    }
}

function ensureProviderStatusPills() {
    // Provider pills on the main LLM rows turned out to be visually noisy and
    // competed with the restored info icon. Keep the richer status badges for
    // project routing instead.
}

function _providerStatusClassName(row) {
    if (!row) return 'llm-provider-pill llm-provider-pill--idle';
    if (row.state === 'local') return 'llm-provider-pill llm-provider-pill--local';
    if (row.ready) return 'llm-provider-pill llm-provider-pill--ready';
    return 'llm-provider-pill llm-provider-pill--missing';
}

function updateProviderStatusPill(type) {
    const select = document.getElementById(`${type}_provider`);
    const pill = document.getElementById(`${type}_provider_status`);
    if (!select || !pill) return;
    const provider = (select.value || '').toLowerCase();
    if (!provider) {
        pill.className = 'llm-provider-pill llm-provider-pill--idle';
        pill.textContent = type === 'workflow' ? 'Inherit' : 'Disabled';
        pill.title = '';
        return;
    }
    const row = llmProviderStatusById[provider];
    pill.className = _providerStatusClassName(row);
    pill.textContent = row ? (row.balance_label || row.name || provider) : 'Unknown';
    pill.title = row && row.detail ? row.detail : '';
}

async function loadProviderStatusPills() {
    ensureProviderStatusPills();
    try {
        const response = await fetch('/api/llms/provider-status');
        const data = response.ok ? await response.json() : { providers: [] };
        llmProviderStatusById = {};
        (data.providers || []).forEach(row => {
            llmProviderStatusById[(row.id || '').toLowerCase()] = row;
        });
    } catch (e) {
        console.error('Error loading provider status pills:', e);
    }
    LLM_TYPES.forEach(updateProviderStatusPill);
}

function escapeHtml(text) {
    const div = document.createElement('div');
    div.textContent = text;
    return div.innerHTML;
}

function closeSttCustomMenu() {
    const menu = document.getElementById('stt_model_menu');
    const btn = document.getElementById('stt_model_button');
    if (menu) menu.classList.add('hidden');
    if (btn) btn.setAttribute('aria-expanded', 'false');
}

function syncSttCustomSelect() {
    const select = document.getElementById('stt_model');
    const menu = document.getElementById('stt_model_menu');
    const valueEl = document.getElementById('stt_model_value');
    if (!select || !menu || !valueEl) return;
    const current = select.options[select.selectedIndex];
    valueEl.textContent = current ? current.textContent : 'Select model';
    menu.replaceChildren();
    Array.from(select.options).forEach(option => {
        const item = document.createElement('button');
        item.type = 'button';
        item.className = 'stt-custom-option' + (option.value === select.value ? ' is-selected' : '');
        item.setAttribute('role', 'option');
        item.setAttribute('aria-selected', option.value === select.value ? 'true' : 'false');
        item.dataset.value = option.value;
        item.textContent = option.textContent;
        menu.appendChild(item);
    });
}

function initSttCustomSelect() {
    const select = document.getElementById('stt_model');
    const btn = document.getElementById('stt_model_button');
    const menu = document.getElementById('stt_model_menu');
    if (!select || !btn || !menu || btn.dataset.bound === '1') return;
    btn.dataset.bound = '1';
    btn.addEventListener('click', function (event) {
        event.preventDefault();
        event.stopPropagation();
        const open = !menu.classList.contains('hidden');
        if (open) {
            closeSttCustomMenu();
        } else {
            const rect = btn.getBoundingClientRect();
            menu.style.left = Math.round(rect.left) + 'px';
            menu.style.top = Math.round(rect.bottom + 6) + 'px';
            menu.style.width = Math.round(rect.width) + 'px';
            menu.classList.remove('hidden');
            btn.setAttribute('aria-expanded', 'true');
        }
    });
    menu.addEventListener('click', function (event) {
        const option = event.target.closest('.stt-custom-option');
        if (!option) return;
        select.value = option.dataset.value || '';
        closeSttCustomMenu();
        syncSttCustomSelect();
        select.dispatchEvent(new Event('change', { bubbles: true }));
    });
    select.addEventListener('change', syncSttCustomSelect);
    document.addEventListener('click', function (event) {
        if (!event.target.closest('#stt_custom_select')) closeSttCustomMenu();
    });
    document.addEventListener('keydown', function (event) {
        if (event.key === 'Escape') closeSttCustomMenu();
    });
}

function populateSttOptions(settings) {
    const select = document.getElementById('stt_model');
    if (!select) return;
    const options = settings.stt_options || [
        { id: 'vosk', name: 'Vosk (Local & Offline)' },
        { id: 'whisper', name: 'Whisper.cpp (Local & Offline)' }
    ];
    select.innerHTML = '';
    options.forEach(option => {
        const opt = document.createElement('option');
        opt.value = option.id;
        opt.textContent = option.name;
        select.appendChild(opt);
    });
    select.value = settings.stt_model || (options[0] && options[0].id) || 'whisper';
    initSttCustomSelect();
    syncSttCustomSelect();

    if (settings.stt_unavailable && settings.stt_unavailable.reason && typeof window.showNotification === 'function') {
        window.showNotification(settings.stt_unavailable.reason, 'warning');
    }
}

async function populateProjectCliBackends() {
    try {
        if (!projectCliBackendsRequest) {
            projectCliBackendsRequest = fetch('/api/projects/cli-backends')
                .then(async response => (response.ok ? response.json() : { backends: [] }))
                .catch(() => ({ backends: [] }));
        }
        const data = await projectCliBackendsRequest;
        const backends = (data.backends || []).slice().sort((a, b) => {
            return String(a.name || '').localeCompare(String(b.name || ''));
        });
        projectCliBackendsById = {};
        backends.forEach(row => {
            projectCliBackendsById[(row.id || '').toLowerCase()] = row;
        });
        PROJECT_CLI_LEVELS.forEach(level => {
            const sel = document.getElementById(`project_cli_${level}_backend`);
            if (!sel || !backends.length) return;
            sel.innerHTML = backends.map(b => {
                const displayName = String(b.name || '').replace(/\s+CLI$/i, '').trim() || b.id;
                return `<option value="${escapeHtml(b.id)}">${escapeHtml(displayName)}</option>`;
            }).join('');
        });
    } catch (e) {
        console.error('Error loading project CLI backends:', e);
    }
}

async function loadProjectCliRouteModels(level, backend, selectedModel) {
    const sel = document.getElementById(`project_cli_${level}_model`);
    if (!sel) return;
    backend = (backend || 'pi').trim();
    selectedModel = (selectedModel || '').trim();
    try {
        sel.innerHTML = '<option value="">Loading models...</option>';
        sel.disabled = true;
        const cacheKey = backend.toLowerCase();
        let request = projectCliModelRequestCache.get(cacheKey);
        if (!request) {
            request = fetch(`/api/projects/cli-models?backend_id=${encodeURIComponent(backend)}`)
                .then(async response => (response.ok ? response.json() : { models: [], recommended_model: { id: 'auto' } }))
                .catch(() => ({ models: [], recommended_model: { id: 'auto' } }));
            projectCliModelRequestCache.set(cacheKey, request);
        }
        const data = await request;
        const models = data.models || [];
        projectCliModelStateByLevel[level] = data;
        sel.innerHTML = '';
        if (data.supports_model_picker === false || data.backend_kind === 'ide') {
            const opt = document.createElement('option');
            opt.value = 'auto';
            opt.textContent = 'Model chosen inside the IDE';
            sel.appendChild(opt);
            sel.value = 'auto';
            sel.disabled = true;
        } else {
            const auto = document.createElement('option');
            auto.value = 'auto';
            auto.textContent = 'Auto';
            sel.appendChild(auto);

            const recommendedId = ((data.recommended_model || {}).id || '').trim();
            const orderedModels = models.slice().sort((a, b) => {
                const aId = (a && typeof a === 'object') ? (a.id || '') : (a || '');
                const bId = (b && typeof b === 'object') ? (b.id || '') : (b || '');
                if (aId === recommendedId) return -1;
                if (bId === recommendedId) return 1;
                return String((a && typeof a === 'object') ? (a.name || aId) : aId)
                    .localeCompare(String((b && typeof b === 'object') ? (b.name || bId) : bId));
            });
            orderedModels.forEach(m => {
                const opt = document.createElement('option');
                const rawId = (m && typeof m === 'object') ? (m.id || '') : m;
                const rawName = (m && typeof m === 'object') ? (m.name || m.id || '') : (m || '');
                opt.value = rawId;
                opt.textContent = rawId === recommendedId ? `${rawName} (Recommended)` : rawName;
                sel.appendChild(opt);
            });
            if (selectedModel && !Array.prototype.some.call(sel.options, o => o.value === selectedModel)) {
                const opt = document.createElement('option');
                opt.value = selectedModel;
                opt.textContent = selectedModel;
                sel.appendChild(opt);
            }
            sel.value = selectedModel || (recommendedId || 'auto');
            sel.disabled = false;
        }
        updateProjectCliRouteStatus(level);
    } catch (e) {
        console.error(`Error loading project CLI route models for ${level}:`, e);
        projectCliModelStateByLevel[level] = null;
        sel.innerHTML = '<option value="auto">Auto</option>';
        sel.value = selectedModel || 'auto';
        sel.disabled = false;
        updateProjectCliRouteStatus(level);
    } finally {
        if (!sel.disabled) {
            sel.disabled = false;
        }
    }
}

// Complexity routing editor (Settings > LLMs). Reuses the Workflows > Complexity routing
// pickers and save code from /static/shared/js/workflow_exec_routing.js, so both pages
// read/write project_cli_{low,medium,high}_* through POST /api/workflows/orchestrator-setup.
// The general LLMs Save never sends project_cli_* fields; only "Save routing" does.
const llmsExecRouting = { kit: null, root: null, setup: null, baseline: null, loading: null, saving: false };

function llmsExecApi(method, path, body) {
    const opts = { method, headers: { 'Content-Type': 'application/json' }, cache: method === 'GET' ? 'no-store' : 'default' };
    if (body !== undefined) opts.body = JSON.stringify(body);
    return fetch('/api' + path, opts).then(async r => {
        const text = await r.text();
        let data = null;
        try { data = text ? JSON.parse(text) : null; } catch (e) { data = null; }
        if (!r.ok) throw new Error((data && typeof data.detail === 'string' && data.detail) || ('Request failed (' + r.status + ')'));
        return data;
    });
}

async function llmsExecModelLabeler() {
    try {
        const mv = await import('/static/shared/model_variant.js?v=20261022-llmsrouting');
        return model => {
            const id = String((model && (model.id || model.model)) || '').trim();
            if (!id || id === 'auto') return (model && model.name) || 'Auto';
            return mv.shortModelName(id, (model && model.name) || '');
        };
    } catch (e) {
        console.warn('model_variant.js unavailable; showing catalogue names', e);
        return null;
    }
}

function llmsExecRowKey(row) {
    row = row || {};
    return JSON.stringify(['backend', 'model', 'model_provider', 'fallback_backend', 'fallback_model', 'fallback_model_provider', 'codex_intelligence', 'codex_speed', 'auto']
        .map(k => String(row[k] == null ? '' : row[k]).trim()));
}

function llmsExecUpdateDirty() {
    const st = llmsExecRouting;
    const btn = document.getElementById('llms_exec_routing_save');
    const status = document.getElementById('llms_exec_routing_status');
    if (!st.kit || !st.root || !st.baseline) return [];
    const now = st.kit.collectWorkflowExecRouting(st.root);
    const changed = PROJECT_CLI_LEVELS.filter(l => llmsExecRowKey(now[l]) !== llmsExecRowKey(st.baseline[l]));
    if (btn) btn.disabled = st.saving || changed.length === 0;
    if (status && !st.saving) status.textContent = changed.length ? `Unsaved changes: ${changed.map(l => l[0].toUpperCase() + l.slice(1)).join(', ')}` : '';
    return changed;
}

let _llmsExecAutosaveTimer = null;
function scheduleLlmsExecAutoSave() {
    if (_llmsExecAutosaveTimer) clearTimeout(_llmsExecAutosaveTimer);
    _llmsExecAutosaveTimer = setTimeout(() => {
        _llmsExecAutosaveTimer = null;
        llmsExecSave({ silent: true });
    }, 200);
}

async function llmsExecLoad(force) {
    const st = llmsExecRouting;
    const root = document.getElementById('llms_exec_routing');
    const routesEl = document.getElementById('llms_exec_routes');
    if (!root || !routesEl || !window.WorkflowExecRoutingKit) return;
    if (!force && st.baseline && llmsExecUpdateDirty().length) return; // keep unsaved edits
    if (!st.kit) {
        const labeler = await llmsExecModelLabeler();
        st.kit = window.WorkflowExecRoutingKit.create({ api: llmsExecApi, esc: escapeHtml, modelLabel: labeler || undefined });
        st.root = root;
        routesEl.innerHTML = st.kit.workflowExecRouteHtml('wf-global-exec');
        st.kit.bindWorkflowExecRoutingControls(root);
        root.addEventListener('change', () => setTimeout(() => {
            if (llmsExecUpdateDirty().length) scheduleLlmsExecAutoSave();
        }, 0));
    }
    const [setup, llm, backends] = await Promise.all([
        llmsExecApi('GET', '/workflows/orchestrator-setup'),
        llmsExecApi('GET', '/llms').catch(() => ({})),
        llmsExecApi('GET', '/projects/cli-backends').catch(() => ({}))
    ]);
    st.setup = setup || {};
    let rows = Array.isArray(backends && backends.backends) ? backends.backends : [];
    if (!rows.length && st.setup.backends && Array.isArray(st.setup.backends.backends)) rows = st.setup.backends.backends;
    st.kit.updateWorkflowExecBackendSelects(root, rows);
    await st.kit.populateWorkflowExecRouting(st.setup, llm || {}, root);
    st.baseline = st.kit.collectWorkflowExecRouting(root);
    llmsExecUpdateDirty();
}

async function llmsExecSave(opts) {
    opts = opts || {};
    const st = llmsExecRouting;
    const status = document.getElementById('llms_exec_routing_status');
    const changed = llmsExecUpdateDirty();
    if (!changed.length) return;
    const now = st.kit.collectWorkflowExecRouting(st.root);
    // The endpoint rewrites every tier it receives, so unchanged tiers are sent back exactly
    // as the server returned them (a no-op); only edited tiers carry new values.
    const serverRouting = (st.setup && st.setup.routing) || {};
    const routing = {};
    PROJECT_CLI_LEVELS.forEach(level => {
        routing[level] = changed.indexOf(level) >= 0 ? now[level] : Object.assign({}, serverRouting[level] || st.baseline[level]);
    });
    st.saving = true;
    if (status) status.textContent = 'Saving...';
    try {
        await llmsExecApi('POST', '/workflows/orchestrator-setup', { enabled: st.setup.enabled !== false, routing });
        st.saving = false;
        await llmsExecLoad(true);
        if (status) status.textContent = 'Saved';
        if (!opts.silent && typeof window.showNotification === 'function') window.showNotification('Complexity routing saved', 'success');
    } catch (e) {
        st.saving = false;
        llmsExecUpdateDirty();
        if (status) status.textContent = 'Save failed: ' + e.message;
        if (typeof window.showNotification === 'function') window.showNotification('Failed to save routing: ' + e.message, 'error');
    }
}

async function populateProjectCliRoutes(settings) {
    try {
        if (!llmsExecRouting.loading) llmsExecRouting.loading = llmsExecLoad(false).finally(() => { llmsExecRouting.loading = null; });
        await llmsExecRouting.loading;
    } catch (e) {
        console.error('Complexity routing load failed:', e);
        const status = document.getElementById('llms_exec_routing_status');
        if (status) status.textContent = 'Could not load routing: ' + e.message;
    }
}

function updateProjectCliCodexControls(level) {
    const backend = (document.getElementById(`project_cli_${level}_backend`)?.value || '').toLowerCase();
    document.querySelectorAll(`.project-cli-codex-control[data-level="${level}"]`).forEach(control => {
        control.disabled = backend !== 'codex';
        control.title = backend === 'codex' ? '' : 'Available when the Codex CLI is selected';
    });
}

function bindProjectCliRouteControls() {
    PROJECT_CLI_LEVELS.forEach(level => {
        const backendSel = document.getElementById(`project_cli_${level}_backend`);
        if (!backendSel || backendSel.dataset.bound === '1') return;
        backendSel.dataset.bound = '1';
        backendSel.addEventListener('change', function() {
            loadProjectCliRouteModels(level, this.value, 'auto');
            updateProjectCliCodexControls(level);
            updateProjectCliRouteStatus(level);
        });
    });
}

function ensureProjectCliStatusPills() {
    // Status dots are rendered directly in the template beside each backend select.
}

function updateProjectCliRouteStatus(level) {
    const backendSel = document.getElementById(`project_cli_${level}_backend`);
    const backendDot = document.getElementById(`project_cli_${level}_backend_status`);
    if (!backendSel || !backendDot) return;
    const backend = projectCliBackendsById[(backendSel.value || '').toLowerCase()];
    if (!backend) {
        backendDot.className = 'project-cli-status-dot project-cli-status-dot--idle';
        backendDot.title = 'Loading backend status';
    } else if (backend.ready) {
        backendDot.className = 'project-cli-status-dot project-cli-status-dot--ready';
        backendDot.title = (backend.message || 'CLI ready');
    } else {
        backendDot.className = 'project-cli-status-dot project-cli-status-dot--warning';
        backendDot.title = (backend.message || 'Needs setup');
    }
}

// Load LLMs settings from backend
async function loadLLMsSettings(opts) {
    opts = opts || {};
    try {
        if (opts.forceModelReload) {
            llmModelRequestCache.clear();
            if (window.DecisionsLLMPicker) window.DecisionsLLMPicker.flushCache();
            projectCliModelRequestCache.clear();
            projectCliBackendsRequest = null;
            const { reloadBtn } = _getLLMActionButtons();
            _setActionBusy(reloadBtn, true, 'Reloading...', 'Reload');
            if (typeof window.showNotification === 'function') {
                window.showNotification('Reloading model catalogs...', 'info');
            }
            const reloadResponse = await fetch('/api/llms/models/reload', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({}),
            });
            if (!reloadResponse.ok) {
                throw new Error('Failed to flush model cache');
            }
        }

        await populateProviderDropdowns();

        const response = await fetch('/api/llms');
        if (!response.ok) {
            throw new Error('Failed to load LLMs settings');
        }
        const settings = await response.json();

        const layaMode = settings.laya_mode || 'off';
        const layaModeInput = document.querySelector(`input[name="laya_mode"][value="${layaMode}"]`);
        if (layaModeInput) layaModeInput.checked = true;

        populateSttOptions(settings);
        const instantDictation = document.getElementById('instant_dictation');
        if (instantDictation) {
            instantDictation.checked = settings.instant_dictation !== undefined ? settings.instant_dictation : true;
        }
        const liveTtsEnabled = document.getElementById('live_tts_enabled');
        if (liveTtsEnabled) {
            liveTtsEnabled.checked = settings.live_tts_enabled === true;
        }

        const llmTypes = LLM_TYPES;
        const optionalTypes = ['workflow', 'computer_use', 'video'];
        const modelLoadTasks = llmTypes.map(async type => {
            const provider = (settings[`${type}_provider`] || '').toLowerCase();
            const model = (settings[`${type}_model`] || '').trim();

            const providerSelect = document.getElementById(`${type}_provider`);
            let effectiveProvider = provider;
            let providerMismatch = false;
            if (providerSelect) {
                providerSelect.value = provider;
                if (providerSelect.value !== provider && providerSelect.options.length) {
                    // For optional types, empty string is valid (inherit/disabled)
                    if (optionalTypes.includes(type) && !provider) {
                        providerSelect.value = '';
                    } else {
                        providerSelect.selectedIndex = 0;
                    }
                    effectiveProvider = providerSelect.value;
                    providerMismatch = Boolean(provider) && (effectiveProvider !== provider);
                }
            }

            const modelSelect = document.getElementById(`${type}_model`);
            if (!effectiveProvider) {
                if (modelSelect) {
                    modelSelect.innerHTML = '<option value="">Disabled (select a provider first)</option>';
                    modelSelect.value = '';
                    modelSelect.disabled = true;
                }
                return;
            }

            await loadLLMModels(type, effectiveProvider, { notifyOnMissingProviderKey: false });

            if (modelSelect) {
                modelSelect.disabled = false;
                let found = false;
                if (model && !providerMismatch) {
                    for (let i = 0; i < modelSelect.options.length; i++) {
                        if (modelSelect.options[i].value === model) {
                            modelSelect.selectedIndex = i;
                            found = true;
                            break;
                        }
                    }
                }
                const looksCloudModel = /^(gpt-|o[1345]-|astra|claude-|gemini-|openai\/|anthropic\/|google\/|deepseek\/)/i.test(model);
                const allowFallbackAppend = Boolean(model)
                    && !providerMismatch
                    && !(effectiveProvider === 'ollama' && looksCloudModel);
                if (!found && allowFallbackAppend) {
                    const option = document.createElement('option');
                    option.value = model;
                    option.textContent = model;
                    modelSelect.appendChild(option);
                    modelSelect.value = model;
                } else if (!found) {
                    modelSelect.value = '';
                }
            }
        });
        await Promise.all(modelLoadTasks);

        await populateProjectCliRoutes(settings);
        await loadLayaStatus();
        updateDownloadButtonVisibility();
        await refreshS2sLocksUi();
        if (opts.forceModelReload && typeof window.showNotification === 'function') {
            window.showNotification('Model catalogs reloaded', 'success');
        }
        await loadLiveSettings();
        console.log('LLMs settings loaded');
    } catch (error) {
        console.error('Error loading LLMs settings:', error);
        showNotification('Failed to load LLMs settings: ' + error.message, 'error');
    } finally {
        if (opts.forceModelReload) {
            const { reloadBtn } = _getLLMActionButtons();
            _setActionBusy(reloadBtn, false, '', 'Reload');
        }
        _llmsSettingsLoaded = true;
    }
}

let _llmsSettingsLoaded = false;
let _llmsAutosaveTimer = null;
function scheduleLLMsAutosave(delayMs) {
    if (!_llmsSettingsLoaded) return;
    if (_llmsAutosaveTimer) clearTimeout(_llmsAutosaveTimer);
    if (!delayMs) {
        saveLLMsSettings({ silent: true });
        return;
    }
    _llmsAutosaveTimer = setTimeout(() => {
        _llmsAutosaveTimer = null;
        saveLLMsSettings({ silent: true });
    }, delayMs);
}

async function refreshS2sLocksUi(explicitModel) {
    if (!window.DecisionsS2S || typeof window.DecisionsS2S.applyS2sLocks !== 'function') {
        return;
    }
    const modelEl = document.getElementById('conversational_model');
    const model = explicitModel !== undefined && explicitModel !== null
        ? explicitModel
        : (modelEl ? modelEl.value : '');
    await window.DecisionsS2S.applyS2sLocks({
        model: model,
        sttSelect: document.getElementById('stt_model'),
        conversationalProvider: document.getElementById('conversational_provider'),
        conversationalModel: modelEl,
        ttsProvider: document.getElementById('tts_provider'),
        openaiTtsModel: document.getElementById('openai_tts_model'),
        voiceProvider: document.getElementById('tts_provider'),
        voiceModel: document.getElementById('tts_voice'),
    });
    // If dropdown is Completions but loaded chat is S2S, re-query without model (chat-scoped)
    if (model && window.DecisionsS2S.fetchS2sLocks) {
        const byModel = await window.DecisionsS2S.fetchS2sLocks(model);
        if (!byModel.s2s_active) {
            await window.DecisionsS2S.applyS2sLocks({
                model: '',
                sttSelect: document.getElementById('stt_model'),
                conversationalProvider: document.getElementById('conversational_provider'),
                conversationalModel: modelEl,
                ttsProvider: document.getElementById('tts_provider'),
                openaiTtsModel: document.getElementById('openai_tts_model'),
                voiceProvider: document.getElementById('tts_provider'),
                voiceModel: document.getElementById('tts_voice'),
            });
        }
    }
}

// Save LLMs settings to backend
async function saveLLMsSettings(opts) {
    opts = opts || {};
    const { saveBtn } = _getLLMActionButtons();
    try {
        _setActionBusy(saveBtn, true, 'Saving...', 'Save');
        if (!opts.silent && typeof window.showNotification === 'function') {
            window.showNotification('Saving LLM settings...', 'info');
        }
        const settings = {
            stt_model: document.getElementById('stt_model').value,
            conversational_provider: document.getElementById('conversational_provider').value,
            conversational_model: document.getElementById('conversational_model').value,
            coding_provider: document.getElementById('coding_provider').value,
            coding_model: document.getElementById('coding_model').value,
            vision_provider: document.getElementById('vision_provider').value,
            vision_model: document.getElementById('vision_model').value,
            image_provider: document.getElementById('image_provider').value,
            image_model: document.getElementById('image_model').value,
            video_provider: document.getElementById('video_provider') ? document.getElementById('video_provider').value : '',
            video_model: document.getElementById('video_model') ? document.getElementById('video_model').value : '',
            computer_use_provider: document.getElementById('computer_use_provider').value,
            computer_use_model: document.getElementById('computer_use_model').value,
            live_provider: (liveCatalog && document.getElementById('live_provider')) ? document.getElementById('live_provider').value : undefined,
            live_model: (liveCatalog && document.getElementById('live_model')) ? document.getElementById('live_model').value : undefined,
            live_tts_enabled: document.getElementById('live_tts_enabled') ? document.getElementById('live_tts_enabled').checked : undefined,
            laya_mode: document.querySelector('input[name="laya_mode"]:checked')?.value || 'off',
            instant_dictation: document.getElementById('instant_dictation') ? document.getElementById('instant_dictation').checked : true
        };

        // Complexity routing (project_cli_*) is saved only by its own "Save routing" button.
        Object.keys(settings).forEach(k => { if (k.indexOf('project_cli_') === 0) delete settings[k]; });
        const response = await fetch('/api/llms', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json'
            },
            body: JSON.stringify(settings)
        });

        if (!response.ok) {
            const error = await response.json();
            throw new Error(error.detail || 'Failed to save LLMs settings');
        }

        const result = await response.json();
        if (!opts.silent && typeof window.showNotification === 'function') {
            window.showNotification('LLMs settings saved', 'success');
        }
        console.log('LLMs settings saved:', result);
    } catch (error) {
        console.error('Error saving LLMs settings:', error);
        if (typeof window.showNotification === 'function') {
            window.showNotification('Failed to save LLMs settings: ' + error.message, 'error');
        } else {
            console.error('Failed to save LLMs settings:', error.message);
        }
    } finally {
        _setActionBusy(saveBtn, false, '', 'Save');
    }
}

async function reloadLLMsSettings() {
    return loadLLMsSettings({ forceModelReload: true });
}

// Load available models for a specific LLM type and provider (API returns [{id, name}])
async function loadLLMModels(type, provider, opts) {
    opts = opts || {};
    var notifyOnMissingProviderKey = !!opts.notifyOnMissingProviderKey;
    const modelSelect = document.getElementById(`${type}_model`);
    if (!modelSelect) return;

    try {
        modelSelect.innerHTML = '<option value="">Loading models...</option>';
        modelSelect.disabled = true;

        const cacheKey = `${String(type || '').toLowerCase()}::${String(provider || '').toLowerCase()}`;
        let request = llmModelRequestCache.get(cacheKey);
        if (!request) {
            request = fetch(`/api/llms/models?type=${encodeURIComponent(type)}&provider=${encodeURIComponent(provider)}`)
                .then(async response => {
                    if (!response.ok) {
                        throw new Error('Failed to load models');
                    }
                    return response.json();
                });
            llmModelRequestCache.set(cacheKey, request);
        }
        const data = await request;
        const models = data.models || [];

        modelSelect.innerHTML = '<option value="">Select model...</option>';

        if (models.length === 0) {
            if (provider === 'ollama') {
                const option = document.createElement('option');
                option.value = '';
                option.textContent = `No ${type} models found in Ollama`;
                option.disabled = true;
                modelSelect.appendChild(option);
            } else if (data.empty_reason === 'missing_key') {
                const option = document.createElement('option');
                option.value = '';
                option.textContent = `Configure ${provider} API key in Third Party Vendors`;
                option.disabled = true;
                modelSelect.appendChild(option);
                if (notifyOnMissingProviderKey) {
                    showNotification(`${provider} API key not configured. Go to Third Party Vendors.`, 'warning');
                }
            } else {
                const option = document.createElement('option');
                option.value = '';
                option.textContent = `No ${type} models available for ${provider}`;
                option.disabled = true;
                modelSelect.appendChild(option);
                if (notifyOnMissingProviderKey) {
                    showNotification(`No ${type} models available for ${provider}.`, 'warning');
                }
            }
        } else {
            models.forEach(m => {
                const option = document.createElement('option');
                option.value = (typeof m === 'object' && m != null && m.id != null) ? m.id : m;
                option.textContent = (typeof m === 'object' && m != null && m.name != null) ? m.name : (m || '');
                modelSelect.appendChild(option);
            });
        }

        console.log(`Loaded ${models.length} models for ${type} (${provider})`);
    } catch (error) {
        console.error(`Error loading models for ${type}:`, error);
        modelSelect.innerHTML = '<option value="">Error loading models</option>';
        showNotification(`Failed to load models: ${error.message}`, 'error');
    } finally {
        modelSelect.disabled = false;
    }
}

// Open Ollama model browser modal (like native OllamaModelBrowserDialog)
let ollamaBrowserCurrentType = 'conversational';
let ollamaBrowserModels = [];

function openOllamaModelBrowser(type) {
    ollamaBrowserCurrentType = type;
    const modal = document.getElementById('ollama_browser_modal');
    if (!modal) return;
    // Update modal title based on type
    const titleEl = document.getElementById('ollama_browser_modal_title');
    if (titleEl) {
        const typeLabels = { conversational: 'Conversational', coding: 'Coding', vision: 'Vision', image: 'Image', workflow: 'Workflow', computer_use: 'Computer Use' };
        titleEl.textContent = 'Download Ollama models — ' + (typeLabels[type] || type);
    }
    modal.classList.remove('hidden');
    modal.setAttribute('aria-hidden', 'false');
    document.getElementById('ollama_browser_search').value = '';
    document.getElementById('ollama_browser_list').innerHTML = '<p class="text-[#9ca3af] text-sm">Loading...</p>';
    var pullStatus = document.getElementById('ollama_browser_pull_status');
    if (pullStatus) pullStatus.classList.add('hidden');
    fetchOllamaLibraryAndRender();
}

function closeOllamaBrowserModal() {
    const modal = document.getElementById('ollama_browser_modal');
    if (!modal) return;
    modal.classList.add('hidden');
    modal.setAttribute('aria-hidden', 'true');
}

async function fetchOllamaLibraryAndRender() {
    try {
        const response = await fetch('/api/ollama/library');
        const data = await response.json();
        ollamaBrowserModels = data.models || [];
        renderOllamaBrowserList(filterModelsByType(ollamaBrowserModels));
    } catch (e) {
        console.error('Failed to load Ollama library:', e);
        document.getElementById('ollama_browser_list').innerHTML = '<p class="text-red-400 text-sm">Failed to load library.</p>';
    }
}

/**
 * Filter models by ollamaBrowserCurrentType based on capabilities from the library scrape.
 * conversational → tools, coding → tools or code, vision → vision, image → show all (no good local option)
 */
function filterModelsByType(models) {
    const type = ollamaBrowserCurrentType;
    if (!type || type === 'image') return models; // image: no good filter, show all
    return models.filter(function (m) {
        const caps = m.capabilities || [];
        if (caps.length === 0) return false; // no capability info — hide from filtered views
        if (type === 'conversational') return caps.indexOf('tools') >= 0;
        if (type === 'coding') return caps.indexOf('tools') >= 0 || caps.indexOf('code') >= 0;
        if (type === 'vision') return caps.indexOf('vision') >= 0;
        return true;
    });
}

function renderOllamaBrowserList(models) {
    const container = document.getElementById('ollama_browser_list');
    if (!container) return;
    if (!models || models.length === 0) {
        container.innerHTML = '<p class="text-[#9ca3af] text-sm">No matching models found. Try Refresh library or a different search.</p>';
        return;
    }
    const capColors = { tools: '#2d5a27', vision: '#4a3080', code: '#806a20', thinking: '#206080', cloud: '#606060', embedding: '#605020' };
    const rows = models.map(function (m) {
        const name = escapeHtml(m.name || '');
        const caps = (m.capabilities || []).map(function (c) {
            var bg = capColors[c] || '#565869';
            return '<span class="px-1.5 py-0.5 rounded text-[10px] text-white" style="background:' + bg + '">' + escapeHtml(c) + '</span>';
        }).join(' ');
        const sizes = m.sizes || [];
        const installedSizes = m.installed_sizes || [];
        const sizeButtons = sizes.map(function (size) {
            const installed = installedSizes.indexOf(size) >= 0;
            const label = installed ? '✓ ' + size : size;
            const cls = installed
                ? 'px-2 py-1 rounded text-xs bg-[#565869] text-[#9ca3af] cursor-not-allowed ollama-size-btn-installed'
                : 'px-2 py-1 rounded text-xs bg-[#2d5a27] hover:bg-[#3d7a37] text-white cursor-pointer ollama-size-btn';
            return '<button type="button" class="' + cls + '" data-model="' + escapeHtml(m.name || '') + '" data-size="' + escapeHtml(size) + '">' + label + '</button>';
        }).join(' ');
        return '<tr class="ollama-model-row"><td class="ollama-model-name">' + name + (caps ? ' ' + caps : '') + '</td><td class="ollama-model-sizes"><div class="flex flex-wrap gap-2">' + sizeButtons + '</div></td></tr>';
    }).join('');
    container.innerHTML = '<div class="ollama-browser-table-wrap"><table class="ollama-browser-table"><thead><tr><th class="text-left py-2 px-3 text-[#9ca3af] font-medium">Model</th><th class="text-left py-2 px-3 text-[#9ca3af] font-medium">Sizes / Download</th></tr></thead><tbody>' + rows + '</tbody></table></div>';
}

function openOllamaDownloadModal(modelName, size) {
    const modal = document.getElementById('ollama_download_modal');
    if (!modal) return;
    document.getElementById('ollama_download_modal_title').textContent = 'Downloading model';
    document.getElementById('ollama_download_modal_model').textContent = modelName + (size ? ' : ' + size : '');
    document.getElementById('ollama_download_modal_progress').classList.remove('hidden');
    document.getElementById('ollama_download_modal_status').textContent = 'Starting download...';
    document.getElementById('ollama_download_modal_done').classList.add('hidden');
    document.getElementById('ollama_download_modal_close').classList.add('hidden');
    document.getElementById('ollama_download_modal_result').textContent = '';
    document.getElementById('ollama_download_modal_result').className = 'text-sm';
    modal.classList.remove('hidden');
    modal.setAttribute('aria-hidden', 'false');
}

function closeOllamaDownloadModal() {
    const modal = document.getElementById('ollama_download_modal');
    if (!modal) return;
    modal.classList.add('hidden');
    modal.setAttribute('aria-hidden', 'true');
}

async function ollamaBrowserPull(modelName, size) {
    openOllamaDownloadModal(modelName, size);
    const statusEl = document.getElementById('ollama_download_modal_status');
    const progressEl = document.getElementById('ollama_download_modal_progress');
    const doneEl = document.getElementById('ollama_download_modal_done');
    const resultEl = document.getElementById('ollama_download_modal_result');
    const closeBtn = document.getElementById('ollama_download_modal_close');
    if (statusEl) statusEl.textContent = 'Downloading ' + modelName + (size ? ':' + size : '') + '...';
    try {
        const body = { model: modelName, size: size || null };
        const response = await fetch('/api/ollama/pull', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body)
        });
        const data = await response.json();
        if (progressEl) progressEl.classList.add('hidden');
        if (doneEl) doneEl.classList.remove('hidden');
        if (closeBtn) closeBtn.classList.remove('hidden');
        if (data.success) {
            if (resultEl) {
                resultEl.textContent = data.message || 'Download complete.';
                resultEl.classList.remove('text-red-400');
                resultEl.classList.add('text-[#10a37f]');
            }
            document.getElementById('ollama_download_modal_title').textContent = 'Download complete';
            await fetch('/api/llms/models/reload', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ provider: 'ollama' })
            });
            await fetchOllamaLibraryAndRender();
            if (ollamaBrowserCurrentType) {
                await loadLLMModels(ollamaBrowserCurrentType, 'ollama');
            }
            setTimeout(closeOllamaDownloadModal, 2000);
        } else {
            if (resultEl) {
                resultEl.textContent = data.message || 'Download failed.';
                resultEl.classList.remove('text-[#10a37f]');
                resultEl.classList.add('text-red-400');
            }
            document.getElementById('ollama_download_modal_title').textContent = 'Download failed';
        }
    } catch (e) {
        if (progressEl) progressEl.classList.add('hidden');
        if (doneEl) doneEl.classList.remove('hidden');
        if (closeBtn) closeBtn.classList.remove('hidden');
        if (resultEl) {
            resultEl.textContent = 'Error: ' + (e.message || 'Request failed');
            resultEl.classList.remove('text-[#10a37f]');
            resultEl.classList.add('text-red-400');
        }
        document.getElementById('ollama_download_modal_title').textContent = 'Download failed';
    }
}

function filterOllamaBrowserList() {
    const q = (document.getElementById('ollama_browser_search') || {}).value || '';
    const term = q.trim().toLowerCase();
    var filtered = filterModelsByType(ollamaBrowserModels);
    if (term) {
        filtered = filtered.filter(function (m) {
            return (m.name || '').toLowerCase().indexOf(term) >= 0;
        });
    }
    renderOllamaBrowserList(filtered);
}

function updateDownloadButtonVisibility() {
    ['conversational', 'coding', 'vision', 'image', 'workflow', 'computer_use'].forEach(function (type) {
        const providerSelect = document.getElementById(type + '_provider');
        const downloadBtn = document.getElementById(type + '_download');
        if (!providerSelect || !downloadBtn) return;
        const provider = (providerSelect.value || '').toLowerCase();
        downloadBtn.style.display = provider === 'ollama' ? '' : 'none';
    });
}

function ensureBenchmarkButtons() {
    // Comparison is launched from the info icon beside the provider select.
}

function ensureBenchmarkModal() {
    if (document.getElementById('llm_benchmark_modal')) return;
    const overlay = document.createElement('div');
    overlay.id = 'llm_benchmark_modal';
    overlay.className = 'llm-benchmark-modal hidden';
    overlay.setAttribute('aria-hidden', 'true');
    overlay.innerHTML = '<div class="llm-benchmark-modal__backdrop" data-benchmark-close="1"></div>' +
        '<div class="llm-benchmark-modal__dialog">' +
        '<div class="llm-benchmark-modal__content" id="llm_benchmark_modal_content"></div>' +
        '</div>';
    document.body.appendChild(overlay);
    overlay.addEventListener('click', function (event) {
        if (event.target && event.target.getAttribute('data-benchmark-close') === '1') {
            closeBenchmarkModal();
        }
        const tabBtn = event.target.closest('[data-benchmark-tab]');
        if (tabBtn && benchmarkModalState) {
            benchmarkModalState.tab = tabBtn.getAttribute('data-benchmark-tab') || 'leaderboard';
            const currentPayload = benchmarkModalState.payload;
            if (currentPayload) renderBenchmarkModal(currentPayload);
            return;
        }
        const sortBtn = event.target.closest('[data-benchmark-sort]');
        if (sortBtn && benchmarkModalState) {
            openBenchmarkModal(benchmarkModalState.type, {
                model: benchmarkModalState.model,
                compareModel: benchmarkModalState.compareModel,
                sort: sortBtn.getAttribute('data-benchmark-sort'),
                tab: benchmarkModalState.tab,
            });
        }
        const leaderboardRow = event.target.closest('[data-benchmark-compare]');
        if (leaderboardRow && benchmarkModalState) {
            const compareProvider = leaderboardRow.getAttribute('data-benchmark-provider') || benchmarkModalState.compareProvider || benchmarkModalState.provider;
            const compareModel = leaderboardRow.getAttribute('data-benchmark-compare') || '';
            setBenchmarkCompareSelection(compareProvider, compareModel);
        }
    });
}

function setBenchmarkCompareSelection(provider, model) {
    if (!benchmarkModalState) return;
    const modalType = benchmarkModalState.type;
    const selectedModel = (model || '').toString();
    const selectedProvider = (provider || '').toString();
    benchmarkModalState.compareProvider = selectedProvider;
    benchmarkModalState.compareModel = selectedModel;
    benchmarkModalState.tab = 'compare';

    const providerSelect = document.getElementById('llm_benchmark_compare_provider');
    const modelSelect = document.getElementById('llm_benchmark_compare_model');
    if (providerSelect) {
        const canSetProvider = setSelectValueIfAvailable(providerSelect, selectedProvider);
        if (canSetProvider) {
            refreshBenchmarkCardProvider('compare', modalType, selectedProvider, selectedModel);
            if (selectedModel) setActiveLeaderboardCompareRow(selectedModel);
            return;
        }
    }
    if (modelSelect && setSelectValueIfAvailable(modelSelect, selectedModel)) {
        refreshBenchmarkCardProfile('compare', modalType, selectedProvider, selectedModel);
        setActiveLeaderboardCompareRow(selectedModel);
        return;
    }

    if (selectedModel) {
        refreshBenchmarkCardProfile('compare', modalType, selectedProvider, selectedModel);
        setActiveLeaderboardCompareRow(selectedModel);
    }
}

function setSelectValueIfAvailable(selectEl, value) {
    if (!selectEl || value === undefined || value === null) return false;
    const stringValue = String(value);
    const matchingOption = Array.prototype.find.call(selectEl.options || [], function (option) {
        return String(option.value) === stringValue;
    });
    if (!matchingOption) return false;
    selectEl.value = stringValue;
    return true;
}

function setActiveLeaderboardCompareRow(compareModel) {
    if (!benchmarkModalState) return;
    const rows = document.querySelectorAll('[data-benchmark-compare]');
    rows.forEach(function (row) {
        row.classList.toggle('is-active', row.getAttribute('data-benchmark-compare') === compareModel);
    });
}

function closeBenchmarkModal() {
    const modal = document.getElementById('llm_benchmark_modal');
    if (!modal) return;
    modal.classList.add('hidden');
    modal.setAttribute('aria-hidden', 'true');
}

function benchmarkSelectOptions(payload, selectedId, fallbackRow) {
    const seen = new Set();
    const items = [];
    (payload.model_options || []).forEach(function (row) {
        if (!row || !row.id || seen.has(row.id)) return;
        seen.add(row.id);
        items.push(row);
    });
    if (fallbackRow && fallbackRow.id && !seen.has(fallbackRow.id)) {
        items.push(fallbackRow);
    }
    return items.map(function (row) {
        const selected = row.id === selectedId ? ' selected' : '';
        return '<option value="' + escapeHtml(row.id) + '"' + selected + '>' + escapeHtml(row.label || row.id) + '</option>';
    }).join('');
}

function benchmarkProviderOptions(type, selectedProvider, payload) {
    const sourceSelect = document.getElementById(type + '_provider');
    const seen = new Set();
    const items = [];
    if (sourceSelect) {
        Array.prototype.forEach.call(sourceSelect.options || [], function (option) {
            const value = option.value || '';
            if (seen.has(value)) return;
            seen.add(value);
            items.push({ id: value, name: option.textContent || value || 'Default' });
        });
    }
    ((payload && payload.provider_options) || []).forEach(function (provider) {
        const value = provider && (provider.id || provider.value || '');
        if (!value || seen.has(value)) return;
        seen.add(value);
        items.push({ id: value, name: provider.name || provider.label || value });
    });
    if (selectedProvider && !seen.has(selectedProvider)) {
        items.push({ id: selectedProvider, name: selectedProvider });
    }
    return items.map(function (provider) {
        const selected = provider.id === selectedProvider ? ' selected' : '';
        return '<option value="' + escapeHtml(provider.id || '') + '"' + selected + '>' + escapeHtml(provider.name || provider.id || '') + '</option>';
    }).join('');
}

async function loadBenchmarkProviderOptions(type) {
    try {
        const needsMedia = type === 'image' || type === 'video';
        const [llmRes, mediaRes] = await Promise.all([
            fetch('/api/llms/available-providers'),
            needsMedia ? fetch('/api/llms/available-media-providers') : Promise.resolve(null)
        ]);
        const llmData = llmRes && llmRes.ok ? await llmRes.json() : { providers: [] };
        const mediaData = mediaRes && mediaRes.ok ? await mediaRes.json() : { providers: [] };
        const baseProviders = llmData.providers || [];
        const mediaProviders = mediaData.providers || [];
        if (type === 'video') return mediaProviders;
        if (type === 'image') {
            const seen = new Set(baseProviders.map(function (provider) { return provider.id; }));
            return baseProviders.concat(mediaProviders.filter(function (provider) { return !seen.has(provider.id); }));
        }
        return baseProviders;
    } catch (error) {
        console.error('Error loading benchmark providers:', error);
        return [];
    }
}

function benchmarkProfileCapabilities(profile) {
    const items = (profile && profile.capabilities) || [];
    if (!items.length) return '<span class="llm-benchmark-card__muted">No extra capability metadata</span>';
    return items.map(function (item) {
        return '<span class="llm-benchmark-card__capability">' + escapeHtml(item) + '</span>';
    }).join('');
}

function benchmarkMetricDisplay(value, suffix) {
    if (value === null || value === undefined || value === '' || value === 0 || value === '0') return '';
    return escapeHtml(String(value)) + (suffix ? escapeHtml(suffix) : '');
}

function benchmarkMetricRows(profile) {
    profile = profile || {};
    const metrics = profile.benchmark_metrics || {};
    const pricing = profile.pricing || {};
    const rows = [
        { label: 'Performance score', value: profile.performance_score },
        { label: 'Value score', value: profile.value_score },
        { label: 'Context window', value: metrics.context_window_label || profile.context_window },
        { label: 'Blended price', value: metrics.blended_price_per_1m || pricing.blended_per_1m, suffix: '/1M' },
        { label: 'Input price', value: metrics.input_price_per_1m || pricing.input_per_1m, suffix: '/1M' },
        { label: 'Output price', value: metrics.output_price_per_1m || pricing.output_per_1m, suffix: '/1M' },
        { label: 'Output speed', value: metrics.output_speed_tps, suffix: ' t/s' },
        { label: 'Latency', value: metrics.latency_first_chunk_s, suffix: ' s' },
        { label: 'Response time', value: metrics.end_to_end_response_s, suffix: ' s' },
        { label: 'Kilo completion', value: metrics.completion_percent, suffix: '%' },
        { label: 'Cost per attempt', value: metrics.cost_per_attempt_usd, suffix: ' USD' },
        { label: 'Intelligence index', value: metrics.intelligence_index },
        { label: 'Benchmark count', value: profile.benchmark_count }
    ];
    return rows.filter(function (row) {
        return !(row.value === null || row.value === undefined || row.value === '' || row.value === 0 || row.value === '0');
    }).map(function (row) {
        return '<div><dt>' + escapeHtml(row.label) + '</dt><dd>' + benchmarkMetricDisplay(row.value, row.suffix || '') + '</dd></div>';
    }).join('');
}

function benchmarkSourcesMarkup(profile) {
    const sources = (profile && profile.benchmark_sources) || [];
    if (!sources.length) return '';
    return '<div class="llm-benchmark-card__sources">' + sources.map(function (source) {
        const href = source.detail_url || source.url || '#';
        const rank = source.rank ? ' · #' + source.rank : '';
        return '<a class="llm-benchmark-card__source" href="' + escapeHtml(href) + '" target="_blank" rel="noreferrer">' +
            escapeHtml(source.label || source.id || 'Source') + escapeHtml(rank) +
            '</a>';
    }).join('') + '</div>';
}

function benchmarkModelOptionsFromCatalog(payload) {
    return ((payload && payload.models) || []).map(function (row) {
        return {
            id: (typeof row === 'object' && row != null && row.id != null) ? row.id : row,
            label: (typeof row === 'object' && row != null && row.name != null) ? row.name : (row || '')
        };
    });
}

function renderBenchmarkCardBody(profile) {
    profile = profile || {};
    const metricRows = benchmarkMetricRows(profile);
    return '<p class="llm-benchmark-card__model-name">' + escapeHtml(profile.model_label || profile.model_id || 'Select a model') + '</p>' +
        '<p class="llm-benchmark-card__provider">' + escapeHtml((profile.provider_label || profile.provider || '').toString()) + '</p>' +
        '<p class="llm-benchmark-card__summary">' + escapeHtml(profile.summary || '') + '</p>' +
        (metricRows ? '<dl class="llm-benchmark-card__stats">' + metricRows + '</dl>' : '') +
        benchmarkSourcesMarkup(profile) +
        '<p class="llm-benchmark-card__use-case"><strong>Best for:</strong> ' + escapeHtml(profile.best_for || 'No recommendation available yet') + '</p>' +
        '<div class="llm-benchmark-card__capabilities"><strong>Tooling:</strong> ' + benchmarkProfileCapabilities(profile) + '</div>' +
        '<p class="llm-benchmark-card__footnote">Released: ' + escapeHtml(profile.released || 'n/a') + ' · Last benchmark: ' + escapeHtml(profile.last_benchmark_date || 'n/a') + '</p>';
}

function renderBenchmarkCard(profile, accentClass, cardKey, type, modelOptionsHtml, providerOptionsHtml) {
    profile = profile || {};
    const providerId = cardKey === 'primary' ? 'llm_benchmark_primary_provider' : 'llm_benchmark_compare_provider';
    const modelId = cardKey === 'primary' ? 'llm_benchmark_primary_model' : 'llm_benchmark_compare_model';
    return '<article class="llm-benchmark-card ' + accentClass + '">' +
        '<div class="llm-benchmark-card__row">' +
        '<div class="llm-benchmark-card__select-stack">' +
        '<label class="llm-benchmark-card__select-label">' +
        '<span>Provider</span>' +
        '<select class="llm-benchmark-card__select" id="' + providerId + '" data-benchmark-card="' + escapeHtml(cardKey) + '" data-benchmark-field="provider">' +
        providerOptionsHtml +
        '</select>' +
        '</label>' +
        '<label class="llm-benchmark-card__select-label">' +
        '<span>Model</span>' +
        '<select class="llm-benchmark-card__select" id="' + modelId + '" data-benchmark-card="' + escapeHtml(cardKey) + '" data-benchmark-field="model">' +
        modelOptionsHtml +
        '</select>' +
        '</label>' +
        '</div>' +
        '</div>' +
        '<div class="llm-benchmark-card__body" data-benchmark-profile-body="' + escapeHtml(cardKey) + '">' +
        renderBenchmarkCardBody(profile) +
        '</div>' +
        '</article>';
}

async function loadBenchmarkModelProfile(type, provider, model) {
    const response = await fetch('/api/llms/model-profile?type=' + encodeURIComponent(type) +
        '&provider=' + encodeURIComponent(provider || '') +
        '&model=' + encodeURIComponent(model || ''));
    const payload = response.ok ? await response.json() : null;
    if (!payload || !payload.profile) throw new Error('Failed to load model profile');
    return payload.profile;
}

async function loadBenchmarkProviderModels(type, provider) {
    const response = await fetch('/api/llms/models?type=' + encodeURIComponent(type) +
        '&provider=' + encodeURIComponent(provider || ''));
    const payload = response.ok ? await response.json() : { models: [] };
    return benchmarkModelOptionsFromCatalog(payload);
}

async function refreshBenchmarkCardProfile(cardKey, type, provider, model) {
    const body = document.querySelector('[data-benchmark-profile-body="' + cardKey + '"]');
    if (!body) return;
    body.classList.add('is-loading');
    try {
        const profile = await loadBenchmarkModelProfile(type, provider, model);
        body.innerHTML = renderBenchmarkCardBody(profile);
        if (benchmarkModalState) {
            if (cardKey === 'primary') {
                benchmarkModalState.primaryProvider = provider;
                benchmarkModalState.provider = provider;
                benchmarkModalState.model = model;
            } else {
                benchmarkModalState.compareProvider = provider;
                benchmarkModalState.compareModel = model;
            }
        }
    } catch (error) {
        console.error('Error loading benchmark profile:', error);
        body.innerHTML = '<p class="llm-benchmark-modal__loading llm-benchmark-modal__loading--error">Failed to load model details.</p>';
    } finally {
        body.classList.remove('is-loading');
    }
}

async function refreshBenchmarkCardProvider(cardKey, type, provider, preferredModel) {
    const modelSelect = document.getElementById(cardKey === 'primary' ? 'llm_benchmark_primary_model' : 'llm_benchmark_compare_model');
    if (!modelSelect) return;
    modelSelect.disabled = true;
    try {
        const normalizedModel = (preferredModel || '').toString();
        const modelOptions = await loadBenchmarkProviderModels(type, provider);
        const fallbackModel = normalizedModel ? { id: normalizedModel, label: normalizedModel } : null;
        modelSelect.innerHTML = benchmarkSelectOptions({ model_options: modelOptions }, normalizedModel, fallbackModel);
        const nextModel = normalizedModel && setSelectValueIfAvailable(modelSelect, normalizedModel)
            ? normalizedModel
            : (modelOptions[0] ? modelOptions[0].id : '');
        if (nextModel) modelSelect.value = nextModel;
        await refreshBenchmarkCardProfile(cardKey, type, provider, nextModel);
        if (cardKey === 'compare') setActiveLeaderboardCompareRow(nextModel);
    } catch (error) {
        console.error('Error loading benchmark models:', error);
        const body = document.querySelector('[data-benchmark-profile-body="' + cardKey + '"]');
        if (body) body.innerHTML = '<p class="llm-benchmark-modal__loading llm-benchmark-modal__loading--error">Failed to load provider models.</p>';
    } finally {
        modelSelect.disabled = false;
    }
}

function renderBenchmarkModal(payload) {
    ensureBenchmarkModal();
    const content = document.getElementById('llm_benchmark_modal_content');
    if (!content) return;
    const selected = payload.selected_model || {};
    const comparison = payload.comparison_model || {};
    const primaryProvider = (benchmarkModalState && benchmarkModalState.primaryProvider) || payload.primary_provider || '';
    const compareProvider = (benchmarkModalState && benchmarkModalState.compareProvider) || payload.compare_provider || '';
    const primaryProfile = payload.primary_profile || {};
    const compareProfile = payload.compare_profile || {};
    const sort = payload.sort || 'performance';
    const activeTab = (benchmarkModalState && benchmarkModalState.tab) || 'leaderboard';
    const optionsHtml = benchmarkSelectOptions(payload, selected.id, { id: primaryProfile.model_id || selected.id, label: primaryProfile.model_label || selected.label });
    const comparePayload = Object.assign({}, payload, { model_options: payload.compare_model_options || [] });
    const compareOptionsHtml = benchmarkSelectOptions(comparePayload, comparison.id, { id: compareProfile.model_id || comparison.id, label: compareProfile.model_label || comparison.label });
    const primaryProviderOptions = benchmarkProviderOptions(payload.type, primaryProvider, payload);
    const compareProviderOptions = benchmarkProviderOptions(payload.type, compareProvider, payload);
    if (payload.refreshing && !(payload.leaderboard || []).length) {
        content.innerHTML = '<div class="llm-benchmark-modal__loading">' +
            '<div class="llm-benchmark-modal__spinner" aria-hidden="true"></div>' +
            '<div>Fetching data from sources, you can close this window and come back in a bit.</div>' +
            '</div>';
        return;
    }
    const leaderboard = (payload.leaderboard || []).map(function (row, index) {
        const active = benchmarkModalState && benchmarkModalState.compareModel === row.id ? ' is-active' : '';
        return '<tr class="llm-benchmark-leaderboard__row' + active + '" data-benchmark-compare="' + escapeHtml(row.id || '') + '" data-benchmark-provider="' + escapeHtml(row.provider || '') + '">' +
            '<td class="llm-benchmark-leaderboard__rank">#' + (index + 1) + '</td>' +
            '<td class="llm-benchmark-leaderboard__model">' + escapeHtml(row.label || row.id || '') + '</td>' +
            '<td class="llm-benchmark-leaderboard__score">' + escapeHtml(row.performance_score != null ? String(row.performance_score) : '—') + '</td>' +
            '<td class="llm-benchmark-leaderboard__score">' + escapeHtml(row.value_score != null ? String(row.value_score) : '—') + '</td>' +
            '</tr>';
    }).join('');
    const refreshBanner = payload.refreshing ? '<div class="llm-benchmark-modal__refreshing">Fetching fresh benchmark data from sources in the background. You can close this window and come back in a bit.</div>' : '';
    content.innerHTML = '<header class="llm-benchmark-modal__header">' +
        '<h3 class="llm-benchmark-modal__title">Benchmark information</h3>' +
        '<button type="button" class="llm-benchmark-modal__close" data-benchmark-close="1">×</button>' +
        '</header>' +
        '<div class="llm-benchmark-modal__tabs">' +
        '<button type="button" class="llm-benchmark-modal__tab' + (activeTab === 'leaderboard' ? ' is-active' : '') + '" data-benchmark-tab="leaderboard">Leaderboard</button>' +
        '<button type="button" class="llm-benchmark-modal__tab' + (activeTab === 'compare' ? ' is-active' : '') + '" data-benchmark-tab="compare">Compare</button>' +
        '</div>' +
        refreshBanner +
        '<section class="llm-benchmark-modal__panel' + (activeTab === 'leaderboard' ? ' is-active' : '') + '">' +
        '<p class="llm-benchmark-modal__helper">Performance is the benchmark score. Value is the score adjusted for cost. Click a row to compare it.</p>' +
        '<aside class="llm-benchmark-modal__leaderboard llm-benchmark-modal__leaderboard--full">' +
        '<table class="llm-benchmark-leaderboard__table">' +
        '<thead><tr>' +
        '<th>#</th>' +
        '<th>Model</th>' +
        '<th><button type="button" class="llm-benchmark-leaderboard__sort-button' + (sort === 'performance' ? ' is-active' : '') + '" data-benchmark-sort="performance">Performance</button></th>' +
        '<th><button type="button" class="llm-benchmark-leaderboard__sort-button' + (sort === 'value' ? ' is-active' : '') + '" data-benchmark-sort="value">Value</button></th>' +
        '</tr></thead>' +
        '<tbody>' + leaderboard + '</tbody>' +
        '</table>' +
        '</aside>' +
        '</section>' +
        '<section class="llm-benchmark-modal__panel' + (activeTab === 'compare' ? ' is-active' : '') + '">' +
        '<div class="llm-benchmark-modal__grid">' +
        '<section class="llm-benchmark-modal__compare-column">' +
        renderBenchmarkCard(primaryProfile, 'llm-benchmark-card--primary', 'primary', payload.type, optionsHtml, primaryProviderOptions) +
        '</section>' +
        '<section class="llm-benchmark-modal__compare-column">' +
        renderBenchmarkCard(compareProfile, 'llm-benchmark-card--comparison', 'compare', payload.type, compareOptionsHtml, compareProviderOptions) +
        '</section>' +
        '</div>' +
        '</section>';
    const modal = document.getElementById('llm_benchmark_modal');
    modal.classList.remove('hidden');
    modal.setAttribute('aria-hidden', 'false');
    const primaryModelSelect = document.getElementById('llm_benchmark_primary_model');
    const compareModelSelect = document.getElementById('llm_benchmark_compare_model');
    const primaryProviderSelect = document.getElementById('llm_benchmark_primary_provider');
    const compareProviderSelect = document.getElementById('llm_benchmark_compare_provider');
    if (primaryModelSelect) {
        primaryModelSelect.addEventListener('change', function () {
            refreshBenchmarkCardProfile(
                'primary',
                payload.type,
                primaryProviderSelect ? primaryProviderSelect.value : primaryProvider,
                this.value
            );
        });
    }
    if (compareModelSelect) {
        compareModelSelect.addEventListener('change', function () {
            refreshBenchmarkCardProfile(
                'compare',
                payload.type,
                compareProviderSelect ? compareProviderSelect.value : compareProvider,
                this.value
            );
        });
    }
    if (primaryProviderSelect) {
        primaryProviderSelect.addEventListener('change', function () {
            refreshBenchmarkCardProvider('primary', payload.type, this.value);
        });
    }
    if (compareProviderSelect) {
        compareProviderSelect.addEventListener('change', function () {
            refreshBenchmarkCardProvider('compare', payload.type, this.value);
        });
    }
}

async function openBenchmarkModal(type, opts) {
    opts = opts || {};
    ensureBenchmarkModal();
    const modal = document.getElementById('llm_benchmark_modal');
    const content = document.getElementById('llm_benchmark_modal_content');
    const providerSelect = document.getElementById(type + '_provider');
    const modelSelect = document.getElementById(type + '_model');
    const model = opts.model || (modelSelect ? modelSelect.value : '');
    const provider = opts.provider || (providerSelect ? providerSelect.value : '');
    const compareProvider = opts.compareProvider || provider;
    const compareModel = opts.compareModel || '';
    const sort = opts.sort || (benchmarkModalState && benchmarkModalState.type === type ? benchmarkModalState.sort : 'performance');
    const tab = opts.tab || (benchmarkModalState && benchmarkModalState.type === type ? benchmarkModalState.tab : 'leaderboard');
    benchmarkModalState = {
        type: type,
        provider: provider,
        primaryProvider: provider,
        compareProvider: compareProvider,
        model: model,
        compareModel: compareModel,
        sort: sort,
        tab: tab,
        payload: null
    };
    modal.classList.remove('hidden');
    modal.setAttribute('aria-hidden', 'false');
    content.innerHTML = '<div class="llm-benchmark-modal__loading">' +
        '<div class="llm-benchmark-modal__spinner" aria-hidden="true"></div>' +
        '<div>Loading benchmark data...</div>' +
        '</div>';
    try {
        const [benchmarkResponse, primaryModelsResponse, compareModelsResponse, primaryProfileResponse, compareProfileResponse, providerOptions] = await Promise.all([
            fetch('/api/llms/benchmark?type=' + encodeURIComponent(type) +
                '&provider=' + encodeURIComponent(provider || '') +
                '&model=' + encodeURIComponent(model || '') +
                '&compare_model=' + encodeURIComponent(compareModel || '') +
                '&sort=' + encodeURIComponent(sort) +
                '&limit=40'),
            fetch('/api/llms/models?type=' + encodeURIComponent(type) +
                '&provider=' + encodeURIComponent(provider || '')),
            fetch('/api/llms/models?type=' + encodeURIComponent(type) +
                '&provider=' + encodeURIComponent(compareProvider || '')),
            fetch('/api/llms/model-profile?type=' + encodeURIComponent(type) +
                '&provider=' + encodeURIComponent(provider || '') +
                '&model=' + encodeURIComponent(model || '')),
            fetch('/api/llms/model-profile?type=' + encodeURIComponent(type) +
                '&provider=' + encodeURIComponent(compareProvider || '') +
                '&model=' + encodeURIComponent(compareModel || '')),
            loadBenchmarkProviderOptions(type)
        ]);
        const payload = benchmarkResponse.ok ? await benchmarkResponse.json() : null;
        const primaryCatalogPayload = primaryModelsResponse.ok ? await primaryModelsResponse.json() : { models: [] };
        const compareCatalogPayload = compareModelsResponse.ok ? await compareModelsResponse.json() : { models: [] };
        const primaryProfilePayload = primaryProfileResponse.ok ? await primaryProfileResponse.json() : { profile: null };
        const compareProfilePayload = compareProfileResponse.ok ? await compareProfileResponse.json() : { profile: null };
        if (!payload) throw new Error('Failed to load benchmark data');
        payload.model_options = benchmarkModelOptionsFromCatalog(primaryCatalogPayload);
        payload.compare_model_options = benchmarkModelOptionsFromCatalog(compareCatalogPayload);
        payload.primary_profile = primaryProfilePayload.profile || payload.selected_model || {};
        payload.compare_profile = compareProfilePayload.profile || payload.comparison_model || {};
        payload.provider_options = providerOptions || [];
        payload.primary_provider = provider;
        payload.compare_provider = compareProvider;
        benchmarkModalState.model = (payload.selected_model || {}).id || model;
        benchmarkModalState.compareModel = (payload.comparison_model || {}).id || compareModel;
        benchmarkModalState.primaryProvider = provider;
        benchmarkModalState.compareProvider = compareProvider;
        benchmarkModalState.sort = payload.sort || sort;
        benchmarkModalState.payload = payload;
        renderBenchmarkModal(payload);
    } catch (error) {
        console.error('Error loading benchmark modal:', error);
        content.innerHTML = '<div class="llm-benchmark-modal__loading llm-benchmark-modal__loading--error">Failed to load benchmark data.</div>';
    }
}

function initOllamaBrowserModal() {
    const modal = document.getElementById('ollama_browser_modal');
    if (!modal) return;
    document.getElementById('ollama_browser_modal_close').addEventListener('click', closeOllamaBrowserModal);
    const downloadModalClose = document.getElementById('ollama_download_modal_close');
    const downloadModalBackdrop = document.querySelector('.ollama_download_modal_backdrop');
    if (downloadModalClose) downloadModalClose.addEventListener('click', closeOllamaDownloadModal);
    document.getElementById('ollama_browser_refresh').addEventListener('click', function () {
        fetch('/api/ollama/refresh-library', { method: 'POST' }).then(function (r) { return r.json(); }).then(function (data) {
            if (data.success) {
                showNotification('Library refreshed', 'success');
                fetchOllamaLibraryAndRender();
            } else {
                showNotification(data.message || 'Refresh failed', 'error');
            }
        }).catch(function (e) {
            showNotification('Refresh failed: ' + (e.message || ''), 'error');
        });
    });
    document.getElementById('ollama_browser_search').addEventListener('input', filterOllamaBrowserList);
    document.getElementById('ollama_browser_list').addEventListener('click', function (e) {
        const btn = e.target.closest('.ollama-size-btn');
        if (!btn) return;
        const model = btn.getAttribute('data-model');
        const size = btn.getAttribute('data-size');
        if (model) ollamaBrowserPull(model, size || null);
    });
}

function initLLMEnhancements() {
    initLLMSubtabs();
    ensureProviderStatusPills();
    ensureProjectCliStatusPills();
    ensureBenchmarkButtons();
    ensureBenchmarkModal();
    initLayaControls();
    const { saveBtn } = _getLLMActionButtons();
    if (saveBtn && saveBtn.id === 'llms_inline_save' && saveBtn.dataset.bound !== '1') {
        saveBtn.dataset.bound = '1';
        saveBtn.addEventListener('click', function () {
            saveLLMsSettings();
        });
    }
}

async function loadLayaStatus() {
    const statusEl = document.getElementById('laya_status');
    if (!statusEl) return;
    try {
        const response = await fetch('/api/llms/laya/status');
        if (!response.ok) throw new Error('Status check failed');
        const status = await response.json();
        statusEl.textContent = status.installed
            ? `Installed ${status.version} · ${String(status.device || '').toUpperCase()} · ${status.mode === 'off' ? 'off' : status.connected ? 'connected' : 'ready'}`
            : 'Not installed';
        statusEl.className = status.installed
            ? 'rounded-full border border-[#166534] bg-[#12352d] px-3 py-1 text-xs text-[#86efac]'
            : 'rounded-full border border-[#854d0e] bg-[#352d12] px-3 py-1 text-xs text-[#fde68a]';
        document.querySelectorAll('input[name="laya_mode"]').forEach(function (input) {
            input.disabled = !status.installed && input.value !== 'off';
        });
        ['laya_update', 'laya_test', 'laya_remove'].forEach(function (id) {
            const button = document.getElementById(id);
            if (button) button.disabled = !status.installed;
        });
        const selected = document.querySelector(`input[name="laya_mode"][value="${status.mode || 'off'}"]`);
        if (selected) selected.checked = true;
    } catch (error) {
        statusEl.textContent = error.message;
    }
}

async function runLayaAction(action, button) {
    if (action === 'remove') {
        if (!window.DecisionsAPI || typeof window.DecisionsAPI.confirm !== 'function') {
            if (typeof window.showNotification === 'function') {
                window.showNotification('The confirmation dialog is unavailable. Reload the page and try again.', 'error');
            }
            return;
        }
        const confirmed = await window.DecisionsAPI.confirm({
            title: 'Remove Laya',
            message: 'Remove the dedicated Laya environment and disable Laya routing?',
            confirmLabel: 'Remove',
            danger: true,
        });
        if (!confirmed) return;
    }
    const resultEl = document.getElementById('laya_test_result');
    const original = button.textContent;
    button.disabled = true;
    button.textContent = action === 'test' ? 'Testing...' : 'Working...';
    if (resultEl) resultEl.textContent = action === 'test' ? 'Starting Laya and checking MCP tools...' : '';
    try {
        const response = await fetch('/api/llms/laya/action', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ action: action })
        });
        const payload = await response.json();
        if (!response.ok) throw new Error(payload.detail || 'Laya action failed');
        if (resultEl) {
            if (action === 'test') {
                const result = payload.result || {};
                const assessment = result.assessment || {};
                resultEl.textContent = `${(result.tools || []).length} MCP tools found. Test route: ${assessment.complexity || 'unknown'} (${Math.round((assessment.confidence || 0) * 100)}% minimum confidence).`;
            } else {
                resultEl.textContent = action === 'remove' ? 'Laya removed.' : 'Laya is ready.';
            }
        }
        await loadLayaStatus();
    } catch (error) {
        if (resultEl) resultEl.textContent = error.message;
    } finally {
        button.disabled = false;
        button.textContent = original;
    }
}

function initLayaControls() {
    ['install', 'update', 'test', 'remove'].forEach(function (action) {
        const button = document.getElementById(`laya_${action}`);
        if (!button || button.dataset.bound === '1') return;
        button.dataset.bound = '1';
        button.addEventListener('click', function () { runLayaAction(action, button); });
    });
}

function setActiveLLMSubtab(tabName) {
    activeLlmSubtab = tabName || 'speech';
    document.querySelectorAll('[data-llm-subtab]').forEach(function (button) {
        const isActive = button.getAttribute('data-llm-subtab') === activeLlmSubtab;
        button.classList.toggle('is-active', isActive);
        button.setAttribute('aria-selected', isActive ? 'true' : 'false');
    });
    document.querySelectorAll('[data-llm-panel]').forEach(function (panel) {
        panel.classList.toggle('is-active', panel.getAttribute('data-llm-panel') === activeLlmSubtab);
    });
}

function initLLMSubtabs() {
    const buttons = document.querySelectorAll('[data-llm-subtab]');
    if (!buttons.length) return;
    buttons.forEach(function (button) {
        if (button.dataset.llmTabBound === '1') return;
        button.dataset.llmTabBound = '1';
        button.addEventListener('click', function () {
            setActiveLLMSubtab(button.getAttribute('data-llm-subtab') || 'speech');
        });
    });
    setActiveLLMSubtab(activeLlmSubtab);
}

// Initialize LLMs settings when DOM is loaded
if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', function() {
        if (document.getElementById('tab-llms')) {
            initLLMEnhancements();
            loadLLMsSettings();
            updateDownloadButtonVisibility();
            initOllamaBrowserModal();

            const llmTypes = LLM_TYPES;
            llmTypes.forEach(type => {
                const providerSelect = document.getElementById(`${type}_provider`);
                if (providerSelect) {
                    providerSelect.addEventListener('change', function() {
                        if (this.value) {
                            loadLLMModels(type, this.value, { notifyOnMissingProviderKey: true });
                        } else {
                            // Empty provider — clear and disable model dropdown
                            const modelSelect = document.getElementById(`${type}_model`);
                            if (modelSelect) {
                                modelSelect.innerHTML = '<option value="">Disabled (select a provider first)</option>';
                                modelSelect.value = '';
                                modelSelect.disabled = true;
                            }
                        }
                        updateDownloadButtonVisibility();
                    });
                }

                const modelSelect = document.getElementById(`${type}_model`);
                if (modelSelect && type === 'conversational') {
                    modelSelect.addEventListener('change', function() {
                        refreshS2sLocksUi(this.value);
                    });
                }

                const downloadBtn = document.getElementById(`${type}_download`);
                if (downloadBtn) {
                    downloadBtn.addEventListener('click', function() {
                        openOllamaModelBrowser(type);
                    });
                }
            });
            bindProjectCliRouteControls();
        }
    });
} else {
    if (document.getElementById('tab-llms')) {
        initLLMEnhancements();
        loadLLMsSettings();
        updateDownloadButtonVisibility();
        initOllamaBrowserModal();

        const llmTypes = LLM_TYPES;
        llmTypes.forEach(type => {
            const providerSelect = document.getElementById(`${type}_provider`);
            if (providerSelect) {
                providerSelect.addEventListener('change', async function() {
                    if (this.value) {
                        await loadLLMModels(type, this.value, { notifyOnMissingProviderKey: true });
                    } else {
                        const modelSelect = document.getElementById(`${type}_model`);
                        if (modelSelect) {
                            modelSelect.innerHTML = '<option value="">Disabled (select a provider first)</option>';
                            modelSelect.value = '';
                            modelSelect.disabled = true;
                        }
                    }
                    updateDownloadButtonVisibility();
                    scheduleLLMsAutosave(0);
                });
            }

            const modelSelect = document.getElementById(`${type}_model`);
            if (modelSelect) {
                modelSelect.addEventListener('change', function() {
                    if (type === 'conversational') {
                        refreshS2sLocksUi(this.value);
                    }
                    scheduleLLMsAutosave(0);
                });
            }

            const downloadBtn = document.getElementById(`${type}_download`);
            if (downloadBtn) {
                downloadBtn.addEventListener('click', function() {
                    openOllamaModelBrowser(type);
                });
            }
        });
        ['stt_model', 'instant_dictation', 'live_provider', 'live_model', 'live_tts_enabled'].forEach(id => {
            const el = document.getElementById(id);
            if (el) el.addEventListener('change', () => scheduleLLMsAutosave(0));
        });
        bindProjectCliRouteControls();
    }
}

// Export functions for use in other files
window.loadLLMsSettings = loadLLMsSettings;
window.reloadLLMsSettings = reloadLLMsSettings;
window.refreshS2sLocksUi = refreshS2sLocksUi;
window.openLLMBenchmarkModal = function (type, opts) {
    if (window.DecisionsLLMPicker && typeof window.DecisionsLLMPicker.openBenchmarkModal === 'function') {
        return window.DecisionsLLMPicker.openBenchmarkModal(type, opts);
    }
    return openBenchmarkModal(type, opts);
};

// Auto-refresh provider dropdowns when third-party keys are saved (same page)
window.addEventListener('thirdparty-providers-changed', function() {
    console.log('Third-party providers changed — refreshing LLM provider dropdowns');
    loadLLMsSettings();
});

// Same-origin tabs: Ticket Boards global save POSTs /api/llms — reload this tab when that happens
(function initLlmsBroadcastSync() {
    if (typeof BroadcastChannel === 'undefined') return;
    try {
        var bc = new BroadcastChannel('decisions_llms_settings_sync');
        bc.onmessage = function () {
            if (document.getElementById('tab-llms')) loadLLMsSettings();
        };
        window._decisionsLlmsSyncBc = bc;
    } catch (e) {}
})();

window.addEventListener('pageshow', function (ev) {
    if (!ev.persisted || !document.getElementById('tab-llms')) return;
    var panel = document.getElementById('tab-llms');
    if (panel && panel.classList.contains('active-tab-panel')) loadLLMsSettings();
});

window.addEventListener('open-llm-benchmark', function (event) {
    if (window.DecisionsLLMPicker && typeof window.DecisionsLLMPicker.openBenchmarkModal === 'function') {
        return; // handled centrally by shared llm_picker.js
    }
    const type = event && event.detail ? event.detail.type : '';
    if (!type) return;
    openBenchmarkModal(type, {
        provider: event.detail.provider || '',
        model: event.detail.model || '',
        compareProvider: event.detail.compareProvider || '',
        compareModel: event.detail.compareModel || ''
    });
});

window.saveLLMsSettings = saveLLMsSettings;

// automodel 2026-10-22: global CLI harness + model default for automations.
// Reuses /api/projects/cli-backends + /api/projects/cli-models and readable names from model_variant.js.
let automationCliModelNamer = null;
async function automationCliNamer() {
    if (!automationCliModelNamer) {
        try {
            const mod = await import('/static/shared/model_variant.js?v=20261022-automodel');
            automationCliModelNamer = (row) => mod.shortModelName(row.id || '', mod.displayModelName(row.name || '')) || row.name || row.id;
        } catch (_) {
            automationCliModelNamer = (row) => row.name || row.id;
        }
    }
    return automationCliModelNamer;
}

async function loadAutomationCliModels(backend, selectedModel, selectedProvider) {
    const sel = document.getElementById('automation_cli_model');
    if (!sel) return;
    if (!backend) {
        sel.innerHTML = '<option value="">&mdash;</option>';
        sel.disabled = true;
        return;
    }
    sel.innerHTML = '<option value="">Loading models...</option>';
    sel.disabled = true;
    let data = { models: [] };
    try {
        const cacheKey = String(backend || '').trim().toLowerCase();
        let req = projectCliModelRequestCache.get(cacheKey);
        if (!req) {
            req = fetch(`/api/projects/cli-models?backend_id=${encodeURIComponent(backend)}`)
                .then(async (res) => (res.ok ? res.json() : { models: [], recommended_model: { id: 'auto' } }))
                .catch(() => ({ models: [], recommended_model: { id: 'auto' } }));
            projectCliModelRequestCache.set(cacheKey, req);
        }
        data = await req;
    } catch (_) { /* keep Auto only */ }
    const nameOf = await automationCliNamer();
    sel.innerHTML = '';
    const auto = document.createElement('option');
    auto.value = 'auto';
    auto.textContent = (data.supports_model_picker === false || data.backend_kind === 'ide') ? 'Model chosen inside the IDE' : 'Auto';
    sel.appendChild(auto);
    (data.models || []).forEach((m) => {
        const row = (m && typeof m === 'object') ? m : { id: String(m || ''), name: String(m || '') };
        if (!row.id) return;
        const opt = document.createElement('option');
        opt.value = row.id;
        opt.dataset.provider = String(row.provider || '').toLowerCase();
        opt.textContent = nameOf(row) + (row.provider ? ` · ${row.provider}` : '');
        opt.title = row.id;
        sel.appendChild(opt);
    });
    if (selectedModel && !Array.prototype.some.call(sel.options, (o) => o.value === selectedModel)) {
        const opt = document.createElement('option');
        opt.value = selectedModel;
        opt.dataset.provider = selectedProvider || '';
        opt.textContent = selectedModel;
        sel.appendChild(opt);
    }
    sel.value = selectedModel || 'auto';
    sel.disabled = false;
}

async function loadAutomationCliDefault() {
    const backendSel = document.getElementById('automation_cli_backend');
    if (!backendSel) return;
    try {
        // harnesssrc: installed harnesses only, from the shared source (static/shared/harnesses.js).
        const harnessMod = await import('/static/shared/harnesses.js?v=20261022-harnesssrc');
        const installed = await harnessMod.loadInstalledHarnesses();
        const res = await fetch('/api/automations/model-defaults');
        const current = res.ok ? await res.json() : {};
        backendSel.innerHTML = harnessMod.harnessSelectOptions(installed, current.backend || '', { leading: '<option value="">Use Complexity routing</option>', escape: escapeHtml });
        backendSel.value = current.backend || '';
        await loadAutomationCliModels(backendSel.value, current.model || '', current.model_provider || '');
        if (backendSel.dataset.bound !== '1') {
            backendSel.dataset.bound = '1';
            backendSel.addEventListener('change', async () => {
                await loadAutomationCliModels(backendSel.value, 'auto', '');
                await saveAutomationCliDefault({ silent: true });
            });
            const modelSel = document.getElementById('automation_cli_model');
            if (modelSel) {
                modelSel.addEventListener('change', () => saveAutomationCliDefault({ silent: true }));
            }
        }
    } catch (e) {
        console.error('Error loading automation CLI default:', e);
    }
}

async function saveAutomationCliDefault(opts) {
    opts = opts || {};
    const backend = document.getElementById('automation_cli_backend')?.value || '';
    const modelSel = document.getElementById('automation_cli_model');
    const opt = modelSel && modelSel.selectedOptions ? modelSel.selectedOptions[0] : null;
    const status = document.getElementById('automation_cli_status');
    try {
        const res = await fetch('/api/automations/model-defaults', {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ backend, model: backend ? (modelSel?.value || 'auto') : '', model_provider: backend ? (opt?.dataset.provider || '') : '' }),
        });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        if (status) status.textContent = backend ? 'Saved. Automations without an override use this.' : 'Saved. Automations use Complexity routing.';
        if (!opts.silent && typeof window.showNotification === 'function') window.showNotification('Automation default saved', 'success');
    } catch (e) {
        if (status) status.textContent = `Could not save: ${e.message}`;
    }
}

if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', loadAutomationCliDefault);
} else {
    loadAutomationCliDefault();
}

// ---------------------------------------------------------------------------
// Decisions Live provider/model (LLMs > Computer Use / Live)
// ---------------------------------------------------------------------------
let liveCatalog = null;

function fillLiveModelOptions(provider, selectedModel) {
    const modelSelect = document.getElementById('live_model');
    if (!modelSelect || !liveCatalog) return;
    const rows = (liveCatalog.models || []).filter(function (m) { return m.provider === provider; });
    modelSelect.innerHTML = '';
    rows.forEach(function (m) {
        const opt = document.createElement('option');
        opt.value = m.model;
        opt.textContent = m.label;
        modelSelect.appendChild(opt);
    });
    if (selectedModel && rows.some(function (m) { return m.model === selectedModel; })) {
        modelSelect.value = selectedModel;
    } else if (rows.length) {
        modelSelect.selectedIndex = 0;
    }
    modelSelect.disabled = rows.length === 0;
    updateLiveKeyNotice();
}

function updateLiveKeyNotice() {
    const notice = document.getElementById('live_key_notice');
    const providerSelect = document.getElementById('live_provider');
    if (!notice || !providerSelect || !liveCatalog) return;
    const prov = (liveCatalog.providers || []).find(function (p) { return p.id === providerSelect.value; });
    if (prov && !prov.configured) {
        notice.textContent = prov.name + ' API key is not configured. Add it in Providers.';
        notice.hidden = false;
    } else if (!(liveCatalog.providers || []).some(function (p) { return p.configured; })) {
        notice.textContent = 'No Live provider API key is configured. Add a Gemini, OpenRouter, or OpenAI key in Providers.';
        notice.hidden = false;
    } else {
        notice.textContent = '';
        notice.hidden = true;
    }
}

async function loadLiveSettings() {
    const providerSelect = document.getElementById('live_provider');
    if (!providerSelect) return;
    try {
        const response = await fetch('/api/llms/live-models');
        if (!response.ok) throw new Error('Failed to load Live models');
        liveCatalog = await response.json();
        providerSelect.innerHTML = '';
        (liveCatalog.providers || []).forEach(function (p) {
            const opt = document.createElement('option');
            opt.value = p.id;
            opt.textContent = p.configured ? p.name : p.name + ' (key missing)';
            providerSelect.appendChild(opt);
        });
        const provider = liveCatalog.live_provider || liveCatalog.live_effective_provider || '';
        if (provider) providerSelect.value = provider;
        fillLiveModelOptions(providerSelect.value, liveCatalog.live_model || liveCatalog.live_effective_model || '');
        if (providerSelect.dataset.liveBound !== '1') {
            providerSelect.dataset.liveBound = '1';
            providerSelect.addEventListener('change', function () {
                fillLiveModelOptions(this.value, '');
            });
        }
    } catch (error) {
        console.error('Error loading Live settings:', error);
    }
}

function applyLLMSubtabFromUrl() {
    try {
        const params = new URLSearchParams(window.location.search || '');
        let sub = (params.get('llm_subtab') || '').toLowerCase();
        if (sub === 'coding') sub = 'workflow';
        if (sub === 'live') sub = 'computer_use';
        if (sub && document.querySelector('[data-llm-subtab="' + sub + '"]')) {
            setActiveLLMSubtab(sub);
        }
    } catch (e) { /* ignore */ }
}

if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', function () {
        if (document.getElementById('tab-llms')) {
            if (!document.getElementById('basejump_section_root')) {
                loadLiveSettings();
            }
            applyLLMSubtabFromUrl();
        }
    });
} else if (document.getElementById('tab-llms')) {
    if (!document.getElementById('basejump_section_root')) {
        loadLiveSettings();
    }
    applyLLMSubtabFromUrl();
}
