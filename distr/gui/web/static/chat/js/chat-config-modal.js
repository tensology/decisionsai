// Voice sample playback — shared by new-chat modal, empty state, and Configure agent dialog.
const _CHAT_VOICE_CONTEXTS = {
    emptyState: { prefix: 'emptyState', providerId: 'emptyStateVoiceProvider', modelId: 'emptyStateVoiceModel' },
    modal: { prefix: 'modal', providerId: 'voiceProvider', modelId: 'voiceModel' },
    chatConfig: { prefix: 'chatConfig', providerId: 'chatConfigVoiceProvider', modelId: 'chatConfigVoiceModel' },
};
const _chatVoicePlaybackByContext = {};

function getChatVoiceContextMeta(context) {
    return _CHAT_VOICE_CONTEXTS[context] || null;
}

function getChatVoiceProviderEl(context) {
    const meta = getChatVoiceContextMeta(context);
    return meta ? document.getElementById(meta.providerId) : null;
}

function getChatVoiceModelEl(context) {
    const meta = getChatVoiceContextMeta(context);
    return meta ? document.getElementById(meta.modelId) : null;
}

async function reloadChatVoiceModels(context, provider, preferredVoice) {
    const modelEl = getChatVoiceModelEl(context);
    if (!modelEl) return;
    if (context === 'emptyState') {
        await loadEmptyStateVoiceModels(provider);
        if (preferredVoice) selectVoiceModelOption(modelEl, preferredVoice);
        return;
    }
    if (context === 'modal') {
        await loadVoiceModels(provider);
        if (preferredVoice) selectVoiceModelOption(modelEl, preferredVoice);
        return;
    }
    await loadVoiceModelsInto(modelEl, provider, preferredVoice);
}

function setChatVoicePlayUI(context, state) {
    const meta = getChatVoiceContextMeta(context);
    if (!meta) return;
    const prefix = meta.prefix;
    const playIcon = document.getElementById(prefix + '_play_icon');
    const stopIcon = document.getElementById(prefix + '_stop_icon');
    const spinner = document.getElementById(prefix + '_play_spinner');
    const btn = document.getElementById(prefix + 'PlayVoiceBtn');
    if (playIcon) playIcon.style.display = state === 'idle' ? '' : 'none';
    if (stopIcon) stopIcon.style.display = state === 'playing' ? '' : 'none';
    if (spinner) spinner.style.display = state === 'loading' ? '' : 'none';
    if (btn) btn.disabled = (state === 'loading');
}

function stopVoiceForContext(context) {
    const slot = _chatVoicePlaybackByContext[context] || {};
    slot.loading = false;
    if (slot.audio) {
        slot.audio.pause();
        slot.audio.currentTime = 0;
        slot.audio = null;
    }
    _chatVoicePlaybackByContext[context] = slot;
    setChatVoicePlayUI(context, 'idle');
}

function stopAllChatVoicePreviews(exceptContext) {
    Object.keys(_CHAT_VOICE_CONTEXTS).forEach((ctx) => {
        if (ctx !== exceptContext) stopVoiceForContext(ctx);
    });
}

async function playVoiceForContext(context) {
    const slot = _chatVoicePlaybackByContext[context] || {};
    if (slot.loading) return;
    if (slot.audio && !slot.audio.paused) {
        stopVoiceForContext(context);
        return;
    }
    const providerEl = getChatVoiceProviderEl(context);
    const modelEl = getChatVoiceModelEl(context);
    const provider = (providerEl?.value || '').trim();
    const voice = (modelEl?.value || '').trim();
    if (!provider || !voice) return;
    const voiceName = modelEl?.options[modelEl.selectedIndex] ? modelEl.options[modelEl.selectedIndex].text : voice;

    stopAllChatVoicePreviews(context);
    stopVoiceForContext(context);
    slot.loading = true;
    _chatVoicePlaybackByContext[context] = slot;
    setChatVoicePlayUI(context, 'loading');

    try {
        const headers = { 'Content-Type': 'application/json' };
        const token = typeof window !== 'undefined' && window.DECISIONSAI_INTERNAL_API_TOKEN;
        if (token) headers['X-DecisionsAI-Internal-Token'] = token;
        const response = await fetch('/api/play-voice?_=' + Date.now(), {
            method: 'POST',
            cache: 'no-store',
            headers,
            body: JSON.stringify({ provider, voice, speed: 1.0, voice_name: voiceName })
        });
        if (!response.ok) {
            const err = await response.json().catch(() => ({}));
            throw new Error(err.error || err.detail || 'Failed to generate voice sample');
        }
        const contentType = (response.headers.get('content-type') || '').toLowerCase();
        if (contentType.indexOf('audio') === -1 && contentType.indexOf('mpeg') === -1) {
            const text = await response.text();
            console.error('Play-voice returned non-audio:', contentType, text.slice(0, 200));
            throw new Error('Server returned non-audio. Check console.');
        }
        const blob = await response.blob();
        if (blob.size === 0) throw new Error('Server returned empty audio.');
        const url = URL.createObjectURL(blob);
        const audio = new Audio(url);
        slot.audio = audio;
        slot.loading = false;
        _chatVoicePlaybackByContext[context] = slot;
        audio.onended = function() {
            URL.revokeObjectURL(url);
            stopVoiceForContext(context);
        };
        audio.onerror = function() {
            URL.revokeObjectURL(url);
            stopVoiceForContext(context);
            alert('Audio playback failed');
        };
        setChatVoicePlayUI(context, 'playing');
        audio.play().catch((err) => {
            console.error('Voice preview play() failed:', err);
            URL.revokeObjectURL(url);
            stopVoiceForContext(context);
            alert('Audio playback failed: ' + ((err && err.message) || 'Unknown browser error'));
        });
    } catch (e) {
        console.error('Error playing voice:', e);
        alert('Failed to play voice: ' + (e.message || 'Please try again.'));
        stopVoiceForContext(context);
    }
}

// Load voice options — registry voices first (same as Settings → General), then /api/voices fallback.
async function loadVoiceModels(provider) {
    await loadVoiceModelsInto(voiceModelSelect, provider);
}

function selectVoiceModelOption(modelSelectEl, preferredVoice) {
    if (!modelSelectEl) return;
    const preferred = (preferredVoice || modelSelectEl.value || '').trim();
    if (preferred && Array.from(modelSelectEl.options).some(o => o.value === preferred)) {
        modelSelectEl.value = preferred;
        return;
    }
    const first = Array.from(modelSelectEl.options).find(o => (o.value || '').trim());
    if (first) modelSelectEl.value = first.value;
}

async function loadVoiceModelsInto(modelSelectEl, provider, preferredVoice) {
    if (!modelSelectEl) return;
    await _ensureTTSProviders();
    if (!provider) {
        modelSelectEl.innerHTML = '<option value="">Select provider</option>';
        return;
    }
    const prov = _ttsProviders && _ttsProviders.find(p => p.id === provider);
    if (prov && Array.isArray(prov.voices) && prov.voices.length) {
        populateChatVoiceModelSelectForEl(modelSelectEl, provider);
        selectVoiceModelOption(modelSelectEl, preferredVoice);
        return;
    }
    modelSelectEl.innerHTML = '<option value="">Loading…</option>';
    try {
        const response = await fetch(`/api/voices/${encodeURIComponent(provider)}`);
        const data = await response.json();
        const voices = Array.isArray(data) ? data : (data.voices || data.chats || []);
        if (voices.length) {
            modelSelectEl.innerHTML = voices.map(chatVoiceOptionHtml).join('');
            selectVoiceModelOption(modelSelectEl, preferredVoice);
        } else {
            modelSelectEl.innerHTML = '<option value="">No voices available</option>';
        }
    } catch (e) {
        console.error('Error loading voice models:', e);
        modelSelectEl.innerHTML = '<option value="">Error loading</option>';
    }
}

// Load default settings: LLM = conversational (Settings > LLMs), Voice = general (Settings > General)
async function loadDefaultSettings() {
    try {
        await _ensureTTSProviders();
        const [providersRes, modelsRes, generalRes] = await Promise.all([
            fetch('/api/llms/available-providers'),
            fetch(`${API_BASE}/models`),
            fetch('/api/general')
        ]);
        const providersData = providersRes.ok ? await providersRes.json() : { providers: [] };
        const modelsData = modelsRes.ok ? await modelsRes.json() : {};
        const generalData = generalRes.ok ? await generalRes.json() : {};

        const providers = providersData.providers || [];
        llmProviderSelect.innerHTML = providers.length
            ? providers.map(p => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.name)}</option>`).join('')
            : '<option value="">No providers configured</option>';

        const preferredProvider = (modelsData.provider || 'ollama').toLowerCase();
        const hasPreferred = providers.some(p => p.id === preferredProvider);
        const llmProvider = hasPreferred ? preferredProvider : (providers[0] ? providers[0].id : '');
        if (llmProvider) {
            llmProviderSelect.value = llmProvider;
            await loadLlmModels(llmProvider);
            const defaultModel = (modelsData.model || '').trim();
            if (defaultModel) {
                keepSavedModelOption(llmModelSelect, defaultModel);
            } else if (llmModelSelect.options[0] && llmModelSelect.options[0].value) {
                llmModelSelect.selectedIndex = 0;
            }
        }

        if (voiceProviderSelect) {
            populateChatVoiceProviderSelect(voiceProviderSelect);
            const vpResolved = resolvedVoiceProviderForChat(generalData);
            const vpOpts = [...voiceProviderSelect.options].map(o => o.value);
            if (vpOpts.includes(vpResolved)) {
                voiceProviderSelect.value = vpResolved;
            } else if (voiceProviderSelect.options[0] && voiceProviderSelect.options[0].value) {
                voiceProviderSelect.selectedIndex = 0;
            }
            await loadVoiceModels(voiceProviderSelect.value);
            const voiceKey = getVoiceSettingsKey(voiceProviderSelect.value);
            const defaultVoice = (generalData[voiceKey] || '').trim();
            if (voiceModelSelect && defaultVoice && voiceModelSelect.options.length) {
                const opt = Array.from(voiceModelSelect.options).find(o => o.value === defaultVoice);
                if (opt) voiceModelSelect.value = defaultVoice;
                else if (voiceModelSelect.options[0] && voiceModelSelect.options[0].value) voiceModelSelect.selectedIndex = 0;
            } else if (voiceModelSelect && voiceModelSelect.options[0] && voiceModelSelect.options[0].value) {
                voiceModelSelect.selectedIndex = 0;
            }
            if (typeof updateChatVoiceButtons === 'function') updateChatVoiceButtons('modal');
        }
        // Ordinary TTS voice loading above may overwrite the Realtime list.
        // Apply the model-dependent voice set last.
        await applyChatS2sLocksForModelSelect(llmModelSelect);
    } catch (error) {
        console.error('Error loading default settings:', error);
    }
}

// Show/Hide Modal
async function showNewChatModal() {
    document.getElementById('createAgentError').hidden = true;
    selectChatConfigTab(document.getElementById('createAgentMainTab'));
    newChatModal.style.display = 'flex';
    document.body.classList.add('agent-modal-open');
    _agentModalUserMoved = false;
    modalClose.focus();
    // Always reload Settings defaults so the model pick is not a stale first-open value.
    _agentModalInitialized = false;
    // Show loader, hide form
    const modalLoader = document.getElementById('modalLoader');
    const modalForm = document.getElementById('modalFormContent');
    if (modalLoader) modalLoader.style.display = '';
    if (modalForm) modalForm.style.display = 'none';
    _modalSkinSelection = null;
    const background = document.getElementById('modalOracleBackground');
    background.disabled = true;
    background.parentElement.hidden = true;
    document.getElementById('modalSkinGrid').replaceChildren();
    // Disable create button if agent is currently streaming a response
    if (modalCreate) modalCreate.disabled = false;
    const revealModal = () => {
        if (modalLoader) modalLoader.style.display = 'none';
        if (modalForm) modalForm.style.display = '';
        if (typeof injectInfoIcons === 'function') injectInfoIcons();
    };
    // Same safety net as the empty state: never leave the spinner forever.
    const revealTimer = setTimeout(revealModal, 12000);
    try {
        await loadDefaultSettings();
        // Show the form as soon as the model/voice picks exist. Skin thumbnails
        // can finish after that; do not leave the controls hidden if skins stall.
        revealModal();
        focusModalVoiceIfUntouched();
        await loadModalSkins();
        _agentModalInitialized = Boolean(llmModelSelect.value && voiceModelSelect.value);
        toggleModalOllamaPullBtn();
        // Hide Kilo promo if KiloCode is already a provider
        toggleKiloPromo('llmProvider');
    } finally {
        clearTimeout(revealTimer);
        revealModal();
        focusModalVoiceIfUntouched();
    }
}

// Move focus to the voice picker only until the user has pressed a key or clicked
// in the dialog. Skin thumbnails load after the form appears; refocusing
// unconditionally yanked focus back from whatever the user had tabbed to.
let _agentModalUserMoved = false;
['keydown', 'pointerdown'].forEach(type => newChatModal?.addEventListener(type, () => { _agentModalUserMoved = true; }, true));
newChatModal?.addEventListener('focusin', event => {
    if (event.target !== modalClose && event.target !== voiceProviderSelect) _agentModalUserMoved = true;
});
function focusModalVoiceIfUntouched() {
    if (_agentModalUserMoved || newChatModal.style.display === 'none' || !voiceProviderSelect) return;
    voiceProviderSelect.focus();
}

function hideNewChatModal() {
    if (_createChatGuard) return;
    stopVoiceForContext('modal');
    newChatModal.style.display = 'none';
    document.body.classList.remove('agent-modal-open');
    newChatBtn.focus();
}

// Close modal on Escape key
document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && newChatModal.style.display !== 'none') {
        hideNewChatModal();
    }
});

// The create flow saves an identity and opens its main conversation without a greeting.
async function createNewChatWithSettings() {
    if (_createChatGuard) return;
    const errorEl = document.getElementById('createAgentError');
    const nameEl = document.getElementById('agentName');
    const roleEl = document.getElementById('agentRole');
    const customName = nameEl.value.trim();
    const showError = message => {
        errorEl.textContent = message;
        errorEl.hidden = false;
        requestAnimationFrame(() => errorEl.scrollIntoView({block: 'nearest'}));
    };
    errorEl.hidden = true;
    nameEl.removeAttribute('aria-invalid');
    const provider = llmProviderSelect.value;
    const model = (llmModelSelect.value || '').trim();
    const voiceProvider = (voiceProviderSelect.value || '').trim();
    const voiceModel = (voiceModelSelect.value || '').trim();
    if (!provider || !model || !voiceProvider || !voiceModel) {
        selectChatConfigTab(document.getElementById('createAgentMainTab'));
        showError('Choose a model and voice before creating the agent.');
        return;
    }
    const voiceName = (voiceModelSelect.selectedOptions[0]?.textContent || voiceModel).replace(/^[★⭐]\s*/, '').trim();
    const name = customName || voiceName;
    _createChatGuard = true;
    modalCreate.disabled = true;
    modalCreate.classList.add('btn--loading');
    modalCreate.textContent = 'Creating...';
    newChatBtn.disabled = true;
    document.getElementById('modalFormContent').disabled = true;
    modalClose.disabled = true;
    modalCancel.disabled = true;
    const background = document.getElementById('modalOracleBackground');
    try {
        const response = await fetch(`${API_BASE}/agent-conversations`, {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({agent_name: name, agent_role: roleEl.value.trim(), title: name,
                skin_name: _modalSkinSelection, provider, model_name: model,
                ...(_modalSkinSelection === 'oracle' && !background.disabled
                    ? { oracle_background: background.value || null } : {}),
                voice_provider: voiceProvider, voice_model: voiceModel, speak: false})
        });
        if (!response.ok) {
            const err = await response.json().catch(() => ({}));
            throw new Error(typeof err.detail === 'string' ? err.detail : 'Could not create the agent. Please try again.');
        }
        const data = await response.json();
        _createChatGuard = false;
        hideNewChatModal();
        nameEl.value = '';
        roleEl.value = '';
        _agentModalInitialized = false;
        if (messageInput) { messageInput.value = ''; messageInput.style.height = 'auto'; }
        await loadChats();
        // View the main conversation without switching the primary Oracle runtime.
        await selectChat(data.id);
        showChatSnackbar(`${data.agent_name || name} created`, 'success');
    } catch (error) {
        showError(error.message || 'Could not create the agent. Please try again.');
    } finally {
        _createChatGuard = false;
        modalCreate.disabled = false;
        modalCreate.classList.remove('btn--loading');
        modalCreate.textContent = 'Create agent';
        newChatBtn.disabled = false;
        document.getElementById('modalFormContent').disabled = false;
        modalClose.disabled = false;
        modalCancel.disabled = false;
    }
}

// Trap keyboard focus in the dialog, and return it to the plus on close.
document.addEventListener('keydown', event => {
    if (!newChatModal || newChatModal.style.display === 'none') return;
    if (event.key === 'Tab') {
        const focusable = [...newChatModal.querySelectorAll('button, input, select, textarea, summary, [tabindex="0"]')]
            .filter(el => !el.matches(':disabled') && el.tabIndex >= 0 && el.getClientRects().length);
        const first = focusable[0], last = focusable[focusable.length - 1];
        if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
        else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
    }
});
newChatModal?.addEventListener('click', event => {
    if (event.target === newChatModal && !document.getElementById('agentName').value.trim() && !document.getElementById('agentRole').value.trim()) hideNewChatModal();
});
newChatModal?.addEventListener('input', () => {
    const name = document.getElementById('agentName');
    if (name?.value.trim()) {
        name.removeAttribute('aria-invalid');
        document.getElementById('createAgentError').hidden = true;
    }
});

function providerIdFromDisplay(value) {
    const raw = (value || '').toString().trim();
    const lower = raw.toLowerCase();
    const map = {
        'ollama': 'ollama',
        'openai': 'openai',
        'anthropic': 'anthropic',
        'groq': 'groq',
        'openrouter': 'openrouter',
        'kilocode': 'kilocode',
        'kilo': 'kilocode',
        'google gemini': 'gemini',
        'gemini': 'gemini',
        'nvidia': 'nvidia'
    };
    return map[lower] || lower;
}

async function loadOracleBackgrounds(select, saved) {
    select.replaceChildren(new Option('Loading backgrounds…', ''));
    select.disabled = true;
    try {
        const response = await fetch('/api/skins/oracle/files');
        if (!response.ok) throw new Error('Could not load Oracle backgrounds');
        const { files = [] } = await response.json();
        const backgrounds = files.filter(file => /^\d+\.(webm|gif)$/i.test(file)).sort((a, b) => parseInt(a, 10) - parseInt(b, 10));
        select.replaceChildren(new Option('Default', ''), ...backgrounds.map((file, index) => new Option(`Background ${index + 1}`, file)));
        if (saved && files.includes(saved) && !backgrounds.includes(saved)) select.add(new Option(saved, saved));
        select.value = Array.from(select.options).some(option => option.value === saved) ? saved : '';
        select.disabled = select.options.length === 1;
    } catch (error) {
        console.warn('Could not load Oracle backgrounds:', error);
        select.replaceChildren(new Option('Backgrounds unavailable', ''));
        select.disabled = true;
    }
}

function selectedChatConfigValues() {
    const skin = document.getElementById('chatConfigSkin')?.value || '';
    const background = document.getElementById('chatConfigOracleBackground');
    return {
        provider: chatConfigLlmProvider ? chatConfigLlmProvider.value.trim() : '',
        model_name: chatConfigLlmModel ? chatConfigLlmModel.value.trim() : '',
        voice_provider: chatConfigVoiceProvider ? chatConfigVoiceProvider.value.trim() : '',
        voice_model: chatConfigVoiceModel ? chatConfigVoiceModel.value.trim() : '',
        skin_name: skin,
        ...(skin === 'oracle' && background && !background.disabled ? { oracle_background: background.value || null } : {})
    };
}

function changedChatConfigFields(previous, current) {
    const patch = {};
    Object.keys(current || {}).forEach(key => {
        if (String((previous || {})[key] || '') !== String(current[key] || '')) {
            patch[key] = current[key];
        }
    });
    return patch;
}

function selectChatConfigTab(selected) {
    if (!selected) return;
    selected.closest('[role="tablist"]').querySelectorAll('[role="tab"]').forEach(tab => {
        const active = tab === selected;
        tab.setAttribute('aria-selected', String(active));
        tab.tabIndex = active ? 0 : -1;
        document.getElementById(tab.getAttribute('aria-controls')).hidden = !active;
    });
    selected.closest('.modal').querySelector('.modal-body').scrollTop = 0;
}

async function openChatConfigModal(chatId) {
    const targetId = chatId || currentChatId;
    if (!targetId || !chatConfigModal) return;
    stopAllChatVoicePreviews();
    fillAgentAdvanced(null);
    selectChatConfigTab(document.getElementById('chatConfigMainTab'));
    const skinInput = document.getElementById('chatConfigSkin');
    const skinGrid = document.getElementById('chatConfigSkinGrid');
    skinInput.value = '';
    skinGrid.replaceChildren();
    const background = document.getElementById('chatConfigOracleBackground');
    background.parentElement.hidden = true;
    if (chatConfigStatus) chatConfigStatus.textContent = '';
    chatConfigReturnFocus = document.activeElement;
    chatConfigModal.style.display = 'flex';
    chatConfigClose?.focus();
    if (chatConfigSave) chatConfigSave.disabled = true;
    try {
        await _ensureTTSProviders();
        const [providersRes, chatRes] = await Promise.all([
            fetch('/api/llms/available-providers'),
            fetch(`${API_BASE}/agent-conversations/${targetId}?limit=1`)
        ]);
        const providersData = providersRes.ok ? await providersRes.json() : { providers: [] };
        const chatData = chatRes.ok ? await chatRes.json() : currentChatSettings || {};
        const providers = providersData.providers || [];
        if (chatConfigLlmProvider) {
            chatConfigLlmProvider.innerHTML = providers.length
                ? providers.map(p => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.name)}</option>`).join('')
                : '<option value="">No providers configured</option>';
            const rawProvider = chatData.provider || currentChatSettings?.provider || '';
            const providerId = providerIdFromRegistry(rawProvider, providers) || providerIdFromDisplay(rawProvider);
            if (Array.from(chatConfigLlmProvider.options).some(o => o.value === providerId)) {
                chatConfigLlmProvider.value = providerId;
            }
        }
        await loadLlmModelsInto(chatConfigLlmModel, chatConfigLlmProvider ? chatConfigLlmProvider.value : '', chatData.model_name || currentChatSettings?.model_name || '');

        if (chatConfigVoiceProvider) {
            populateChatVoiceProviderSelect(chatConfigVoiceProvider);
            const voiceProvider = (chatData.voice_provider || currentChatSettings?.voice_provider || '').toString().trim();
            const voiceProviderId = canonicalVoiceProviderForSelect({ tts_provider: voiceProvider, voice_provider: voiceProvider });
            if (Array.from(chatConfigVoiceProvider.options).some(o => o.value === voiceProviderId)) {
                chatConfigVoiceProvider.value = voiceProviderId;
            } else if (chatConfigVoiceProvider.options[0] && chatConfigVoiceProvider.options[0].value) {
                chatConfigVoiceProvider.selectedIndex = 0;
            }
        }
        await loadVoiceModelsInto(chatConfigVoiceModel, chatConfigVoiceProvider ? chatConfigVoiceProvider.value : '');
        const rawVoice = (chatData.voice_model || currentChatSettings?.voice_model || '').toString().trim();
        if (rawVoice && chatConfigVoiceModel && Array.from(chatConfigVoiceModel.options).some(o => o.value === rawVoice)) {
            chatConfigVoiceModel.value = rawVoice;
        }
        await applyChatS2sLocksForModelSelect(chatConfigLlmModel);
        if (rawVoice && chatConfigVoiceModel && Array.from(chatConfigVoiceModel.options).some(o => o.value === rawVoice)) {
            chatConfigVoiceModel.value = rawVoice;
        }
        if (typeof updateChatVoiceButtons === 'function') updateChatVoiceButtons('chatConfig');
        const skinsResponse = await fetch('/api/skins');
        if (!skinsResponse.ok) throw new Error('Could not load skins');
        const skinData = await skinsResponse.json();
        const skins = skinData.skins || [];
        const selected = chatData.skin_name || skinData.selected_skin || 'oracle';
        skinInput.value = skins.some(skin => skin.folder_name === selected) ? selected : '';
        await renderSkinCards(skinGrid, skins, skinInput.value, skin => {
            skinInput.value = skin;
        }, background, chatData.oracle_background);
        _chatConfigBaseline = selectedChatConfigValues();
        if (!background.disabled) _chatConfigBaseline.oracle_background = background.value || null;
        fillAgentAdvanced(chatData);
    } catch (e) {
        console.error('Open chat config failed:', e);
        _chatConfigBaseline = null;
        if (chatConfigStatus) chatConfigStatus.textContent = 'Could not load agent configuration.';
    } finally {
        if (chatConfigSave) chatConfigSave.disabled = false;
    }
}

function hideChatConfigModal() {
    stopVoiceForContext('chatConfig');
    if (chatConfigModal) chatConfigModal.style.display = 'none';
    if (chatConfigReturnFocus?.getClientRects().length) chatConfigReturnFocus.focus();
    else chatList.querySelector('.chat-item.active')?.focus();
    chatConfigReturnFocus = null;
}

function showChatSnackbar(message, type) {
    if (window.DecisionsAPI && typeof window.DecisionsAPI.snackbar === 'function') {
        window.DecisionsAPI.snackbar(message, type || 'success', { id: 'chat-snackbar' });
    }
}

function llmProviderDisplayName(value) {
    const id = providerIdFromDisplay(value);
    const labels = {
        ollama: 'Ollama',
        openai: 'OpenAI',
        anthropic: 'Anthropic',
        groq: 'Groq',
        openrouter: 'OpenRouter',
        kilocode: 'KiloCode',
        gemini: 'Google Gemini'
    };
    return labels[id] || (value || '').trim() || '—';
}

function voiceProviderDisplayName(voiceProvider) {
    const providerId = canonicalVoiceProviderForSelect({
        tts_provider: voiceProvider,
        voice_provider: voiceProvider
    });
    const provider = _ttsProviders && _ttsProviders.find(p => p.id === providerId);
    return provider?.name || (voiceProvider || '').trim() || '—';
}

function voiceModelDisplayName(voiceProvider, voiceModel, voiceModelDisplay) {
    const display = (voiceModelDisplay || '').trim();
    const voiceIdRaw = (voiceModel || '').trim();
    // A display equal to the raw id is an unresolved id: keep looking.
    if (display && display !== voiceIdRaw) return display;
    const providerId = canonicalVoiceProviderForSelect({
        tts_provider: voiceProvider,
        voice_provider: voiceProvider
    });
    const provider = _ttsProviders && _ttsProviders.find(p => p.id === providerId);
    const voiceId = (voiceModel || '').trim();
    if (provider && Array.isArray(provider.voices) && voiceId) {
        const match = provider.voices.find(v => (v.id || v.name) === voiceId);
        if (match && match.name) return match.name;
    }
    return voiceId || '—';
}

function formatHeaderSettingsPair(providerLabel, modelLabel) {
    const provider = (providerLabel || '').trim() || '—';
    const model = (modelLabel || '').trim() || '—';
    return `${provider} / ${model}`;
}

// Provider usage status and benchmark modal live in chat-usage-benchmark.js.
async function renderHeaderSettingsSummary(settings) {
    if (!settings) return;
    await _ensureTTSProviders();
    const llmText = formatHeaderSettingsPair(
        llmProviderDisplayName(settings.provider),
        settings.model_name
    );
    if (headerLlmSummary) {
        headerLlmSummary.textContent = llmText;
        headerLlmSummary.title = llmText;
    }
    const voiceGroup = document.getElementById('headerVoiceGroup');
    const hasVoice = Boolean((settings.voice_provider || '').trim() || (settings.voice_model || '').trim());
    if (voiceGroup) voiceGroup.style.display = hasVoice ? '' : 'none';
    if (!headerVoiceSummary) return;
    if (!hasVoice) {
        headerVoiceSummary.textContent = '—';
        headerVoiceSummary.title = '';
        renderVoiceUsageStatus(null);
        _llmUsageTooltip = '';
        return;
    }
    const voiceText = formatHeaderSettingsPair(
        voiceProviderDisplayName(settings.voice_provider),
        voiceModelDisplayName(
            settings.voice_provider,
            settings.voice_model,
            settings.voice_model_display
        )
    );
    headerVoiceSummary.textContent = voiceText;
    headerVoiceSummary.title = voiceText;
    refreshHeaderUsageStatus(settings).catch((e) => {
        console.warn('Header usage status failed:', e);
    });
    setViewOnlyChrome(currentChatId != null && loadedChatId !== currentChatId);
}

async function persistChatSettingsPatch(body, { fromModal = true } = {}) {
    if (!currentChatId) return null;
    if (fromModal && chatConfigSave) chatConfigSave.disabled = true;
    if (fromModal && chatConfigStatus) chatConfigStatus.textContent = 'Saving...';
    try {
        const response = await fetch(`${API_BASE}/agent-conversations/${currentChatId}`, {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body)
        });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(data.detail || data.error || 'Failed to save agent settings');
        if (loadedChatId === currentChatId) {
            await fetch(`${API_BASE}/agent-conversations/${currentChatId}/load-in-agent`, { method: 'POST' }).catch(() => {});
        }
        const refreshedRes = await fetch(`${API_BASE}/agent-conversations/${currentChatId}?limit=1`);
        const refreshed = await refreshedRes.json().catch(() => ({}));
        if (!refreshedRes.ok) {
            throw new Error(refreshed.detail || refreshed.error || 'Failed to reload agent settings');
        }
        setViewedChatAppearance(refreshed);
        await loadAssistantAvatarSkin(true);
        updateChatSettingsDisplay({
            title: refreshed.title || 'New conversation',
            provider: refreshed.provider || '-',
            model_name: refreshed.model_name || '-',
            voice_provider: refreshed.voice_provider,
            voice_model: refreshed.voice_model,
            voice_model_display: refreshed.voice_model_display,
            context_stats: refreshed.context_stats,
            compact_checkpoint: refreshed.compact_checkpoint
        });
        if (fromModal) hideChatConfigModal();
        showChatSnackbar('Agent settings saved', 'success');
        await loadChats();
        return refreshed;
    } catch (e) {
        console.error('Save chat settings failed:', e);
        const msg = e.message || 'Could not save agent settings.';
        if (fromModal && chatConfigStatus) chatConfigStatus.textContent = msg;
        else showChatSnackbar(msg, 'error');
        return null;
    } finally {
        setViewOnlyChrome(currentChatId != null && loadedChatId !== currentChatId);
        if (fromModal && chatConfigSave) chatConfigSave.disabled = false;
    }
}

async function saveChatConfig() {
    if (!currentChatId || !chatConfigSave) return;
    const selected = selectedChatConfigValues();
    const patch = changedChatConfigFields(_chatConfigBaseline, selected);
    if (('provider' in patch || 'model_name' in patch) && (!selected.provider || !selected.model_name)) {
        selectChatConfigTab(document.getElementById('chatConfigMainTab'));
        if (chatConfigStatus) chatConfigStatus.textContent = 'Choose an LLM provider and model.';
        return;
    }
    if (('voice_provider' in patch || 'voice_model' in patch) && (!selected.voice_provider || !selected.voice_model)) {
        selectChatConfigTab(document.getElementById('chatConfigMainTab'));
        if (chatConfigStatus) chatConfigStatus.textContent = 'Choose a voice provider and voice.';
        return;
    }
    const agentSaved = await saveAgentAdvanced();
    if (agentSaved === false) return;
    if (Object.keys(patch).length === 0) {
        if (agentSaved) await loadChats();
        hideChatConfigModal();
        return;
    }
    await persistChatSettingsPatch(patch, { fromModal: true });
}

async function maybeAutoCompactChat(settings) {
    const stats = settings?.context_stats || {};
    const threshold = Number(stats.auto_compact_threshold || 75);
    const percent = Number(stats.percent_used || 0);
    const chatId = currentChatId;
    if (!chatId || loadedChatId !== chatId || isStreaming || _autoCompactInFlight) return;
    if (percent < threshold) return;
    const checkpointRowId = settings?.compact_checkpoint?.chat_row_id || 'none';
    const messageCount = Number(stats.message_count || 0);
    const autoCompactKey = `${chatId}:${checkpointRowId}:${messageCount}`;
    if (_lastAutoCompactKey === autoCompactKey) return;
    _autoCompactInFlight = true;
    try {
        const response = await fetch(`${API_BASE}/agent-conversations/${chatId}/compact`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                provider: settings.provider || '',
                model_name: settings.model_name || '',
                reason: 'auto'
            })
        });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(data.detail || data.error || 'Auto-compact failed');
        _lastAutoCompactKey = autoCompactKey;
        if (currentChatId === chatId && !isStreaming) {
            await selectChat(chatId);
        }
        await loadChats();
    } catch (e) {
        console.warn('Auto-compact skipped:', e);
    } finally {
        _autoCompactInFlight = false;
    }
}

async function compactCurrentChat(chatId) {
    const targetId = chatId || currentChatId;
    if (!targetId || isStreaming) return;
    try {
        const response = await fetch(`${API_BASE}/agent-conversations/${targetId}/compact`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ reason: 'manual' })
        });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(data.detail || data.error || 'Compaction failed');
        if (currentChatId === targetId) {
            if (!isStreaming) await selectChat(targetId);
            await refreshChatHeaderStats({ checkTitle: true });
        }
        await loadChats();
    } catch (e) {
        console.error('Compact chat failed:', e);
        alert(e.message || 'Could not compact conversation.');
    }
}

async function forkCurrentChat(chatId) {
    const targetId = chatId || currentChatId;
    if (!targetId || isStreaming) return;
    try {
        const response = await fetch(`${API_BASE}/agent-conversations/${targetId}/fork`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                provider: currentChatSettings?.provider || '',
                model_name: currentChatSettings?.model_name || ''
            })
        });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(data.detail || data.error || 'Fork failed');
        await loadChats();
        await loadChat(data.id, { skipLoadInAgent: true });
    } catch (e) {
        console.error('Fork chat failed:', e);
        alert(e.message || 'Could not fork conversation.');
    } finally {
    }
}

function updateContextRing(stats) {
    const estimated = Number((stats || {}).estimated_tokens || 0);
    let percent = Math.max(0, Math.min(100, Number((stats || {}).percent_used || 0)));
    if (estimated > 0 && percent === 0) percent = 1;
    const ring = document.getElementById('contextRing');
    const ringValue = document.getElementById('contextRingValue');
    if (ring) {
        ring.style.setProperty('--context-percent', `${percent}%`);
        ring.title = (typeof contextTooltipText === 'function' ? contextTooltipText(stats) : '');
        ring.setAttribute('data-tooltip', (typeof contextTooltipText === 'function' ? contextTooltipText(stats) : ''));
        ring.classList.toggle('context-ring-warn', percent >= (stats.auto_compact_threshold || 75));
    }
    if (ringValue) ringValue.textContent = `${percent}%`;
}

function applyHeaderStatsPayload(data) {
    if (!data || currentChatId == null) return;
    const title = data.agent_name || (currentChatId === primaryAgentData?.main_conversation_id ? primaryAgentData.name : '') || currentChatSettings?.agent_name || document.querySelector(`.chat-item[data-chat-id="${currentChatId}"]`)?.dataset.agentName || data.title || 'New conversation';
    if (currentChatSettings) {
        currentChatSettings.title = title;
        if (data.context_stats) currentChatSettings.context_stats = data.context_stats;
        if (data.compact_checkpoint !== undefined) currentChatSettings.compact_checkpoint = data.compact_checkpoint;
        if (data.title_auto) currentChatSettings.title_auto = data.title_auto;
    }
    const titleEl = document.getElementById('chatTitle');
    if (titleEl) {
        titleEl.textContent = title;
        titleEl.title = title;
        requestAnimationFrame(applyHeaderTitleMarquee);
    }
    const sidebarRow = document.querySelector(`.chat-item[data-chat-id="${currentChatId}"]`);
    if (sidebarRow) sidebarRow.dataset.chatTitle = title;
    if (data.context_stats) updateContextRing(data.context_stats);
}

function scheduleRefreshChatHeaderStats({ checkTitle = false } = {}) {
    if (_headerStatsTimer) clearTimeout(_headerStatsTimer);
    _headerStatsTimer = setTimeout(() => {
        _headerStatsTimer = null;
        refreshChatHeaderStats({ checkTitle });
    }, 250);
}

async function refreshChatHeaderStats({ checkTitle = false } = {}) {
    const chatId = currentChatId;
    if (!chatId) return;
    try {
        if (checkTitle) {
            const titleRes = await fetch(`${API_BASE}/agent-conversations/${chatId}/refresh-title`, { method: 'POST' });
            if (titleRes.ok) {
                applyHeaderStatsPayload(await titleRes.json());
                return;
            }
        }
        const response = await fetch(`${API_BASE}/agent-conversations/${chatId}/header-stats`);
        if (!response.ok) return;
        const data = await response.json();
        applyHeaderStatsPayload(data);
        const auto = data.title_auto || {};
        if (!auto.manual) {
            const count = Number(data.context_stats?.message_count || 0);
            const last = Number(auto.last_refresh_message_count || 0);
            const interval = Number(auto.interval || 5);
            if (count - last >= interval) {
                const titleRes = await fetch(`${API_BASE}/agent-conversations/${chatId}/refresh-title`, { method: 'POST' });
                if (titleRes.ok) applyHeaderStatsPayload(await titleRes.json());
            }
        }
        if (currentChatSettings) {
            currentChatSettings.context_stats = data.context_stats;
            maybeAutoCompactChat(currentChatSettings);
        }
    } catch (e) {
        console.warn('Header stats refresh failed:', e);
    }
}

function updateChatSettingsDisplay(settings) {
    const rawVoiceModel = settings.voice_model_raw ?? settings.voice_model ?? null;
    const displayVoiceModel = settings.voice_model_display || rawVoiceModel || null;
    currentChatSettings = {
        ...settings,
        voice_model: rawVoiceModel,
        voice_model_display: displayVoiceModel
    };

    applyHeaderStatsPayload({
        title: settings.title || 'New conversation',
        context_stats: settings.context_stats,
        compact_checkpoint: settings.compact_checkpoint,
        title_auto: settings.title_auto
    });

    renderHeaderSettingsSummary(currentChatSettings).catch((e) => {
        console.warn('Header settings summary failed:', e);
    });

    chatSettingsHeader.style.display = 'flex';
    maybeAutoCompactChat(currentChatSettings);
}

// Custom voice management lives in chat-custom-voice.js.
// 2026-10-22 selthread: select_thread / open_thread tools push ui.thread.select over the
// events stream. View-only selectChat (never load-in-agent), highlight + scroll, then ack.
window.addEventListener('decisionsai-event', async (event) => {
    const detail = (event && event.detail) || {};
    if (detail.type !== 'ui.thread.select') return;
    const data = detail.data || {};
    if (data.surface !== 'chat') return;
    const id = Number(data.thread_id);
    if (!id) return;
    const meta = document.querySelector('meta[name="decisionsai-internal-api-token"]');
    fetch('/api/events/ui/ack', {
        method: 'POST', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json', 'X-DecisionsAI-Internal-Token': (meta && meta.content) || '' },
        body: JSON.stringify({ request_id: data.request_id })
    }).catch(() => {});
    try {
        if (!document.querySelector(`.chat-item[data-chat-id="${id}"]`)) await loadChats();
        if (currentChatId !== id) await selectChat(id);
        else updateActiveChat();
        const row = document.querySelector(`.chat-item[data-chat-id="${id}"]`);
        if (row) {
            row.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
            row.style.transition = 'box-shadow .4s';
            row.style.boxShadow = 'inset 0 0 0 1px rgba(249,115,22,.75)';
            setTimeout(() => { row.style.boxShadow = ''; }, 1600);
        }
        if (data.focus) window.focus();
    } catch (err) {
        console.warn('ui.thread.select failed', err);
    }
});


function primaryAvatarMedia(skinName, oracleBackground, name = primaryAgentData?.name || 'A') {
    const skin = (sidebarSkins || []).find(item => item.folder_name === skinName);
    if (skin?.type === 'visualizer') {
        const orb = document.createElement('span');
        orb.className = 'assistant-avatar-image oracle';
        orb.style.cssText = 'display:inline-block;border-radius:50%;background:radial-gradient(circle at 35% 35%, #00f5ff 0%, #a855f7 48%, #ff00cc 78%, #070913 100%);';
        return orb;
    }
    if (skin?.type === '3d') {
        const badge = document.createElement('span');
        badge.className = 'assistant-avatar-image oracle';
        badge.style.cssText = 'display:inline-flex;align-items:center;justify-content:center;border-radius:50%;background:linear-gradient(135deg,#334155,#0f172a);color:#f8fafc;font-size:10px;font-weight:700;';
        badge.textContent = '3D';
        return badge;
    }
    const file = (skinName === 'oracle' && oracleBackground) || skin?.preview_image || skin?.idle_animation;
    if (!skin || !file) {
        const fallback = document.createElement('span');
        fallback.textContent = name.slice(0, 1);
        return fallback;
    }
    const video = /\.webm$/i.test(file);
    const media = document.createElement(video ? 'video' : 'img');
    media.className = `assistant-avatar-image ${skin.type === 'oracle' ? 'oracle' : 'avatar'}`;
    media.style.setProperty('--assistant-image-scale', Math.max(0.1, Number(skin.image_scale) || 1));
    media.style.setProperty('--assistant-image-offset-x', `${((Number(skin.image_offset_x) || 0) / 128) * 100}%`);
    media.style.setProperty('--assistant-image-offset-y', `${((Number(skin.image_offset_y) || 0) / 128) * 100}%`);
    media.src = `/api/skins/${encodeURIComponent(skinName)}/preview/${encodeURIComponent(file)}`;
    if (video) { media.autoplay = true; media.muted = true; media.loop = true; media.playsInline = true; }
    else media.alt = '';
    return media;
}

function renderPrimaryAgentBadge() {
    const badge = document.querySelector('.primary-agent-badge');
    if (!badge) return;
    const state = primaryAgentWorking ? 'working' : primaryAgentUnread ? 'unread' : 'idle';
    badge.dataset.state = state;
    badge.textContent = state === 'idle' ? '★' : '';
    const label = state === 'working' ? 'Primary agent is working' : state === 'unread' ? 'Primary agent has unread replies' : 'Primary agent';
    badge.removeAttribute('aria-hidden');
    badge.setAttribute('role', 'status');
    badge.setAttribute('aria-label', label);
    badge.title = label;
}

function updatePrimaryAgentActivity(chatId, working) {
    if (chatId == null || Number(chatId) !== Number(primaryAgentData?.main_conversation_id)) return;
    ++primaryActivityRevision;
    primaryAgentWorking = working;
    renderPrimaryAgentBadge();
}

async function refreshPrimaryAgentActivity() {
    const chatId = primaryAgentData?.main_conversation_id;
    if (!chatId || primaryBadgePollInFlight) return;
    primaryBadgePollInFlight = true;
    const revision = primaryActivityRevision;
    try {
        const response = await fetch(`${API_BASE}/agent-conversations/${chatId}/turns?limit=1`);
        if (!response.ok) return;
        const data = await response.json();
        if (revision !== primaryActivityRevision || chatId !== primaryAgentData?.main_conversation_id) return;
        primaryAgentWorking = (data.turns || []).some(turn => turn.active && !turn.done);
        renderPrimaryAgentBadge();
    } catch (error) { console.warn('Primary agent activity unavailable:', error); }
    finally { primaryBadgePollInFlight = false; }
}

// The socket follows the viewed conversation. Refresh the primary's durable
// activity/read state as well when a different agent is open or after reconnect.
let primaryRosterPollInFlight = false;
async function _refreshPrimaryRosterIfNeeded() {
    if (document.visibilityState !== 'visible' || !primaryAgentData || primaryRosterPollInFlight) return;
    if (chatWs && chatWs.readyState === WebSocket.OPEN && Number(currentChatId) === Number(primaryAgentData?.main_conversation_id)) {
        return;
    }
    primaryRosterPollInFlight = true;
    try { await loadChats(); } finally { primaryRosterPollInFlight = false; }
}
window.addEventListener('decisionsai-event', (ev) => {
    const t = ev && ev.detail && ev.detail.type;
    if (t === 'chat.roster.updated' || t === 'chat.message.received' || t === 'chat.message.sent' || t === 'orchestration.event' || t === 'sse.reconnected') {
        _refreshPrimaryRosterIfNeeded();
    }
});
setInterval(() => {
    if (window.DecisionsAISSE && typeof window.DecisionsAISSE.isConnected === 'function' && window.DecisionsAISSE.isConnected()) {
        return;
    }
    _refreshPrimaryRosterIfNeeded();
}, 15000);

function renderPrimaryAgent() {
    const card = document.getElementById('primaryAgentCard');
    if (!card) return;
    // The primary now lives in the agent list (star); the separate card stays hidden.
    card.hidden = true;
    if (!primaryAgentData) return;
    document.getElementById('primaryAgentName').textContent = primaryAgentData.name;
    document.getElementById('primaryAgentName').setAttribute('aria-label', `Open primary agent ${primaryAgentData.name}`);
    const image = document.getElementById('primaryAgentImage');
    const skin = (sidebarSkins || []).find(item => item.folder_name === primaryAgentData.skin_name);
    const key = JSON.stringify([primaryAgentData.skin_name, primaryAgentData.oracle_background]);
    if (image.dataset.skin !== key || !image.firstChild ||
        ((skin?.preview_image || skin?.idle_animation) && !image.querySelector('img, video'))) {
        image.replaceChildren(primaryAvatarMedia(primaryAgentData.skin_name, primaryAgentData.oracle_background));
        image.dataset.skin = key;
    }
    card.classList.toggle('active', currentChatId === primaryAgentData.main_conversation_id);
    renderPrimaryAgentBadge();
}

async function showPrimaryAvatarPicker() {
    if (!primaryAgentData) return;
    const modal = document.getElementById('primaryAvatarModal');
    const grid = document.getElementById('primaryAvatarGrid');
    const error = document.getElementById('primaryAvatarError');
    error.hidden = true;
    grid.replaceChildren();
    modal.style.display = 'flex';
    document.body.classList.add('primary-avatar-modal-open');
    document.getElementById('primaryAvatarClose').focus();
    try {
        const response = await fetch('/api/skins');
        if (!response.ok) throw new Error('Could not load avatars. Close and try again.');
        sidebarSkins = (await response.json()).skins || [];
        for (const skin of sidebarSkins) {
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'empty-state-skin-card';
            button.setAttribute('aria-label', skin.name || skin.folder_name);
            button.setAttribute('aria-pressed', String(primaryAgentData.skin_name === skin.folder_name));
            button.classList.toggle('selected', primaryAgentData.skin_name === skin.folder_name);
            const preview = document.createElement('span');
            preview.className = 'empty-state-skin-preview';
            preview.append(primaryAvatarMedia(skin.folder_name));
            const name = document.createElement('span');
            name.className = 'empty-state-skin-name';
            name.textContent = skin.name || skin.folder_name;
            button.append(preview, name);
            button.addEventListener('click', () => savePrimaryAvatar(skin.folder_name));
            grid.append(button);
        }
    } catch (err) { error.textContent = err.message; error.hidden = false; }
}

async function savePrimaryAvatar(skinName) {
    if (primaryAvatarSaving) return;
    primaryAvatarSaving = true;
    const modal = document.getElementById('primaryAvatarModal');
    const error = document.getElementById('primaryAvatarError');
    error.hidden = true;
    modal.setAttribute('aria-busy', 'true');
    modal.querySelectorAll('button').forEach(button => button.disabled = true);
    try {
        const response = await fetch(`${API_BASE}/agents/primary/avatar`, {method: 'PATCH',
            headers: {'Content-Type':'application/json'}, body: JSON.stringify({skin_name:skinName})});
        if (!response.ok) {
            const data = await response.json().catch(() => ({}));
            throw new Error(typeof data.detail === 'string' ? data.detail : 'Could not save the avatar. Please try again.');
        }
        primaryAgentData = (await response.json()).primary_agent;
        ++sidebarLoadSequence; // An older GET must not undo this saved avatar.
        renderPrimaryAgent();
        if (currentChatId === primaryAgentData.main_conversation_id) {
            setViewedChatAppearance(primaryAgentData);
            await loadAssistantAvatarSkin(true);
        }
        if (chatList.querySelector('.chat-item')) await loadChats();
        primaryAvatarSaving = false;
        hidePrimaryAvatarPicker();
    } catch (err) { error.textContent = err.message; error.hidden = false; }
    finally {
        primaryAvatarSaving = false;
        modal.removeAttribute('aria-busy');
        modal.querySelectorAll('button').forEach(button => button.disabled = false);
    }
}

function hidePrimaryAvatarPicker() {
    if (primaryAvatarSaving) return;
    document.getElementById('primaryAvatarModal').style.display = 'none';
    document.body.classList.remove('primary-avatar-modal-open');
    document.getElementById('primaryAgentAvatar').focus();
}

document.getElementById('primaryAgentAvatar')?.addEventListener('click', showPrimaryAvatarPicker);
document.getElementById('primaryAgentName')?.addEventListener('click', () => {
    if (primaryAgentData?.main_conversation_id) selectChat(primaryAgentData.main_conversation_id);
});
document.getElementById('primaryAvatarClose')?.addEventListener('click', hidePrimaryAvatarPicker);
document.getElementById('primaryAvatarModal')?.addEventListener('click', event => {
    if (event.target.id === 'primaryAvatarModal') hidePrimaryAvatarPicker();
});
document.addEventListener('keydown', event => {
    const modal = document.getElementById('primaryAvatarModal');
    if (!modal || modal.style.display === 'none') return;
    if (event.key === 'Escape') { event.preventDefault(); hidePrimaryAvatarPicker(); }
    if (event.key === 'Tab') {
        const buttons = [...modal.querySelectorAll('button')].filter(button => !button.disabled && button.getClientRects().length);
        const first = buttons[0], last = buttons[buttons.length - 1];
        if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
        else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
    }
});


